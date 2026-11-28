"""HTTP front door: the page, a JSON API, and the CEO's controls.

Listens on 127.0.0.1 only. Every request must name a loopback Host (stops DNS-rebinding pages from reading the
office), and every write must carry the per-install token that only the office's own page receives.
"""
from __future__ import annotations

import gzip
import hashlib
import hmac
import json
import re
import mimetypes
import os
import select
import signal
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import askabout, asks, brain, checkpoint, coach, conversation, export, health, peer, rescue, config, divider, lanes, messaging, sdnotify, sessions, talk, settings, tokens
from . import reminders as reminders_mod

MAX_BODY = 256 * 1024
_STATIC: dict = {}                 # path -> ((mtime_ns, inode), size, body, gzipped body or None, etag): read once per change
_STATIC_LOCK = threading.Lock()
_GZIP_TYPES = ("text/", "application/javascript", "application/json", "image/svg+xml")


def _accepts_gzip(header: str) -> bool:
    """Accept-Encoding allows gzip with a q-value above zero (gzip named outright wins over *)."""
    q = {}
    for part in header.lower().split(","):
        name, _, params = part.strip().partition(";")
        m = re.search(r"q\s*=\s*([0-9.]+)", params)
        try:
            q[name.strip()] = float(m.group(1)) if m else 1.0
        except ValueError:
            q[name.strip()] = 0.0
    return q.get("gzip", q.get("*", 0.0)) > 0


def _fmt_tok(n: float) -> str:
    return f"{n / 1e9:.1f}B" if n >= 1e9 else f"{n / 1e6:.1f}M" if n >= 1e6 else f"{n / 1e3:.0f}k" if n >= 1e3 else str(int(n))


def status_line(snap: dict, style: str = "emoji") -> str:
    """One line for a tmux status bar, a shell prompt or Claude Code's status line: who works, what needs you, the
    burn and the tightest plan. style=plain drops the emoji."""
    seats = snap.get("seats") or []
    live = [x for s in seats for x in s.get("sessions", []) if x.get("live", True)]
    working = sum(1 for x in live if x.get("state") in ("working", "waiting"))
    needs = len(snap.get("attention") or [])
    burn = sum(s.get("tokens_1h_all") or 0 for s in seats)
    tight = None
    for s in seats:
        for w in ((s.get("usage") or {}).get("five_hour"), (s.get("usage") or {}).get("weekly")):
            if w and w.get("pct") is not None and s.get("status") not in ("benched", "offline"):
                left = max(0, 100 - w["pct"])
                if tight is None or left < tight[1]:
                    tight = (s.get("nickname") or s.get("label") or s["id"], left)
    e = (lambda a, b: a) if style != "plain" else (lambda a, b: b)
    parts = [f"{e('⚙', 'work')} {working} working"]
    if needs:
        parts.append(f"{e('⚠', '!')} {needs} need{'s' if needs == 1 else ''} you")
    if burn:
        parts.append(f"{e('🔥', 'burn')} {_fmt_tok(burn)}/h")
    if tight:
        parts.append(f"{e('▁', 'low')} {tight[0]} {tight[1]:.0f}% left")
    return " · ".join(parts)


def _number(value: str, message: str) -> int:
    """A query number in plain ASCII digits; int() alone also takes "７" or "٣" and has its own message for "²"."""
    if not (value.isascii() and value.isdigit() and len(value) <= 6):
        raise ValueError(message)
    return int(value)


def ask_question(office, body: dict) -> dict:
    """POST /api/ask: {"text", "pids"?, "cwd"?}. The session is found by the asking command's parent processes."""
    text = body.get("text")
    if not isinstance(text, str) or not 1 <= len(text.strip()) <= asks.MAX_TEXT:
        raise ValueError(f"text must be 1-{asks.MAX_TEXT} characters")
    pids = body.get("pids") or []
    if not isinstance(pids, list) or len(pids) > 20 or any(type(p) is not int for p in pids):
        raise ValueError("pids must be a short list of process ids")
    cwd = body.get("cwd")
    if cwd is not None and (not isinstance(cwd, str) or len(cwd) > 1024):
        raise ValueError("cwd must be a path")
    if not _event_budget(limit=10, bucket=_ASKS):
        raise ValueError("Too many questions: at most 10 a minute")
    snap = office.get()
    seat, session, name = asks.session_for(snap, pids, cwd)
    item = office.asks.add(text.strip(), seat, session, name, cwd)
    label = next((s["label"] for s in snap.get("seats", []) if s["id"] == seat), None)
    who = name or item.get("where") or "An agent"
    office.emit("ask", f"{who}{' on ' + label if label else ''} asks: {item['text'][:120]}", seat, "warn", extra={"ask": item["id"]})
    office.build()
    return {"ok": True, "id": item["id"], "found_session": bool(session)}


def answer_question(office, body: dict, dismiss: bool, demo: bool) -> dict:
    """POST /api/ask/answer {"id", "text"} sends the answer to the asking session as a message; /dismiss closes it."""
    ask_id = body.get("id")
    item = office.asks.get(ask_id) if isinstance(ask_id, str) else None
    if not item:
        raise ValueError("Unknown question")
    if item["status"] != "open":
        raise ValueError("That question is already closed")
    if dismiss:
        office.asks.dismiss(ask_id)
        office.build()
        return {"ok": True}
    text = body.get("text")
    if not isinstance(text, str) or not 1 <= len(text.strip()) <= asks.MAX_TEXT:
        raise ValueError(f"Write an answer of 1-{asks.MAX_TEXT} characters")
    if not office.asks.claim(ask_id):                     # someone else is answering it right now
        raise ValueError("That question is already being answered")
    delivery, note = None, None
    if demo:
        office.asks.release(ask_id)
        return {"ok": True, "demo": True}
    if item.get("session") and item.get("seat"):
        try:
            r = talk.send(office, {"seat": item["seat"], "id": item["session"],
                                   "text": f"The CEO answered your question ({item['text'][:200]}):\n\n{text.strip()}"},
                          [s["id"] for s in office.get().get("seats", [])])
            delivery = r.get("delivery")
        except ValueError as e:                           # not delivered: the question stays open, to try again
            office.asks.release(ask_id)
            raise ValueError(f"Not sent: {e}")
        except Exception:                                 # anything else (systemd-run failing, say): open again too
            office.asks.release(ask_id)
            raise
        if delivery == "followup":
            note = "That session had ended, so a follow-up lane picks up your answer."
    else:
        note = "The office could not tell which session asked, so the answer is kept here."
    done = office.asks.answer(ask_id, text.strip(), delivery)
    office.emit("answer", f"CEO answered {item.get('name') or 'an agent'}: {text.strip()[:80]}", item.get("seat"), "good")
    office.build()
    return {"ok": True, "delivery": delivery, "note": note, "ask": done}


_EVENTS: list = []


_ASKS: list = []
_PAGE_ERRORS: list = []


def _event_budget(now: float | None = None, limit: int = 30, bucket: list | None = None) -> bool:
    """At most `limit` inbound events (or questions) a minute, so a runaway script cannot flood the floor."""
    now = time.time() if now is None else now
    b = _EVENTS if bucket is None else bucket
    b[:] = [t for t in b if now - t < 60]
    if len(b) >= limit:
        return False
    b.append(now)
    return True


def inbound_event(body: dict, seat_ids: list) -> dict:
    """Validate POST /api/event: {"text", "level"?, "seat"?, "source"?, "banner"?}."""
    if not isinstance(body, dict):
        raise ValueError("Expected an object")
    text = body.get("text")
    if not isinstance(text, str) or not 1 <= len(text.strip()) <= 140:
        raise ValueError("text must be 1-140 characters")
    level = body.get("level", "info")
    if level not in ("good", "info", "warn", "bad"):
        raise ValueError("level must be good, info, warn or bad")
    seat = body.get("seat")
    if seat is not None and seat not in seat_ids:
        raise ValueError("Unknown seat")
    source = body.get("source")
    if source is not None and (not isinstance(source, str) or not re.fullmatch(r"[\w .:/-]{1,24}", source)):
        raise ValueError("source must be 1-24 letters, digits, spaces or . : / -")
    if not isinstance(body.get("banner", False), bool):
        raise ValueError("banner must be true or false")
    clean = "".join(ch for ch in text if ch.isprintable() or ch.isspace())   # no terminal escapes in the news
    if not clean.strip():
        raise ValueError("text must be 1-140 characters")
    return {"text": " ".join(clean.split()), "level": level, "seat": seat, "source": source, "banner": body.get("banner", False)}


class Handler(BaseHTTPRequestHandler):
    office = None          # set by serve()
    token = ""
    port = config.DEFAULT_PORT
    demo = False
    same_user = True       # only this Unix user (peer.py); config "same_user_only": false turns it off
    server_version = "ClaudeOffice/3.194.0"

    def log_message(self, fmt, *args):  # quiet: the office polls every few seconds
        pass

    # -- guards --------------------------------------------------------------------------------------------
    _token_key = None

    def _token(self) -> str:
        """The write token: read again whenever its file changes, so `claude-office token --rotate` takes effect at
        once (the old one stops working; open pages reload to get the new one)."""
        if self.demo or self._token_key is False:
            return self.token
        try:
            st = (config.CONFIG_DIR / "token").stat()
            key = (st.st_mtime_ns, st.st_size, st.st_ino)
        except OSError:
            return self.token
        if key != type(self)._token_key:
            fresh = config.api_token()
            if fresh:
                type(self).token, type(self)._token_key = fresh, key
        return self.token

    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").lower()
        allowed = {f"127.0.0.1:{self.port}", f"localhost:{self.port}", f"[::1]:{self.port}"}
        if host not in allowed:
            return False
        if len(self.headers.get_all("Host", [])) != 1 or len(self.headers.get_all("Origin", [])) > 1:
            return False
        origin = self.headers.get("Origin")
        if origin and origin.lower() not in {"http://" + h for h in allowed}:
            return False
        addr, conn = getattr(self, "client_address", None), getattr(self, "connection", None)   # (absent on a handler built by hand)
        if self.same_user and addr and conn is not None:                 # another account on this machine: refused
            try:
                here = conn.getsockname()
            except OSError:
                return False
            if not peer.same_user(addr, here):
                return False
        return True

    def _send(self, code: int, body: bytes, ctype: str, extra: dict | None = None):
        extra = dict(extra or {})
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", extra.pop("Cache-Control", "no-store"))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, code: int, obj) -> None:
        self._send(code, json.dumps(obj, default=str).encode(), "application/json")

    def _body(self) -> dict:
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) > 1 or self.headers.get("Transfer-Encoding"):
            raise ValueError("Ambiguous request framing")
        n = int(self.headers.get("Content-Length") or 0)
        if n < 0 or n > MAX_BODY:
            raise ValueError("Request too large")
        self.connection.settimeout(5)
        raw = self.rfile.read(n) if n else b"{}"
        data = json.loads(raw or b"{}")
        if not isinstance(data, dict):
            raise ValueError("Expected a JSON object")
        return data

    # -- GET -----------------------------------------------------------------------------------------------
    def do_HEAD(self):
        """Headers only, for the page, its files and the health check (monitors and curl -I); never for a stream."""
        if not self._host_ok():
            return self._send(403, b"forbidden", "text/plain")
        path = urlparse(self.path).path
        if path in ("/", "/index.html", "/tv", "/healthz") or path.startswith("/static/"):
            return self.do_GET()
        if path.startswith("/api/"):
            return self._send(405, b"", "text/plain", {"Allow": "GET"})
        return self._send(404, b"", "text/plain")

    def do_GET(self):
        if not self._host_ok():
            return self._send(403, b"forbidden", "text/plain")
        url = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        try:
            if url.path in ("/", "/index.html", "/tv"):
                # /tv is the page for a big screen: no token in it, so the office refuses its every write, and it
                # starts locked (share-safe, read-only) with no way to unlock from the page.
                html = (config.WEB_DIR / "index.html").read_text()
                html = html.replace("{{TOKEN}}", "" if url.path == "/tv" else self._token()).replace("{{DEMO}}", "1" if self.demo else "0")
                csp = ("default-src 'self'; img-src 'self' data: blob:; media-src blob:; style-src 'self' 'unsafe-inline'; "
                       "font-src 'self'; script-src 'self'; connect-src 'self'; frame-ancestors 'none'")   # nothing from elsewhere
                return self._send(200, html.encode(), "text/html; charset=utf-8", {"Content-Security-Policy": csp})
            if url.path.startswith("/static/"):
                return self._static(url.path[len("/static/"):])
            if url.path == "/api/state":
                return self._json(200, self.office.get())
            if url.path == "/api/stream":
                return self._stream()
            if url.path == "/api/history":
                hours = _number(q.get("hours", "6"), "hours must be an integer from 1 to 24")
                return self._json(200, self.office.samples.query(self.office.get(), hours, list(self.office.events)))
            if url.path == "/api/export":                    # your data as CSV or JSON, or a month's report (export.py); token only
                given = self.headers.get("X-Office-Token") or ""
                if not self._token() or not hmac.compare_digest(given.encode(), self._token().encode()):
                    return self._json(403, {"error": "Missing or wrong office token"})
                private, names = q.get("safe") == "1", export.names_from(q.get("names"))
                if private and q.get("what") in ("conversation", "lane"):   # their own words: masking a name cannot make them safe
                    raise ValueError("Share-safe is on: a conversation or a handoff pack is the work's own words. Turn share-safe off (P) to export it")
                if q.get("what") == "conversation":         # a session's conversation, masked (conversation.read)
                    snap = self.office.get()
                    seat = next((x for x in snap.get("seats", []) if x["id"] == q.get("seat")), None)
                    if not seat or not (messaging.SESSION_ID.fullmatch(q.get("id") or "") or self.demo and self.office.find_session(seat["id"], q.get("id") or "")):
                        raise ValueError("Unknown session")
                    if self.demo:
                        items = self.office.demo_conversation(q["id"])
                    else:
                        x = self.office.find_session(seat["id"], q["id"])
                        items = conversation.read(talk._transcript(seat, q["id"], (x or {}).get("transcript")), limit=400)
                    x = self.office.find_session(seat["id"], q["id"]) or {}
                    body = export.conversation_md(items, "a session" if private else x.get("name") or q["id"][:8], names.get(seat["id"]) or seat.get("label")).encode()
                    return self._send(200, body, "text/markdown; charset=utf-8", {"Content-Disposition": 'attachment; filename="conversation.md"'})
                if q.get("what") == "lane":                 # a lane's handoff pack
                    d = self._lane_detail(q.get("id") or "")
                    lane = next((l for l in self.office.get().get("lanes", []) if l.get("id") == d["lane"]["id"]), d["lane"])
                    body = export.lane_pack(lane, d["brief"], d["report"] or "", d["state"] or "", names).encode()
                    return self._send(200, body, "text/markdown; charset=utf-8", {"Content-Disposition": 'attachment; filename="lane.md"'})
                if q.get("what") == "report":
                    month = q.get("month") or time.strftime("%Y-%m")
                    if not re.fullmatch(r"\d{4}-\d{2}", month):   # it goes into a header: never anything else
                        raise ValueError("month is YYYY-MM")
                    body = export.report(self.office, month, private, names).encode()
                    return self._send(200, body, "text/markdown; charset=utf-8", {"Content-Disposition": f'attachment; filename="claude-office-{month}.md"'})
                what, fmt = q.get("what", ""), q.get("format", "csv")
                body, ctype = export.render(export.rows(self.office, what, private, names), fmt)
                return self._send(200, body, ctype, {"Content-Disposition": f'attachment; filename="claude-office-{what}.{fmt}"'})
            if url.path == "/api/public":                    # the allow-listed view for status pages and screens (public.py)
                from . import public as public_mod
                return self._json(200, public_mod.view(self.office.get()))
            if url.path == "/metrics":                       # Prometheus gauges, only when config "metrics": true
                from . import public as public_mod
                if not (getattr(self.office, "cfg", {}) or {}).get("metrics") and not self.demo:
                    return self._send(404, b'Metrics are off: set "metrics": true in ~/.config/claude-office/config.json\n', "text/plain; charset=utf-8")
                perf = self.office.perf_view() if hasattr(self.office, "perf_view") else None
                return self._send(200, public_mod.metrics(self.office.get(), perf).encode(), "text/plain; version=0.0.4; charset=utf-8")
            if url.path == "/api/templates":                 # the team's lane briefs from the config folder (teamtpl.py)
                from . import teamtpl
                if self.demo:
                    return self._json(200, {"templates": teamtpl.DEMO, "skipped": [], "folder": "~/.config/claude-office/templates"})
                return self._json(200, teamtpl.load())
            if url.path == "/api/calendar.ics":              # plan resets and run-outs, for a calendar (export.plan_calendar)
                body = export.plan_calendar(self.office.get(), export.names_from(q.get("names"))).encode()
                return self._send(200, body, "text/calendar; charset=utf-8", {"Content-Disposition": 'attachment; filename="claude-office-plans.ics"'})
            if url.path == "/api/postmortem":                # why a seat last ran out of plan (history.postmortem)
                snap = self.office.get()
                if not any(x["id"] == q.get("seat") for x in snap.get("seats", [])):
                    raise ValueError("Unknown seat")
                return self._json(200, dict(self.office.samples.postmortem(snap, q.get("seat")), exchange=self.office.samples.exchange(snap, q.get("seat"))))
            if url.path == "/api/stats":
                return self._json(200, self.office.samples.stats(self.office.get(), q.get("day"),
                                                               list(self.office.events)))
            if url.path == "/api/status.txt":
                return self._send(200, status_line(self.office.get(), q.get("style", "emoji")).encode() + b"\n", "text/plain; charset=utf-8")
            if url.path == "/api/tokens":
                rng, seat = q.get("range", "all"), q.get("seat") or None
                if rng not in tokens.RANGES and not re.fullmatch(r"m:\d{4}-(0[1-9]|1[0-2])", rng):
                    raise ValueError("range must be today, 7, 30, 90, all or m:YYYY-MM")
                return self._json(200, self.office.tokens_view(rng, seat, q.get("sessions") == "all"))
            if url.path == "/api/health":                   # lane health: context, helpers, $ per shipped item (health.py)
                rng = q.get("range", "2")
                if rng not in health.RANGES:
                    raise ValueError("range must be today, 2 or 7")
                hv = getattr(self.office, "health_view", None)
                return self._json(200, hv(rng) if hv else {"range": rng, "sessions": [], "burned": [], "top": [], "totals": {}})
            if url.path == "/api/workstreams":              # spend per workstream (health.workstreams)
                days = _number(q.get("range", "7"), "range must be 7 or 30")
                if days not in health.WS_RANGES:
                    raise ValueError("range must be 7 or 30")
                wv = getattr(self.office, "workstreams_view", None)
                return self._json(200, wv(days) if wv else {"days": days, "rows": [], "configured": False})
            if url.path == "/api/shipped":                  # what shipped on a day, item by item
                day = q.get("day", time.strftime("%Y-%m-%d"))
                if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
                    raise ValueError("day is YYYY-MM-DD")
                sl = getattr(self.office, "shipped_list", None)
                return self._json(200, sl(day) if sl else {"day": day, "items": []})
            if url.path == "/api/standup":
                return self._json(200, self.office.standup())
            if url.path == "/api/tokens/project":
                name, days = q.get("name", ""), _number(q.get("days", "30"), "days must be 7, 30 or 90")
                if not 1 <= len(name) <= 200 or days not in (7, 30, 90):
                    raise ValueError("name must be 1-200 characters and days 7, 30 or 90")
                return self._json(200, self.office.tokens_project(name, days))
            if url.path == "/api/cabinet":
                q_text = q.get("q", "")
                if len(q_text) > 200:
                    raise ValueError("Search for at most 200 characters")
                return self._json(200, self.office.cabinet_view(q_text, q.get("seat") or None,
                                                                _number(q.get("offset", "0"), "offset must be a whole number")))
            if url.path == "/api/doctor":
                from . import doctor
                return self._json(200, {"checks": doctor.checkup(self.office, self.office.get())})
            if url.path == "/api/prs":
                return self._json(200, self.office.prs_view())
            if url.path == "/api/loose":
                return self._json(200, self.office.loose_view(q.get("refresh") == "1"))
            if url.path == "/api/week":
                days = _number(q.get("days", "7"), "days must be an integer from 1 to 90")
                return self._json(200, {"days": self.office.samples.week(self.office.get(), days, list(self.office.events))})
            if url.path == "/api/settings":
                return self._json(200, settings.view(self.office.cfg, self.office.get().get("seats", [])))
            if url.path == "/api/save":                     # the CEO's game save (save.py)
                sv = getattr(self.office, "save", None)
                return self._json(200, sv.view() if sv and not self.demo else {"keys": {}, "at": 0, "demo": self.demo})
            if url.path == "/api/egress":                   # what the office sends off this machine (egress.py)
                from . import egress
                return self._json(200, {"calls": egress.view(), "page": "Nothing: the page's fonts and code are served by the office."})
            if url.path == "/api/ai":                       # the analyst: its settings and today's spend (brain.py)
                b = getattr(self.office, "brain", None)
                return self._json(200, {"settings": brain.settings(self.office.cfg), "spent": b.spent() if b else None, "demo": self.demo})
            if url.path == "/api/session":
                return self._json(200, self._session_detail(q.get("seat", ""), q.get("id", "")))
            if url.path == "/api/lane":
                return self._json(200, self._lane_detail(q.get("id", "")))
            if url.path == "/api/conversation":
                return self._json(200, talk.conversation_view(self.office, q.get("seat", ""), q.get("id", "")))
            if url.path == "/healthz":                       # 503 once the picture is 30 s old; ?deep=1 says which part (doctor.health)
                from . import doctor
                ok, body = doctor.health(self.office, self.office.get(), q.get("deep") == "1")
                return self._json(200 if ok else 503, body)
        except (ValueError, KeyError) as e:
            return self._json(400, {"error": str(e)})
        except Exception as e:  # never drop the connection on a surprise; say what kind of failure it was
            return self._json(500, {"error": f"Internal error: {type(e).__name__}"})
        return self._send(404, b"not found", "text/plain")

    def _stream(self):
        office = self.office
        subscription = office.subscribe()
        if subscription is None:
            return self._json(503, {"error": "Too many stream clients"})
        client, last_hash, initial = subscription
        self.close_connection = True
        try:
            self.connection.settimeout(5)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(f"event: state\ndata: {initial}\n\n".encode())
            self.wfile.flush()
            last_state = last_write = time.monotonic()
            while not office.stop.is_set():
                # Detect FIN without waiting for the next heartbeat to free the slot.
                if select.select([self.connection], [], [], 0)[0]:
                    if not self.connection.recv(1, socket.MSG_PEEK):
                        break
                with office.condition:
                    if client.closed:
                        break
                    now = time.monotonic()
                    news = list(client.news)
                    client.news.clear()
                    state = None
                    if office._state_hash != last_hash and now - last_state >= 1.5:
                        state, last_hash = office._state_json, office._state_hash
                        last_state = now
                    ping = now - last_write >= 15
                    if not news and state is None and not ping:
                        delay = max(0.01, 1.5 - (now - last_state)) if office._state_hash != last_hash else 0.5
                        office.condition.wait(min(0.5, delay))
                        continue
                for event in news:
                    self.wfile.write(f"event: news\ndata: {event}\n\n".encode())
                if state is not None:
                    self.wfile.write(f"event: state\ndata: {state}\n\n".encode())
                if ping and not news and state is None:
                    self.wfile.write(b": ping\n\n")
                self.wfile.flush()
                last_write = time.monotonic()
        except (OSError, ConnectionError):
            pass
        finally:
            office.unsubscribe(client)

    def _static(self, rel: str):
        base = config.WEB_DIR.resolve()
        p = (base / rel).resolve()
        if base not in p.parents or not p.is_file():
            return self._send(404, b"not found", "text/plain")
        ctype = mimetypes.guess_type(p.name)[0] or ("font/woff2" if p.suffix == ".woff2" else "application/octet-stream")
        if p.suffix == ".js":
            ctype = "text/javascript"
        st = p.stat()
        with _STATIC_LOCK:
            hit = _STATIC.get(str(p))
        if not hit or hit[:2] != ((st.st_mtime_ns, st.st_ino), st.st_size):
            raw = p.read_bytes()
            packed = gzip.compress(raw, 6, mtime=0) if ctype.startswith(_GZIP_TYPES) and len(raw) > 1024 else None
            hit = ((st.st_mtime_ns, st.st_ino), st.st_size, raw, packed, '"' + hashlib.sha256(raw).hexdigest()[:20] + '"')
            with _STATIC_LOCK:
                _STATIC[str(p)] = hit
        _, _, raw, packed, etag = hit
        # Fonts never change between versions: kept a week. Code and styles are checked every load (an update shows at
        # once) but only sent again when they changed: the ETag answers 304 otherwise.
        zipped = packed is not None and _accepts_gzip(self.headers.get("Accept-Encoding") or "")
        etag = etag[:-1] + '-gz"' if zipped else etag         # the two bodies are different representations
        extra = {"ETag": etag, "Vary": "Accept-Encoding",
                 "Cache-Control": "public, max-age=604800" if p.suffix == ".woff2" else "no-cache"}
        if etag in [t.strip().removeprefix("W/") for t in (self.headers.get("If-None-Match") or "").split(",")]:
            self.send_response(304)
            for k, v in extra.items():
                self.send_header(k, v)
            self.end_headers()
            return None
        if zipped:
            return self._send(200, packed, ctype, dict(extra, **{"Content-Encoding": "gzip"}))
        return self._send(200, raw, ctype, extra)

    def _session_detail(self, seat_id: str, session_id: str) -> dict:
        if self.demo:
            x = self.office.find_session(seat_id, session_id)
            return {"session": x, "state_tail": "2026-10-16 14:02 tests green, opening PR\n2026-10-16 14:20 PR open, waiting on checks",
                    "report": None}
        x = self.office.find_session(seat_id, session_id)
        if not x:
            raise ValueError("No such live session")
        out = {"session": x, "state_tail": sessions.tail_text(x.get("state_file"), 14),
               "report": None}
        rf = x.get("report_file")
        if rf and Path(rf).exists():
            out["report"] = sessions.tail_text(rf, 40)
        return out

    def _lane_detail(self, lane_id: str) -> dict:
        if self.demo:
            return self.office.demo_lane_detail(lane_id)
        lane = lanes.load_lane(lane_id)
        if not lane:
            raise ValueError("No such lane")
        d = lanes.lane_dir(lane_id)
        read = lambda name, n: sessions.tail_text(str(d / name), n)
        return {"lane": lane, "brief": (d / "brief.md").read_text()[:20000] if (d / "brief.md").exists() else "",
                "state": read("STATE.md", 30), "report": read("REPORT.md", 60), "log": read("lane.log", 30)}

    # -- POST ----------------------------------------------------------------------------------------------
    def do_POST(self):
        if not self._host_ok():
            return self._send(403, b"forbidden", "text/plain")
        given = self.headers.get("X-Office-Token") or ""
        if not self._token() or not hmac.compare_digest(given.encode(), self._token().encode()):
            return self._json(403, {"error": "Missing or wrong office token"})
        if (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower() != "application/json":
            return self._json(415, {"error": "Send JSON"})
        path = urlparse(self.path).path
        try:
            body = self._body()
            if path == "/api/settings":
                if self.demo:
                    return self._json(200, {"ok": True, "demo": True})
                settings.save(body)
                self.office.build()
                return self._json(200, dict(settings.view(self.office.cfg, self.office.get().get("seats", [])), ok=True))
            if path == "/api/ai/ask":                     # a question about a session, answered by the analyst (askabout.py)
                return self._json(200, askabout.ask(self.office, body, self.demo))
            if path == "/api/ai/away":                    # the away card, written by the analyst (askabout.away)
                return self._json(200, askabout.away(self.office, body, self.demo))
            if path == "/api/ai/coach":                   # the hiring desk's brief coach (coach.py): similar lanes, and the analyst's read
                return self._json(200, coach.coach(self.office, body, self.demo))
            if path == "/api/ask":                        # an agent's question for the CEO (python3 -m office ask)
                return self._json(200, ask_question(self.office, body))
            if path in ("/api/ask/answer", "/api/ask/dismiss"):
                return self._json(200, answer_question(self.office, body, path.endswith("dismiss"), self.demo))
            if path == "/api/save":                          # one key of the CEO's game save; the demo keeps nothing
                if self.demo:
                    return self._json(200, {"ok": True, "demo": True})
                return self._json(200, self.office.save.put(body.get("key"), body.get("v"), body.get("at"), body.get("base"), body.get("dev")))
            if path == "/api/promises":                      # the CEO's promises (promises.py): make one on a lane, or drop it
                pr = self.office.promises
                if body.get("action") == "drop":
                    return self._json(200, pr.drop(str(body.get("id", ""))))
                if self.demo:
                    lane = next((l for l in self.office.get().get("lanes", []) if l.get("id") == body.get("lane")), None)
                    return self._json(200, pr.make(str(body.get("lane", "")), body.get("due"), load=lambda lid: lane if lane and lid == lane["id"] else None))
                return self._json(200, pr.make(str(body.get("lane", "")), body.get("due")))
            if path == "/api/announce":                      # the CEO's announcements (announce.py): post one, or take one down
                an = self.office.announcements
                if body.get("action") == "clear":
                    done = an.clear(body.get("id"))
                    self.office.build()                      # the page sees it gone on its next look
                    return self._json(200, {"ok": done})
                item = an.post(body.get("text"), body.get("hours", 4))
                self.office.emit("announce", f"CEO: {item['text']}", None, "info")
                self.office.build()
                return self._json(200, {"ok": True, "announcement": item})
            if path == "/api/reminders":                     # notes to yourself (reminders.py); the demo keeps them in memory
                rem = self.office.reminders
                if body.get("action") == "delete":
                    return self._json(200, {"ok": rem.delete(str(body.get("id", "")))})
                trig = reminders_mod.trigger_from(body.get("trigger"))
                snap, seat, due = self.office.get(), body.get("seat"), None
                if trig["kind"] == "seat_reset":
                    s = next((x for x in snap.get("seats", []) if x["id"] == trig["ref"]), None)
                    if not s:
                        raise ValueError("No such seat")
                    u = s.get("usage") or {}                     # out of its week: back at the weekly reset, not the 5-hour one
                    wk = u.get("weekly") or {}
                    seat, due = s["id"], (wk.get("resets_at") if (wk.get("pct") or 0) >= 99 else (u.get("five_hour") or {}).get("resets_at"))
                    limited_now = s.get("status") == "limited"
                if trig["kind"] == "session_end" and not any(x.get("id") == trig["ref"] and x.get("live", True) for s in snap.get("seats", []) for x in s.get("sessions", [])):
                    raise ValueError("That session has already finished")
                if seat is not None and not isinstance(seat, str):
                    raise ValueError("seat must be a seat id")
                item = rem.add(str(body.get("text", "")), trig, seat, body.get("label") if isinstance(body.get("label"), str) else None, due,
                               seen=trig["kind"] == "session_end", was_limited=trig["kind"] == "seat_reset" and limited_now)
                self.office.build()
                return self._json(200, {"ok": True, "reminder": item})
            if path in ("/api/dnd", "/api/snooze"):          # quiet: shared by every screen
                minutes = body.get("minutes")
                if isinstance(minutes, bool) or not isinstance(minutes, int) or not 0 <= minutes <= 24 * 60:
                    raise ValueError("minutes must be a whole number from 0 to 1440")
                quiet = getattr(self.office, "quiet", None)
                if quiet is None:
                    quiet = self.office.quiet = __import__("office.snapshot", fromlist=["Quiet"]).Quiet(None)
                if path == "/api/dnd":
                    until = quiet.dnd(minutes)
                else:
                    keys = body.get("keys") if "keys" in body else [body.get("key")]   # a grouped item snoozes all it holds
                    if not isinstance(keys, list) or not 1 <= len(keys) <= 50 or not all(isinstance(k, str) and 1 <= len(k) <= 200 for k in keys):
                        raise ValueError("key must be 1-200 characters (keys: a list of up to 50)")
                    for key in keys:
                        quiet.snooze(key, minutes)
                    until = None
                self.office.build()
                return self._json(200, {"ok": True, "until": until})
            if path == "/api/client-error":               # the page broke somewhere: the doctor says so
                msg = body.get("message")
                if not isinstance(msg, str) or not 1 <= len(msg) <= 300:
                    raise ValueError("message must be 1-300 characters")
                where = body.get("where")
                where = where[:200] if isinstance(where, str) else None
                errs = getattr(self.office, "client_errors", None)
                if errs is None:
                    errs = self.office.client_errors = []
                if not _event_budget(limit=20, bucket=_PAGE_ERRORS):
                    return self._json(429, {"error": "Too many reports"})
                errs.append({"ts": time.time(), "message": msg, "where": where})
                del errs[:-20]
                return self._json(200, {"ok": True})
            if path == "/api/event":                      # a script's news: a deploy, a cron job, a CI run
                ev = inbound_event(body, [s["id"] for s in self.office.get().get("seats", [])])
                if not _event_budget():
                    return self._json(429, {"error": "Too many events: at most 30 a minute"})
                self.office.emit("external", ev["text"], ev["seat"], ev["level"], extra={"source": ev["source"], "banner": ev["banner"]})
                return self._json(200, {"ok": True})
            if self.demo and path not in ("/api/checkpoint", "/api/divider/preview") and not (path == "/api/broadcast" and body.get("dry")):
                return self._json(200, {"ok": True, "demo": True, "note": "Demo office: nothing was changed"})
            snap = self.office.get()
            seat_ids = [s["id"] for s in snap.get("seats", [])]
            if path == "/api/divider":
                cfg = divider.validate(body, seat_ids)
                divider.save(cfg)
                self.office.emit("divider", "CEO updated the load divider: " + ", ".join(
                    f"{sid} {c['weight'] if c['enabled'] else 'benched'}" for sid, c in cfg["seats"].items()))
                self.office.build()
                return self._json(200, {"ok": True, "divider": cfg, "next_pick": self.office.get().get("next_pick")})
            if path == "/api/divider/preview":
                cfg = divider.validate(body, seat_ids)
                ev = divider.evaluate(snap.get("seats", []), cfg, limited_until=lanes.read_limits())
                return self._json(200, {"ok": True, "next_pick": {"seat": ev["pick"], "why": ev["why"],
                                                                  "ranking": ev["ranking"]}})
            if path == "/api/message":
                return self._json(200, talk.send(self.office, body, seat_ids))
            if path == "/api/health/restart":             # "Save and restart": write STATE, end the turn, start fresh (health.py)
                return self._json(200, self.office.health_restart(str(body.get("seat", "")), str(body.get("id", ""))))
            if path == "/api/open":                        # a folder, the editor or a terminal on your desktop (opener.py)
                from . import opener
                return self._json(200, opener.open_target(self.office, body))
            if path == "/api/broadcast":                   # one message to a group (talk.broadcast); "dry" lists who
                return self._json(200, talk.broadcast(self.office, body, seat_ids))
            if path == "/api/nudge":                      # the stuck rescuer's first step: a standard nudge (rescue.py)
                x = self.office.find_session(str(body.get("seat", "")), str(body.get("id", "")))
                if not x or not rescue.needs_rescue(x):
                    raise ValueError("That session is not stuck or looping right now")
                r = talk.send(self.office, {"seat": body.get("seat"), "id": x["id"], "text": rescue.nudge_text(x)}, seat_ids)
                self.office.nudged[x["id"]] = time.time()
                self.office.build()
                return self._json(200, r)
            if path == "/api/lanes":
                cfg = self.office.cfg
                ld = cfg["lane_defaults"]
                lane = lanes.create_lane(body.get("title", ""), body.get("brief", ""), body.get("workdir") or "",
                                         body.get("seat") or "auto", body.get("model") or ld["model"],
                                         body.get("permission_mode") or ld["permission_mode"], seat_ids, cfg,
                                         allow_messages=body.get("allow_messages") is not False,   # the form's switch
                                         schedule=lanes.schedule_from(body.get("start")),
                                         max_minutes=body.get("max_minutes") or None,
                                         chain=lanes.chain_from(body.get("chain"), " ".join(str(body.get("title", "")).split())[:60]),
                                         worktree=body.get("worktree") is True, handoff="warm" if body.get("handoff") == "warm" else "cold")
                self.office.emit("lane", f"CEO hired office lane '{lane['title']}' ({lane['seat_pref']})" + (" to start later" if lane.get("schedule") else ""), level="good")
                return self._json(200, {"ok": True, "lane": lane})
            if path == "/api/lanes/bakeoff":                # one brief, two contenders (lanes.hire_bakeoff)
                cfg = self.office.cfg
                pair = lanes.hire_bakeoff(body.get("title", ""), body.get("brief", ""), body.get("workdir") or "",
                                          {"A": body.get("a") or {}, "B": body.get("b") or {}},
                                          body.get("permission_mode") or cfg["lane_defaults"]["permission_mode"], seat_ids, cfg,
                                          max_minutes=body.get("max_minutes") or None)
                self.office.emit("lane", f"CEO started a bake-off: '{pair[0]['title'][:-4]}', A ({pair[0]['seat_pref']}, {pair[0]['model']}) against B ({pair[1]['seat_pref']}, {pair[1]['model']})", level="good")
                return self._json(200, {"ok": True, "lanes": pair, "id": pair[0]["bakeoff"]["id"]})
            if path == "/api/lanes/bakeoff/judge":
                pair = lanes.judge_bakeoff(str(body.get("id", "")), str(body.get("winner", "")))
                w = pair[0]["bakeoff"]["winner"]
                title = pair[0]["title"][:-4]
                self.office.emit("lane", f"Bake-off '{title}': " + ("a tie" if w == "tie" else f"contender {w} wins"),
                                 next((l.get("seat") for l in pair if l["bakeoff"]["side"] == w), None), "good")
                self.office.build()
                return self._json(200, {"ok": True, "winner": w})
            if path == "/api/lanes/stop-all":               # the panic button: every office lane that is not finished
                want = body.get("ids")                       # the lanes the page shows (and counted in its question)
                if want is not None and (not isinstance(want, list) or not all(isinstance(x, str) for x in want)):
                    raise ValueError("ids must be a list of lane ids")
                stopped = [lanes.stop_lane(l["id"])["id"] for l in lanes.unfinished_lanes(lanes.UNFINISHED + ("interrupted",))
                           if want is None or l["id"] in want]
                if stopped:
                    self.office.emit("lane", f"CEO stopped every office lane ({len(stopped)})", None, "warn")
                self.office.build()
                return self._json(200, {"ok": True, "stopped": stopped})
            if path == "/api/lanes/resume-interrupted":     # after a restart: the lanes cut off that the page shows, one after another
                want = body.get("ids")
                if want is not None and (not isinstance(want, list) or not all(isinstance(x, str) for x in want)):
                    raise ValueError("ids must be a list of lane ids")
                ids = [l["id"] for l in lanes.interrupted_lanes() if want is None or l["id"] in want]
                if ids:
                    threading.Thread(target=lanes.resume_interrupted, args=(seat_ids, 3.0, ids), daemon=True, name="resume-interrupted").start()
                    self.office.emit("lane", f"CEO resumed {len(ids)} interrupted lane{'s' if len(ids) > 1 else ''}", None, "good")
                return self._json(200, {"ok": True, "resuming": ids})
            if path == "/api/lanes/front":                  # a backlog lane to the head of the queue
                return self._json(200, {"ok": True, "lane": lanes.to_front(str(body.get("id", "")))})
            if path == "/api/lanes/stop":
                lane = lanes.stop_lane(str(body.get("id", "")))
                self.office.emit("lane", f"CEO stopped office lane '{lane['title']}'", lane.get("seat"), "warn")
                return self._json(200, {"ok": True, "lane": lane})
            if path == "/api/lanes/resume":
                lane = lanes.resume_lane(str(body.get("id", "")), body.get("seat"), seat_ids)
                self.office.emit("lane", f"CEO resumed office lane '{lane['title']}'", lane.get("seat"))
                return self._json(200, {"ok": True, "lane": lane})
            if path == "/api/checkpoint":
                text = checkpoint.render(snap)
                where = None if self.demo else checkpoint.write(snap, self.office.cfg)
                if where:
                    self.office.emit("checkpoint", f"Checkpoint saved to {where}", level="good")
                return self._json(200, {"ok": True, "path": where, "markdown": text})
            if path == "/api/usage/refresh":
                if body.get("seat") and body.get("seat") == (getattr(self.office, "copilot_meta", None) or {}).get("id"):
                    self.office.credits.poke()                  # the Copilot seat's plan is read by its own poller
                else:
                    self.office.usage.poke(body.get("seat"))
                return self._json(200, {"ok": True})
        except (ValueError, KeyError, json.JSONDecodeError, RecursionError) as e:
            return self._json(400, {"error": str(e)})
        except RuntimeError as e:
            return self._json(500, {"error": str(e)})
        except Exception as e:
            return self._json(500, {"error": f"Internal error: {type(e).__name__}"})
        return self._json(404, {"error": "No such action"})


def serve(port: int, demo: bool = False) -> None:
    config.ensure_dirs()
    if not demo:
        if config.lock_down():                             # folders 0700, the files in them 0600
            print("Tightened the permissions of the office's own files.", flush=True)
        lanes.REPO_UMASK = os.umask(0o077)                 # and every file it writes from now on (a worktree keeps yours)
    if demo:
        from .demo import DemoOffice
        office = DemoOffice()
    else:
        from .snapshot import Office
        office = Office()
    if not demo:
        office.inbox = messaging.Inbox()
        if office.inbox.start():
            def on_inbox(item, office=office):
                if item.get("dir") != "in":
                    return
                who = item.get("from_name") or "A session"
                seat = next((s["id"] for s in office.get().get("seats", []) for x in s.get("sessions", [])
                             if x.get("socket") and "uds:" + x["socket"] == item.get("from")), None)
                office.emit("reply", f"{who} replied to the CEO: {item.get('text', '')[:90]}", seat, "good")
            office.inbox.listeners.append(on_inbox)
        else:
            office.inbox = None
    import faulthandler
    faulthandler.enable()                                  # a watchdog's abort (or a crash) prints every thread's stack
    try:
        office.build()
    except Exception as e:                                 # a config that breaks the first refresh: serve, and say so
        if hasattr(office, "faults"):
            office.faults.fault("The refresh", e)
        print(f"The first refresh failed: {type(e).__name__}: {e}", flush=True)
    threading.Thread(target=office.run, daemon=True, name="office").start()
    Handler.office = office
    Handler.token = config.api_token() if not demo else "demo"
    Handler.port = port
    Handler.demo = demo
    Handler.same_user = (getattr(office, "cfg", {}) or {}).get("same_user_only", True) is not False
    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    httpd.daemon_threads = True
    print(f"Claude Office {'(demo) ' if demo else ''}is open at http://127.0.0.1:{port}", flush=True)
    sdnotify.notify("READY=1\nSTATUS=Refreshing every 4 s")   # under Type=notify: started (and watched from here on)
    def _term(*_):
        raise KeyboardInterrupt   # systemd stops us with SIGTERM: shut down cleanly so careers and the inbox close

    try:
        signal.signal(signal.SIGTERM, _term)
    except ValueError:            # not the main thread (tests)
        pass
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        sdnotify.notify("STOPPING=1")
        httpd.server_close()
        office.stop.set()
        if getattr(office, "inbox", None):
            office.inbox.stop()
        if getattr(office, "career", None):
            office.career.flush()
