"""The office as one picture: seats, who sits at which desk, the server room, the whiteboard, and the news.

``Office`` refreshes a snapshot on a background thread (sessions every few seconds, plan usage on its own
poller) so the page always gets an instant answer. ``quick_seats`` is the light version the CLI and lane
runner use to ask the divider for a seat without starting the whole office.
"""
from __future__ import annotations

import contextlib
import fnmatch
import json
import math
import os
from datetime import datetime
import re
import shutil
import subprocess
import threading
import time
from collections import deque
from pathlib import Path

from . import health as lanehealth
from . import announce, asks, brain, budgets, rescue, cabinet, checkpoint, config, egress, prelimit, promises, divider, forecast, lanes, loose, prs, risk, sdnotify, seats as seatmod, sessions, standup, trust, weeks
from .career import CATALOGUE, Career
from . import save as save_mod
from . import utilities
from .faults import Faults
from .presence import Presence
from .reminders import Reminders
from .history import DayLedger, HistoryStore
from .tokens import TokenLedger
from .live import LiveOffice, public
from .voice import Announcer

try:  # written by the Astra lane; the office still runs without it
    from .codex_seat import read_codex_seat
except Exception:  # pragma: no cover
    read_codex_seat = None
from . import copilot_seat

THRESHOLDS = (50, 80, 95)
FORECAST_WINDOWS = forecast.BURN_WINDOWS                       # how far back the burn rate looks (forecast.py)


def collisions(snap: dict) -> list[dict]:
    """Live sessions that wrote in the same working tree in the last 15 minutes: [{root, who: [{id, name, seat}],
    same_file}], same_file when two of them wrote the same file (sessions.touch_of)."""
    by_root: dict = {}
    for s in snap.get("seats", []):
        for x in s.get("sessions", []):
            t = x.get("touch")
            if not t or not x.get("live", True):
                continue
            for root in t.get("roots") or {}:
                by_root.setdefault(root, []).append((x, s["id"]))
    out = []
    for root, xs in sorted(by_root.items()):
        if len(xs) < 2:
            continue
        files = [set(((x.get("touch") or {}).get("files") or {}).get(root) or {}) for x, _ in xs]   # this tree's files only
        same = any(files[i] & files[j] for i in range(len(files)) for j in range(i + 1, len(files)))
        out.append({"root": root, "same_file": same, "who": [{"id": x["id"], "name": x.get("name") or "a session", "seat": sid} for x, sid in xs]})
    return out


def _iso_ts(v) -> float | None:
    """An ISO time from GitHub ("2026-10-19T08:00:00Z") as epoch seconds, or None."""
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp() if v else None
    except ValueError:
        return None


def attention_key(a: dict) -> str:
    """What a Needs-you item is about, without the numbers that change as it ticks ("usage at 91%" stays one item)."""
    if a.get("ask"):
        return "ask:" + a["ask"]
    if a.get("interrupted"):
        return "interrupted:"
    if a.get("collision"):
        return f"collision:{a['collision']}"
    if a.get("bakeoff"):
        return f"bakeoff:{a['bakeoff']}"
    if a.get("promise"):
        return f"promise:{a['promise']}"
    if a.get("trust"):                                    # a claim its transcript contradicts (before its lane's own items)
        return f"trust:{a['trust']}"
    if a.get("lane"):                                     # waiting for a seat and failed are two things to snooze
        return f"lane:{a['lane']}:{a.get('status') or ''}"
    if a.get("unit"):
        return f"unit:{a['unit']}"
    if a.get("risk"):                                     # a new risky call is a new item
        return f"risk:{a['risk']}"
    kind = "ci" if a.get("ci") else "review" if a.get("review") else "ghost" if a.get("ghost") else "loop" if a.get("loop") else re.sub(r"[\d.,:%~]+", "#", a.get("text", ""))[:60]
    return f"{kind}:{a.get('seat') or ''}:{a.get('session') or ''}"


GHOST_WINDOW, GHOST_RISE = 40 * 60, 3.0     # a 5-hour window that rises 3 points in 40 minutes with nothing running here


def ghost_use(rows: list, last_local: float | None, working: bool, now: float) -> dict | None:
    """Plan use that this machine did not make: the 5-hour reading rose while no session here made an API call, so
    claude.ai, the desktop app, another computer or a shared login is using the seat. rows: [fetched_at, 5h %, week %].
    None when the rise is explained, too small, or crosses a reset."""
    if working:
        return None
    since = max(now - GHOST_WINDOW, (last_local or 0) + 120)     # usage readings lag the calls that cause them
    pts = [(r[0], r[1]) for r in rows if r[1] is not None and r[0] >= since]
    if len(pts) < 2 or any(b[1] < a[1] - 1 for a, b in zip(pts, pts[1:])):   # a drop is a reset: start again
        return None
    rise = pts[-1][1] - pts[0][1]
    if rise < GHOST_RISE:
        return None
    return {"rise": round(rise, 1), "minutes": max(1, round((pts[-1][0] - pts[0][0]) / 60)), "since": pts[0][0]}


class Quiet:
    """Do not disturb (until when) and snoozed Needs-you items (key -> until when), shared by every screen."""

    def __init__(self, path: Path | None):
        self.path, self.lock = path, threading.Lock()
        d = config.read_state(path) if path else None
        self.data = {"dnd_until": 0.0, "snoozed": {}}
        if isinstance(d, dict):                           # a hand-edited file never stops the office from starting
            if isinstance(d.get("dnd_until"), (int, float)) and not isinstance(d["dnd_until"], bool):
                self.data["dnd_until"] = float(d["dnd_until"])
            if isinstance(d.get("snoozed"), dict):
                self.data["snoozed"] = {str(k): float(v) for k, v in d["snoozed"].items() if isinstance(v, (int, float)) and not isinstance(v, bool)}

    def get(self) -> dict:
        with self.lock:
            return {"dnd_until": self.data["dnd_until"], "snoozed": dict(self.data["snoozed"])}

    def _save(self) -> None:
        now = time.time()
        self.data["snoozed"] = {k: v for k, v in self.data["snoozed"].items() if v > now}
        if self.path:
            try:
                self.path.write_text(json.dumps(self.data))
            except OSError:
                pass

    def dnd(self, minutes: int) -> float:
        with self.lock:
            self.data["dnd_until"] = time.time() + minutes * 60 if minutes else 0
            self._save()
            return self.data["dnd_until"]

    def snooze(self, key: str, minutes: int) -> None:
        with self.lock:
            if minutes:
                self.data["snoozed"][key] = time.time() + minutes * 60
            else:
                self.data["snoozed"].pop(key, None)
            self._save()


class UsageHistory:
    """Usage readings over time, so the office can say whether a seat lasts until its reset."""

    def __init__(self):
        self.path = config.STATE_DIR / "usage-history.json"
        data = config.read_state(self.path)
        self.data = data if isinstance(data, dict) else {}
        self._saved = time.time()

    def record(self, seat_id: str, usage: dict | None, now: float) -> None:
        if not usage or not usage.get("fetched_at"):
            return
        rows = self.data.setdefault(seat_id, [])
        if rows and rows[-1][0] >= usage["fetched_at"]:
            return
        p5 = (usage.get("five_hour") or {}).get("pct")
        pw = (usage.get("weekly") or {}).get("pct")
        rows.append([usage["fetched_at"], p5, pw])
        cut = now - 8 * 3600
        self.data[seat_id] = [r for r in rows if r[0] >= cut][-500:]
        if now - self._saved > 300:
            try:
                self.path.write_text(json.dumps(self.data))
                self._saved = now
            except OSError:
                pass

    def forecast(self, seat_id: str, usage: dict | None, now: float) -> dict:
        return forecast.burn(self.data.get(seat_id) or [], usage, now)


def list_units(patterns: list[str]) -> list[dict]:
    try:
        r = subprocess.run(["systemctl", "--user", "list-units", "--type=service", "--all", "--output=json",
                            "--no-pager"], capture_output=True, text=True, timeout=8)
        units = json.loads(r.stdout or "[]")
    except (OSError, ValueError, subprocess.SubprocessError):
        return []
    out = []
    for u in units:
        name = u.get("unit", "")
        if not any(fnmatch.fnmatch(name, p) for p in patterns):
            continue
        if u.get("load") == "not-found":
            continue
        out.append({"unit": name, "active": u.get("active"), "sub": u.get("sub"),
                    "description": u.get("description") or name})
    out.sort(key=lambda u: (u["active"] != "active", u["unit"]))
    return out


def programme_for(cfg: dict, *texts: str | None) -> dict | None:
    blob = " ".join(t for t in texts if t)
    for rule in cfg.get("programmes") or []:
        m = rule.get("match")
        if m and m.lower() in blob.lower():
            return {"name": rule.get("name", m), "url": rule.get("url"), "key": m}
    for t in texts:  # fall back to the unit prefix: "apollo-lane-l12-..." -> "apollo"
        if t and "-lane-" in t:
            key = t.split("-lane-")[0]
            return {"name": key, "url": None, "key": key}
    return None


def _codex_seat(meta: dict, now: float, faults: Faults | None = None) -> dict:
    data = {}
    if read_codex_seat:
        try:
            data = read_codex_seat(home=str(config.HOME), now=now) or {}
            if faults:
                faults.ok("The Codex reader")
        except Exception as e:  # a format change in ~/.codex must not take the office down
            data = {"error": f"{type(e).__name__}: {e}"}
            if faults:
                faults.fault("The Codex reader", e, meta.get("id"))
    usage = data.get("usage")
    view = None
    if usage:
        view = {"fetched_at": usage.get("observed_at"), "error": None, "scoped": [], "stale": False,
                "five_hour": usage.get("five_hour") and {"pct": usage["five_hour"]["pct"],
                                                         "resets_at": usage["five_hour"].get("resets_at")},
                "weekly": usage.get("weekly") and {"pct": usage["weekly"]["pct"],
                                                   "resets_at": usage["weekly"].get("resets_at")},
                "observed": True}
        for key in ("five_hour", "weekly"):
            w = view.get(key)
            if w and w.get("resets_at") and w["resets_at"] < now:
                view[key] = {"pct": 0.0, "resets_at": None, "reset_since_read": True}
    # The gpt wrapper around Codex when it is installed (as lanes.py finds it), otherwise the Codex CLI itself.
    wrapper = shutil.which("gpt") or (config.HOME / ".local" / "bin" / "gpt").exists()
    sess = []
    for s in data.get("sessions") or []:
        if not s.get("live") and (now - (s.get("updated_at") or 0)) > 3 * 3600:
            continue
        state = {"working": "working", "idle": "idle", "done": "done"}.get(s.get("state"), "idle")
        sess.append({
            "id": s.get("id"), "seat": meta["id"], "pid": s.get("pid"), "kind": "lane",
            "name": Path(s.get("cwd") or "codex").name or "codex", "unit": s.get("unit"), "terminal": None,
            "cwd": s.get("cwd"), "started_at": s.get("started_at"), "updated_at": s.get("updated_at"),
            "quiet_s": round(now - s["updated_at"]) if s.get("updated_at") else None,
            "state": state, "live": bool(s.get("live")), "activity": sessions.redact(s.get("activity")) or "Thinking",
            "activity_kind": "type" if (s.get("activity") or "").startswith(("Running", "Editing")) else "think",
            "title": None, "task": sessions.redact(s.get("task")), "last_text": sessions.redact(s.get("last_message")),
            "model": s.get("model"), "risks": list(s.get("risks") or []),      # the risky-action watch (codex_seat._risks)
            "tool_calls": None, "recent": [], "tokens_total": (s.get("tokens") or {}).get("total"),
            "state_file": None, "report_file": None, "report_status": None, "transcript": s.get("rollout"),
            "resume_cmd": (f"gpt -R {s.get('id')} \"...\"" if wrapper else f"codex resume {s.get('id')}") if s.get("id") else None,
        })
    return dict(meta, start_cmd='gpt -w -C "$PWD" "your task"' if wrapper else 'codex -C "$PWD"',
                account={"name": "ChatGPT plan", "email": None, "org": None, "role": None},
                health={"state": "ok" if data.get("available", True) else "login",
                        "detail": data.get("error") or "Codex CLI", "tier": data.get("model") or meta.get("model"),
                        "subscription": "chatgpt"},
                usage=view, model=data.get("model"), sessions=sess)


def _copilot_seat(meta: dict, now: float, poll: dict | None, cfg: dict, faults: Faults | None = None) -> dict:
    """The Copilot seat as the page sees it: its runs as sessions, and its plan's AI credits as `credits` (it has no
    5-hour or weekly window, so `usage` stays None and nothing draws a ring it does not have)."""
    try:
        data = copilot_seat.read_copilot_seat(home=str(config.HOME), now=now)
        if faults:
            faults.ok("The Copilot reader")
    except Exception as e:  # a format change in ~/.copilot must not take the office down
        data = {"sessions": [], "error": f"{type(e).__name__}: {e}"}
        if faults:
            faults.fault("The Copilot reader", e, meta.get("id"))
    st = config.copilot_settings(cfg)
    sess = []
    for x in data.get("sessions") or []:
        if not x.get("live") and now - (x.get("updated_at") or 0) > 3 * 3600:
            continue
        act = x.get("activity") or ("Thinking" if x.get("live") else "Finished")
        lane = bool(x.get("prompt")) or str(x.get("unit") or "").endswith(".service") or not x.get("live")
        sess.append({
            "id": x.get("id"), "seat": meta["id"], "pid": x.get("pid"), "kind": "lane" if lane else "desk",
            "name": Path(x.get("cwd") or "copilot").name or "copilot", "unit": x.get("unit"), "terminal": None,
            "cwd": x.get("cwd"), "started_at": x.get("started_at"), "updated_at": x.get("updated_at"),
            "quiet_s": round(now - x["updated_at"]) if x.get("updated_at") else None,
            "state": {"working": "working", "waiting": "waiting", "idle": "idle"}.get(x.get("state"), "done"), "live": bool(x.get("live")),
            "activity": sessions.redact(act), "activity_kind": "type" if act.startswith(("Running", "Editing")) else "think",
            "title": None, "task": sessions.redact(x.get("task")), "last_text": sessions.redact(x.get("last_message")),
            "model": x.get("model"), "effort": x.get("effort"), "risks": list(x.get("risks") or []),
            "tool_calls": x.get("tool_calls"), "recent": [], "tokens_total": (x.get("tokens") or {}).get("total"),
            "credits": x.get("credits"),                     # what this run used, once Copilot writes it (at its end)
            "lane_credits": x.get("lane_credits"),           # the AI Credits lines in the log it writes to, summed
            "state_file": None, "report_file": None, "report_status": None, "transcript": None,
            "resume_cmd": f"copilot --resume={x.get('id')}" if x.get("id") else None,
        })
    plan = copilot_seat.credits_view(poll, st, now)
    return dict(meta, start_cmd="copilot", account={"name": "GitHub Copilot", "email": None, "org": None, "role": None},
                health={"state": "ok", "detail": "Copilot CLI" + (f" · {st['model']}, {st['effort']} effort" if st.get("model") else ""),
                        "tier": f"Copilot {plan['plan'].title()}" if plan and plan.get("plan") else "Copilot",
                        "subscription": "copilot"},
                usage=None, credits=plan, sessions=sess)


def quick_seats(now: float | None = None) -> list[dict]:
    """Seats with health, cached usage and running lane counts: enough for the divider."""
    now = now or time.time()
    cfg = config.load_config()
    claude = config.discover_claude_seats(cfg)
    raw_usage = {}
    try:
        raw_usage = json.loads((config.STATE_DIR / "usage-cache.json").read_text())
    except (OSError, ValueError):
        pass
    if any(now - (raw_usage.get(s["id"]) or {}).get("fetched_at", 0) > 600 for s in claude):
        # Nobody (no running office) has looked lately: read the plans now so the pick is not a guess.
        poller = seatmod.UsagePoller(claude)
        poller.tick()
        raw_usage = {s["id"]: poller.get(s["id"]) for s in claude}
    cache = sessions.TranscriptCache()
    out = []
    for s in claude:
        live = sessions.list_sessions(s, cache, now)
        out.append(dict(s, health=seatmod.credential_meta(s["config_dir"], now),
                        usage=seatmod.usage_view(raw_usage.get(s["id"]), now),
                        lanes=sum(1 for x in live if x["kind"] == "lane")))
    meta = config.codex_seat_meta(cfg)
    if meta:
        c = _codex_seat(meta, now)
        out.append(dict(c, lanes=sum(1 for x in c["sessions"] if x.get("live"))))
    meta = config.copilot_seat_meta(cfg)
    if meta:
        poll = copilot_seat.CreditPoller(config.STATE_DIR / "copilot-usage.json").get()   # the office's last reading
        c = _copilot_seat(meta, now, poll, cfg)
        out.append(dict(c, lanes=sum(1 for x in c["sessions"] if x.get("live") and x["kind"] == "lane")))
    return out


def _rank(xs: list, q: float) -> float:
    """The nearest-rank percentile: the smallest value with at least q of them at or below it."""
    xs = sorted(xs)
    return xs[max(0, min(len(xs) - 1, math.ceil(q * len(xs)) - 1))] if xs else 0.0


class Office(LiveOffice):
    def __init__(self, demo: bool = False):
        self.init_live()
        self.demo = demo
        self.announcer = Announcer()
        self._build_lock = threading.RLock()
        self.cfg = config.load_config()
        self.claude_seats = config.discover_claude_seats(self.cfg)
        self.codex_meta = config.codex_seat_meta(self.cfg)
        self.copilot_meta = config.copilot_seat_meta(self.cfg)
        self.credits = copilot_seat.CreditPoller(config.STATE_DIR / "copilot-usage.json",
                                                 config.copilot_settings(self.cfg)["poll_seconds"])   # Copilot's plan (gh api)
        self._copilot: dict | None = None
        self._copilot_at = 0.0
        self.cache = sessions.TranscriptCache()
        self.usage = seatmod.UsagePoller(self.claude_seats, self.cfg.get("usage_poll_seconds", 150))
        self.history = UsageHistory()
        self._ghost_said: dict = {}                 # seat -> when its ghost use last made news (once an hour)
        self.loose = loose.LooseEnds(config.STATE_DIR / "loose-roots.json")
        self.prs = prs.PullRequests()
        self.asks = asks.Asks(config.STATE_DIR / "asks.json")
        self.cabinet = cabinet.Cabinet()
        self.quiet = Quiet(config.STATE_DIR / "quiet.json")
        self.risk_seen = risk.Seen(config.STATE_DIR / "risks-seen.json")
        self.brain = brain.Brain(config.STATE_DIR / "ai")                 # the opt-in analyst (brain.py)
        self.trust = trust.Store(config.STATE_DIR / "trust.json")         # reports' claims against their transcripts
        self._collide_said: dict = {}
        self.save = save_mod.Save(config.STATE_DIR / "save.json")        # the CEO's game, shared by every screen
        self.utilities = utilities.Utilities(config.STATE_DIR / "utilities.json")   # disk and memory the AI team uses
        egress.init(config.STATE_DIR / "egress.json")                   # outbound calls, counted across restarts
        self.promises = promises.Promises(config.STATE_DIR / "promises.json")   # the CEO's promises, kept by lanes' reports
        self.nudged: dict = {}                      # session id -> when the stuck rescuer nudged it (rescue.py)
        self.prelimit = prelimit.PreLimit(config.STATE_DIR / "prelimit.json")   # lanes asked to save their notes before a limit
        self.health_asked = lanehealth.Restarter(config.STATE_DIR / "health.json")   # sessions asked to save and restart (lane health)
        self.health_helpers = lanehealth.Helpers()
        self._health_folders: tuple = (0.0, {})     # (when, session id -> its transcript folder)
        self._gh_map: tuple = (0.0, {})            # (when, repo folder name -> owner/name on GitHub)
        self.events: deque = deque(maxlen=400)
        self._events_path = config.STATE_DIR / "events.jsonl"
        self._load_events()
        self.samples = HistoryStore(config.STATE_DIR / "history.jsonl", self._events_path,
                                    lanes_path=config.DATA_DIR / "lanes", ledger=DayLedger(config.STATE_DIR / "days.json"))
        self._ledger_at = 0.0
        self.career = Career(config.STATE_DIR / "career.json")
        self.weeks = weeks.Weeks(config.STATE_DIR / "weeks.json")
        self.presence = Presence()
        self.reminders = Reminders(config.STATE_DIR / "reminders.json")
        self.announcements = announce.default()          # the CEO's pinned notes (announce.py)
        self.tokens = TokenLedger(config.STATE_DIR / "tokens.json", [], config.HOME / ".codex" / "sessions")
        self.snapshot: dict = {}
        self._prev: dict | None = None
        self._reported: set[str] = set()
        self._units: list[dict] = []
        self._units_at = 0.0
        self._codex: dict | None = None
        self._codex_at = 0.0
        self.stop = threading.Event()
        self.faults = Faults(lambda kind, text, seat, level: self.emit(kind, text, seat, level))   # office problems, said once (faults.py)
        self.usage.on_fault, self.usage.on_ok = (lambda e: self.faults.fault("Plan readings", e)), (lambda: self.faults.ok("Plan readings"))
        self.credits.on_fault = lambda e: self.faults.fault("Copilot plan readings", e, (self.copilot_meta or {}).get("id"))
        self.credits.on_ok = lambda: self.faults.ok("Copilot plan readings")
        self.perf: deque = deque(maxlen=120)              # the last refreshes: (seconds, {phase: seconds}) for the doctor
        self._phases: dict = {}
        self.light = False                                # refreshing every 12 s instead of 4 while the machine is busy

    # -- events --------------------------------------------------------------------------------------------
    def _load_events(self) -> None:
        try:
            lines = self._events_path.read_text().splitlines()[-400:]
            for l in lines:
                self.events.append(json.loads(l))
        except (OSError, ValueError):
            pass

    _events_lock = threading.Lock()

    def emit(self, kind: str, text: str, seat: str | None = None, level: str = "info", ts: float | None = None, extra: dict | None = None):
        ev = public({"ts": time.time() if ts is None else ts, "kind": kind, "text": text, "seat": seat, "level": level, **(extra or {})})
        with self.condition:
            self.events.append(ev)
            self.notify_news(ev)
        quiet = getattr(self, "quiet", None)
        if not (quiet and quiet.get()["dnd_until"] > time.time()):   # do not disturb: Jarvis keeps quiet too
            self.announcer.announce(ev, self.cfg, demo=self.demo)
        try:
            config.STATE_DIR.mkdir(parents=True, exist_ok=True)
            with self._events_lock:                       # one writer at a time: no line lost to a rotation
                with open(self._events_path, "a") as f:
                    f.write(json.dumps(ev) + "\n")
                if self._events_path.stat().st_size > 2_000_000:   # the newest 1,000 to a new file, put in place whole
                    keep = self._events_path.read_text(errors="replace").splitlines()[-1000:]
                    tmp = self._events_path.with_suffix(".jsonl.tmp")
                    tmp.write_text("\n".join(keep) + "\n")
                    os.replace(tmp, self._events_path)
        except OSError:
            pass

    def _diff(self, prev: dict, cur: dict) -> None:
        pseats = {s["id"]: s for s in prev.get("seats", [])}
        for s in cur["seats"]:
            p = pseats.get(s["id"])
            if not p:
                continue
            psess = {x["id"]: x for x in p["sessions"] if x.get("live", True)}
            csess = {x["id"]: x for x in s["sessions"] if x.get("live", True)}
            for sid, x in csess.items():
                if sid not in psess:
                    what = "lane" if x["kind"] == "lane" else "session"
                    self.emit("arrive", f"{x['name']} sat down at {s['label']} ({what})", s["id"])
                else:
                    was = psess[sid]["state"]
                    if x["state"] == "limited" and was != "limited":
                        self.emit("limit", f"{x['name']} on {s['label']} hit the usage limit", s["id"], "warn")
                    if x["state"] == "stuck" and was != "stuck":
                        self.emit("stuck", f"{x['name']} on {s['label']} has been quiet for 15+ minutes", s["id"], "warn")
                    if x.get("report_status") and not psess[sid].get("report_status") and sid not in self._reported:
                        self._reported.add(sid)
                        self._report_news(sid, x, x.get("trust"), s, cur.get("now") or time.time())
                    elif x.get("trust") and x.get("report_status"):  # a verdict that changed (the tests passed after all)
                        old = self.trust.get(sid)
                        if old and old.get("level") != x["trust"]["level"]:
                            self.trust.put(sid, dict(old, **x["trust"], at=cur.get("now") or time.time()))
            for sid, x in psess.items():
                if sid not in csess:
                    rf = x.get("report_file")                # a report written just before it left: how lanes end
                    if sid not in self._reported and rf and os.path.exists(rf):
                        status = sessions.first_line(rf)
                        if status:
                            self._reported.add(sid)
                            self._report_news(sid, dict(x, report_status=status), trust.trust_of(status, x.get("test_ok"), x.get("test_at"), x.get("edit_at")), s, cur.get("now") or time.time())
                    self.emit("leave", f"{x['name']} left {s['label']}", s["id"])
            for key, label in (("five_hour", "5-hour window"), ("weekly", "weekly allowance")):
                a = ((p.get("usage") or {}).get(key) or {}).get("pct")
                b = ((s.get("usage") or {}).get(key) or {}).get("pct")
                if a is None or b is None:
                    continue
                for t in THRESHOLDS:
                    if a < t <= b:
                        self.emit("usage", f"{s['label']} passed {t}% of its {label}", s["id"],
                                  "bad" if t >= 95 else "warn" if t >= 80 else "info")
                if a - b >= 25:
                    self.emit("reset", f"{s['label']} {label} reset: back to {b:.0f}%", s["id"], "good")
            a, b = (p.get("credits") or {}).get("included_pct"), (s.get("credits") or {}).get("included_pct")
            if a is not None and b is not None:                # Copilot: its included AI credits used up, then billed
                for t in (80, 100):
                    if a < t <= b:
                        inc = (s.get("credits") or {}).get("included") or 0
                        self.emit("usage", f"{s['label']} used {t}% of its {inc:,.0f} included AI credits"
                                  + (": what follows is billed as overage" if t == 100 and (s.get("credits") or {}).get("overage_permitted") else ""),
                                  s["id"], "warn")
            ph, ch = (p.get("health") or {}).get("state"), (s.get("health") or {}).get("state")
            if ph and ch and ph != ch and ch == "login":
                self.emit("login", f"{s['label']} needs /login", s["id"], "bad")
        plane = {l["id"]: l for l in prev.get("lanes", [])}
        for l in cur.get("lanes", []):
            was = plane.get(l["id"])
            if was and was.get("status") != l.get("status"):
                lvl = {"done": "good", "blocked": "warn", "failed": "bad", "waiting": "warn"}.get(l["status"], "info")
                seat = f" on {l['seat']}" if l.get("seat") and l["status"] == "running" else ""
                self.emit("lane", f"Office lane '{l['title']}' is {l['status']}{seat}", l.get("seat"), lvl)

    # -- build ---------------------------------------------------------------------------------------------
    def build(self) -> dict:
        with self._build_lock:
            t = time.perf_counter()
            self._phases, self._lap = {}, t
            snap = self._build()
            took = time.perf_counter() - t
            self._phases["publish"] = max(0.0, took - sum(self._phases.values()))
            self._builds = getattr(self, "_builds", 0) + 1
            if self._builds > 1:                              # the first, cold refresh is no guide to the rest
                self.perf.append((took, self._phases))
            return snap

    def _mark(self, phase: str) -> None:
        """The time since the last mark goes to this phase of the refresh (perf_view)."""
        t = time.perf_counter()
        self._phases[phase] = self._phases.get(phase, 0.0) + t - getattr(self, "_lap", t)
        self._lap = t

    def perf_view(self) -> dict:
        """What a refresh costs: median and 95th percentile over the last ones, and where the time goes."""
        runs = list(self.perf)
        if not runs:
            return {"builds": 0, "light": self.light}
        ms = lambda xs, q: round(_rank(xs, q) * 1000, 1)
        totals = [t for t, _ in runs]
        names = {k for _, ph in runs for k in ph}
        phases = {k: ms([ph.get(k, 0.0) for _, ph in runs], 0.5) for k in sorted(names)}
        slow = max(phases, key=phases.get) if phases else None
        return {"builds": len(runs), "p50_ms": ms(totals, 0.5), "p95_ms": ms(totals, 0.95), "max_ms": round(max(totals) * 1000, 1),
                "phases_p50_ms": phases, "slowest_phase": slow, "light": self.light}

    def _busy(self) -> bool:
        """Run light while refreshes are slow (p95 over 1.5 s) or the machine is loaded past its cores; back to normal
        below 1 s and the core count, so it does not flap."""
        recent = [t for t, _ in list(self.perf)[-30:]]
        p95 = _rank(recent, 0.95) if len(recent) >= 10 else 0.0          # ten refreshes before judging them
        try:
            load = os.getloadavg()[0] / (os.cpu_count() or 1)
        except OSError:
            load = 0.0
        if self.light:
            return p95 > 1.0 or load > 1.0
        return p95 > 1.5 or load > 1.5

    def _build(self) -> dict:
        now = time.time()
        cfg = self.cfg = config.load_config()
        self.claude_seats = config.discover_claude_seats(cfg)
        self.usage.seats = self.claude_seats
        self.tokens.claude_dirs = [(s["id"], Path(s["config_dir"])) for s in self.claude_seats]
        meta = config.codex_seat_meta(cfg)
        if meta != self.codex_meta:
            self._codex = None
        self.codex_meta = meta
        meta = config.copilot_seat_meta(cfg)
        if meta != self.copilot_meta:
            self._copilot = None
        self.copilot_meta = meta
        self.credits.every = config.copilot_settings(cfg)["poll_seconds"]
        extra = [m for m in (self.codex_meta, self.copilot_meta) if m]
        div_ids = [s["id"] for s in self.claude_seats] + [m["id"] for m in extra]
        div = divider.load(div_ids, {m["id"]: m["kind"] for m in extra})
        seats_out = []
        keep = set()
        for s in self.claude_seats:
            try:
                live = sessions.list_sessions(s, self.cache, now)
                self.faults.ok(f"Reading {s['label']}")
            except Exception as e:  # one unreadable seat must not freeze the whole office
                live = []
                self.faults.fault(f"Reading {s['label']}", e, s["id"])
            keep.update(x["transcript"] for x in live if x.get("transcript"))
            health = seatmod.credential_meta(s["config_dir"], now)
            seats_out.append(dict(s, account=seatmod.account_meta(s["account_file"]), health=health,
                                  usage=seatmod.usage_view(self.usage.get(s["id"]), now), sessions=live))
        self.cache.forget_except(keep)
        if self.codex_meta:
            if now - self._codex_at > 8 or self._codex is None:
                self._codex = _codex_seat(self.codex_meta, now, self.faults)
                self._codex_at = now
            seats_out.append(self._codex)
        if self.copilot_meta:
            if now - self._copilot_at > 8 or self._copilot is None:
                self._copilot = _copilot_seat(self.copilot_meta, now, self.credits.get(), cfg, self.faults)
                self._copilot_at = now
            seats_out.append(self._copilot)
        here = {f"Reading {x['label']}" for x in self.claude_seats}      # problems of parts no longer here are dropped
        beacon = cfg.get("beacon") if isinstance(cfg.get("beacon"), dict) else {}
        self.faults.forget(lambda part: not ((part.startswith("Reading ") and part not in here) or (part == "The Codex reader" and not self.codex_meta)
                                             or (part in ("The Copilot reader", "Copilot plan readings") and not self.copilot_meta)
                                             or (part == "The beacon file" and not beacon.get("path"))))
        self._mark("seats")
        limits = lanes.read_limits()
        for s in seats_out:
            self.history.record(s["id"], s.get("usage"), now)
            s["forecast"] = self.history.forecast(s["id"], s.get("usage"), now)
            live = [x for x in s["sessions"] if x.get("live", True)]
            sc = div["seats"].get(s["id"], divider.default_for(s.get("kind")))
            s["lanes"] = sum(1 for x in live if x["kind"] == "lane")
            s["desks"] = sum(1 for x in live if x["kind"] == "desk")
            s["divider"] = sc
            s["room"] = divider.room_view(s, now)          # the week left per day to its reset (the divider's ranking)
            s["resting_until"] = limits.get(s["id"])
            t1 = sum((x.get("tokens_1h") or {}).get("fresh", 0) for x in live)
            s["tokens_1h"] = t1
            s["tokens_1h_all"] = t1 + sum((x.get("tokens_1h") or {}).get("cached", 0) for x in live)   # the live burn meter
            s["status"] = self._seat_status(s, sc, live)
            # A pace measured while lanes ran says nothing once the seat stops working: don't raise an alarm on it.
            for fc in (s.get("forecast") or {}).values():
                if fc.get("state") == "runs_out" and s["status"] != "working":
                    fc["state"] = "paused"
            for x in s["sessions"]:
                prog = programme_for(cfg, x.get("unit"), x.get("name"), x.get("cwd"), x.get("task"))
                x["programme"] = prog
        for seat_id, w in self.weeks.observe(seats_out, now, seed=weeks.seed_from_history(config.STATE_DIR / "history.jsonl")):
            label = next((s.get("label") for s in seats_out if s["id"] == seat_id), seat_id)
            if w.get("score") is not None:                 # a week closed: its score is news
                self.emit("par", f"{label} finished the week: {w['name']} ({w['why']})", seat_id, "good" if w["score"] <= 0 else "info")
        for s in seats_out:
            if s.get("kind") == "claude":
                s["par"] = self.weeks.card(s["id"], (s.get("forecast") or {}).get("weekly"), now)
        if now - self._units_at > 10:
            self._units = list_units(cfg.get("watch_units") or [])
            self._units_at = now
        self._mark("units")
        lane_list = lanes.list_lanes()
        if self.copilot_meta:                              # a Copilot lane's credits so far: its runs' AI Credits lines
            for l in lane_list:
                if any(r.get("seat") == self.copilot_meta["id"] for r in l.get("runs") or []):
                    l["credits"] = copilot_seat.log_credits(lanes.lane_dir(l["id"]) / "lane.log")
        from . import messaging
        direct = {l.get("pid") for l in lane_list if l.get("allow_messages") is True and l.get("pid")}
        by_pid = {l["pid"]: l for l in lane_list if l.get("pid") and l.get("status") == "running"}
        for s in seats_out:
            for x in s["sessions"]:
                lane = by_pid.get(x.get("pid")) if x.get("live", True) else None
                if lane:
                    # An office lane goes by the title the CEO gave it, not the folder-derived session name.
                    x["lane_id"], x["session_name"], x["name"] = lane["id"], x.get("name"), lane.get("title") or x.get("name")
                if s.get("kind") == "codex":
                    x["talk"] = "none"
                elif s.get("kind") == "copilot":
                    x["talk"] = "none" if x.get("live", True) else "followup"   # a finished run continues with --resume
                elif not x.get("live", True):
                    x["talk"] = "followup"
                elif messaging.valid_target(x.get("socket")):
                    x["talk"] = "direct" if x.get("pid") in direct else "review"
                else:
                    x["talk"] = "later"   # running without a message socket: follow up once it finishes
        inbox = getattr(self, "inbox", None)
        if inbox is not None and not self.demo:            # lanes on a seat about to run out write their notes first (prelimit.py)
            def ask_save(seat, x, text):
                msg_id = messaging.send(x["socket"], text, inbox.address, cfg.get("message_from_name") or "Claude Office")
                inbox.record_out(msg_id, x["socket"], seat["id"], x["id"], text)
            for sid, window, names in self.prelimit.run(seats_out, cfg, now, ask_save):
                label = next((s.get("label") or s["id"] for s in seats_out if s["id"] == sid), sid)
                self.emit("checkpoint", f"Asked {', '.join(names[:3])}{' and more' if len(names) > 3 else ''} on {label} to write "
                          f"{'its' if len(names) == 1 else 'their'} notes before its {window} runs out", sid)
            for seat, name, k in self.health_asked.auto(seats_out, lane_list, cfg, now, self._ask_restart):
                self.emit("checkpoint", f"Asked {name} on {seat.get('label') or seat['id']} to save its notes and start fresh "
                          f"(its context was {k}k tokens)", seat["id"])
        self._mark("lanes")
        evaluation = divider.evaluate(seats_out, div, limited_until=limits, now=now)
        if evaluation["pick"] and not getattr(self, "_pick_was", None) and any(l.get("status") == "waiting" for l in lane_list if isinstance(l, dict)):
            lanes.wake_waiting()                           # a seat can take a lane again: waiting lanes go now, not in 30 min
        self._pick_was = evaluation["pick"]
        programmes = {}
        for s in seats_out:
            for x in s["sessions"]:
                p = x.get("programme")
                if not p or not x.get("live", True):
                    continue
                g = programmes.setdefault(p["key"], {"name": p["name"], "url": p.get("url"), "key": p["key"], "sessions": []})
                g["sessions"].append({"name": x["name"], "seat": s["id"], "state": x["state"],
                                      "report_status": x.get("report_status")})
        snap = {
            "now": now,
            "office": {"started_at": self.started_at, "version": "3.197.0", "name": cfg.get("office_name"), "ceo": cfg.get("ceo"), "config_error": cfg.get("config_error"),
                       "default_workdir": cfg.get("default_workdir"),
                       "lane_defaults": {k: cfg["lane_defaults"].get(k) for k in ("model", "permission_mode")},
                       "lane_policy": lanes.policy(cfg),
                       "ai": {"enabled": brain.settings(cfg)["enabled"], "transcripts": brain.settings(cfg)["allow_transcripts"]}},
            "seats": seats_out,
            "units": self._units,
            "lanes": lane_list,
            "programmes": list(programmes.values()),
            "divider": div,
            "next_pick": {"seat": evaluation["pick"], "why": evaluation["why"], "ranking": evaluation["ranking"]},
            "suggested_weights": divider.suggest(seats_out, div),
        }
        self._ci_lamps(seats_out, now)
        snap["office"]["faults"] = self.faults.view()                  # office problems still open (faults.py)
        snap["office"]["risk_mute"] = mute = risk.mute_list(cfg)        # the risky-action watch (risk.py)
        for s in seats_out:
            for x in s.get("sessions", []):
                for r in x.get("risks") or []:
                    if self.risk_seen.first(r["id"]) and r.get("ts") and now - r["ts"] < risk.RECENT_S and r["rule"] not in mute:
                        self.risk_seen.keep(r["id"], {"ts": r["ts"], "rule": r["rule"], "text": r["text"], "seat": s["id"], "session": x["id"],
                                                      "name": x.get("name") or "A session", "helper": r.get("helper", False)})
                        self.emit("risk", f"{x.get('name') or 'A session'} on {s['label']}: {risk.RULES[r['rule']]}: {r['text']}", s["id"], "bad")
        snap["risks"] = self.risk_seen.within(now)        # Needs you keeps them after their session has gone
        self.risk_seen.save()
        self._mark("risks")
        for s in seats_out:                                # what each session and lane has cost so far (the ledger)
            for x in s.get("sessions", []):
                x["spent"] = self.tokens.spent([x["id"]]) if s.get("kind") == "claude" else None
        for l in lane_list:
            sids = [r.get("session_id") for r in l.get("runs") or [] if r.get("session_id")]
            l["trust"] = next((v for v in (self.trust.get(x) for x in reversed(sids)) if v), None) if l.get("report_status") else None
            l["spent"] = self.tokens.spent(sids) if sids else None
            l["shipped"] = self.tokens.shipped_for(sids) if sids else None
        hs = lanehealth.settings(cfg)                          # the context meter's amber and red, in thousands (lane health)
        snap["office"]["context_k"] = [hs["amber_k"], hs["red_k"]]
        snap["office"]["shipped_today"] = (self.tokens.shipped_on(time.strftime("%Y-%m-%d", time.localtime(now)), {s["id"] for s in seats_out},
                                                                  next((s["id"] for s in seats_out if s.get("kind") == "codex"), None))
                                           if self.tokens.scanned_at else None)
        last =self.tokens.last_call() if self.tokens.scanned_at else None    # not before the first read of the transcripts
        for s in seats_out:                                # plan use that nothing on this machine made
            if s.get("kind") == "claude" and last is not None:
                s["ghost"] = ghost_use(self.history.data.get(s["id"]) or [], last.get(s["id"]),
                                       any(x.get("state") in ("working", "waiting") for x in s["sessions"] if x.get("live", True)), now)
                if s["ghost"] and now - self._ghost_said.get(s["id"], 0) > 3600:
                    self._ghost_said[s["id"]] = now
                    self.emit("ghost", f"{s['label']}'s 5-hour use rose {s['ghost']['rise']:.0f}% in {s['ghost']['minutes']} min with nothing running on this machine", s["id"], "warn")
        self._mark("costs")
        mine = self.prs.mine_view() if self.prs.available else None     # your review queue (prs.fetch_mine)
        if mine:
            self._gh_repos(now)
            for p in mine["review"]:
                p["workdir"] = getattr(self, "_gh_local", {}).get(p["repo"])   # a local clone to review it in, when known
        snap["mine"] = mine
        self.utilities.tick(seats_out, now)
        snap["host"] = self.utilities.view()
        snap["asks"] = self.asks.view(30)
        snap["contradicted"] = [dict(v, session=k) for k, v in self.trust.recent(now - 12 * 3600) if v.get("level") == "contradicted"]
        for p in self.promises.evaluate(lane_list, now):     # the CEO's promises, kept or broken by their lanes' reports
            if p["status"] == "kept":
                early = p.get("early_s") or 0
                self.emit("promise", f"Promise kept: '{p['title']}' is done{', ' + promises.early_words(early) if early >= 60 else ''}", p.get("seat"), "good")
            else:
                self.emit("promise", f"Promise broken: '{p['title']}' {p.get('why') or 'was not done in time'}", p.get("seat"), "bad")
        snap["api_weather"] = self.tokens.weather(now)          # the API's errors in the last half hour (tokens.api_kind)
        snap["promises"] = self.promises.view(now)
        snap["announcements"] = self.announcements.active(now)
        snap["budgets"] = getattr(self, "budgets_now", [])
        snap["promise_due"] = self.promises.attention(now)
        stuck_now = {x["id"] for s in seats_out for x in s.get("sessions", []) if rescue.needs_rescue(x)}
        self.nudged = {k: v for k, v in self.nudged.items() if k in stuck_now and now - v < 6 * 3600}   # a new stuck spell starts at a nudge again
        snap["nudged"] = dict(self.nudged)
        snap["attention"] = self._attention(snap)
        for c in collisions(snap):                           # said once an hour per working tree and set of sessions
            k = c["root"] + "|" + ",".join(sorted(w["id"] for w in c["who"]))
            if now - self._collide_said.get(k, 0) > 3600:
                self._collide_said[k] = now
                self.emit("collision", f"{' and '.join(w['name'] for w in c['who'][:3])} are both editing {os.path.basename(c['root'])}"
                          + (", the same file" if c["same_file"] else ""), c["who"][0]["seat"], "bad" if c["same_file"] else "warn")
        quiet = self.quiet.get()                          # snoozed items wait; do not disturb is on every screen
        snap["snoozed"] = sum(1 for a in snap["attention"] if quiet["snoozed"].get(a["key"], 0) > now)
        snap["ceo"] = self.presence.get()                  # at the computer or away (presence.py)
        snap["capacity"] = forecast.capacity(snap["seats"], now, float((snap.get("divider") or {}).get("weekly_guard") or 95))   # the next 7 days
        merged_prs = [(p["number"], _iso_ts(p.get("merged")), repo) for repo, d in list(self.prs.data.items()) for p in (d.get("prs") or [])
                      if p.get("state") == "merged" and p.get("number")]
        for r in self.reminders.check(snap, now, list(self.events)[-80:], merged_prs):   # notes to yourself whose moment came
            self.emit("reminder", ("Late: " if r["late"] else "") + r["text"], r.get("seat"), "warn")
        snap["reminders"] = self.reminders.view()
        snap["attention"] = [a for a in snap["attention"] if quiet["snoozed"].get(a["key"], 0) <= now]
        snap["office"]["dnd_until"] = quiet["dnd_until"] if quiet["dnd_until"] > now else None
        self._mark("attention")
        snap["totals"] = self._totals(snap)
        for seat_id, kind, text in self.career.observe(snap):
            self.emit(kind, text, seat_id, "good")
        for s in snap["seats"]:
            s["career"] = self.career.view(s["id"])
            s["career"]["bond"] = self.career.closest(s["id"])     # the teammate it is closest to (career.Career._bonds)
        snap["achievements"] = CATALOGUE
        if self._prev:
            self._diff(self._prev, snap)
        self._prev = snap
        self._mark("career")
        self._reported.update(x["id"] for s in snap["seats"] for x in s["sessions"] if x.get("report_status"))
        with self._lock:
            snap["events"] = list(self.events)[-60:]
            snap = self.publish(snap)
        self.samples.record(snap)
        if snap["now"] - self._ledger_at >= 300:      # keep today's line in the day ledger fresh, browser open or not
            self._ledger_at = snap["now"]
            try:
                self.samples.stats(snap, None, list(self.events))
                self.faults.ok("The day ledger")
            except Exception as e:                    # the ledger is a nicety; never let it stop the office
                self.faults.fault("The day ledger", e)
        return snap

    @staticmethod
    def _seat_status(s: dict, sc: dict, live: list[dict]) -> str:
        h = (s.get("health") or {}).get("state")
        if h == "login":
            return "offline"
        u = s.get("usage") or {}
        if any((u.get(k) or {}).get("pct", 0) >= 100 for k in ("five_hour", "weekly")) or \
                (s.get("resting_until") or 0) > time.time() or any(x["state"] == "limited" for x in live):
            return "limited"
        if not sc.get("enabled", True):
            return "benched"
        if any(x["state"] in ("working", "waiting") for x in live):
            return "working"
        return "idle"

    @staticmethod
    def _attention(snap: dict) -> list[dict]:
        items = []
        labels = {s["id"]: s["label"] for s in snap.get("seats", [])}
        for b in snap.get("budgets") or []:               # a budget nearly or wholly spent (budgets.py)
            if b.get("state") in ("warn", "over"):
                items.append({"level": "bad" if b["state"] == "over" else "warn", "budget": b["id"],
                              "text": f"Budget: {b['label']} is at {b['pct']:.0f}%" + (" (over)" if b["state"] == "over" else "")})
        for a in snap.get("asks") or []:                 # an agent's question waits for the CEO
            if a.get("status") == "open":
                who = a.get("name") or a.get("where") or "An agent"
                items.append({"level": "warn", "seat": a.get("seat"), "ask": a["id"],
                              "text": f"{who}{' on ' + labels[a['seat']] if a.get('seat') in labels else ''} asks: {a['text'][:140]}"})
        bakes: dict = {}                                     # bake-offs with both contenders finished and no verdict yet
        for l in snap.get("lanes") or []:
            if (l.get("bakeoff") or {}).get("id"):
                bakes.setdefault(l["bakeoff"]["id"], []).append(l)
        done = {"done", "blocked", "failed", "stopped", "finished"}
        for bid, pair in bakes.items():
            if len(pair) == 2 and all(l.get("status") in done for l in pair) and not any(l["bakeoff"].get("winner") for l in pair) \
                    and any(l.get("status") in ("done", "blocked", "finished") for l in pair):   # one that never started is nothing to judge
                items.append({"level": "warn", "bakeoff": bid, "text": f"Bake-off '{pair[0]['title'][:-4]}' is ready to judge: "
                              + ", ".join(f"{l['bakeoff']['side']} {l['status']}" for l in sorted(pair, key=lambda l: l["bakeoff"]["side"]))})
        mute = set((snap.get("office") or {}).get("risk_mute") or ())
        live_ids = {x.get("id") for s in snap.get("seats", []) for x in s.get("sessions", []) if x.get("live", True)}
        for v in snap.get("contradicted") or []:             # said it was done, but its last test run failed (trust.py)
            items.append({"level": "warn", "seat": v.get("seat"), "session": v["session"] if v["session"] in live_ids else None,
                          "lane": None if v["session"] in live_ids else v.get("lane"), "trust": v["session"],
                          "text": f"{v.get('name') or 'A session'}{' on ' + labels[v['seat']] if v.get('seat') in labels else ''} says it is done, but {v['why']}"})
        items += snap.get("promise_due") or []               # a promise due soon on work still out (promises.py)
        for c in collisions(snap):                           # two agents writing in the same working tree at once
            names = " and ".join(f"{x['name']} on {labels.get(x['seat'], x['seat'])}" for x in c["who"][:3])
            items.append({"level": "bad" if c["same_file"] else "warn", "seat": c["who"][0]["seat"], "session": c["who"][0]["id"],
                          "collision": c["root"], "text": f"{names} are both editing {os.path.basename(c['root'])}"
                                                           + (", the same file" if c["same_file"] else " right now")})
        by_sess: dict = {}                                   # risky actions of the last 12 hours, one item per session (risk.py)
        for r in snap.get("risks") or []:
            if r.get("rule") not in mute and snap["now"] - (r.get("ts") or 0) < risk.WINDOW_S:
                by_sess.setdefault(r.get("session"), []).append(r)
        for sid, rs in by_sess.items():
            r = rs[-1]
            items.append({"level": "bad", "seat": r.get("seat"), "session": sid if sid in live_ids else None, "risk": r["id"], "rule": r["rule"], "cmd": r["text"],
                          "text": f"{r.get('name') or 'A session'}{' on ' + labels[r['seat']] if r.get('seat') in labels else ''}: {risk.RULES[r['rule']]}"
                                  + (f" (and {len(rs) - 1} more)" if len(rs) > 1 else "")})
        reviewed = set()                                     # one review item per PR, however many desks share its branch
        for s in snap["seats"]:
            label = s["label"]
            if (s.get("health") or {}).get("state") == "login":
                items.append({"level": "bad", "seat": s["id"], "text": f"{label} is logged out: run /login on it"})
            else:                                     # a login that lapses soon: warn three days ahead, urgently at 12 h
                rexp = (s.get("health") or {}).get("refresh_expires_at")
                left = (rexp - snap["now"]) if rexp else None
                if left is not None and 0 < left < 3 * 86400:
                    h = round(left / 3600)
                    when = (f"{max(1, round(left / 60))} min" if left < 3600 else "1 hour" if h == 1 else f"{h} hours") \
                        if left < 2 * 86400 else f"{round(left / 86400)} days"
                    items.append({"level": "bad" if left < 12 * 3600 else "warn", "seat": s["id"],
                                  "text": f"{label}'s login lapses in {when}: run /login on it", "lapses_at": rexp})
            seen_prs = set()                                 # one item per failing PR, however many desks share its branch
            for x in s.get("sessions", []):
                lp = x.get("loop")
                if lp and lp["count"] >= 8 and x.get("live", True) and x.get("state") in ("working", "waiting"):
                    items.append({"level": "warn", "seat": s["id"], "session": x["id"], "loop": True, "talk": x.get("talk"), "lane_id": x.get("lane_id"),
                                  "nudged_at": (snap.get("nudged") or {}).get(x["id"]),
                                  "text": f"{x.get('name') or 'A session'} on {label} has made the same call {lp['count']} times in a row: {lp['text']}"})
                ci = x.get("ci")
                if ci and ci.get("threads") and x.get("live", True) and (ci.get("repo"), ci["number"]) not in reviewed:   # comments nobody resolved
                    reviewed.add((ci.get("repo"), ci["number"]))
                    n = ci.get("thread_count") or len(ci["threads"])
                    items.append({"level": "warn", "seat": s["id"], "session": x["id"], "review": True,
                                  "text": f"PR #{ci['number']} has {n} unresolved review comment{'' if n == 1 else 's'}: {x.get('name') or 'a session'} on {label}"})
                if ci and ci.get("checks") == "fail" and x.get("live", True) and (ci.get("repo"), ci["number"]) not in seen_prs:
                    seen_prs.add((ci.get("repo"), ci["number"]))
                    items.append({"level": "warn", "seat": s["id"], "ci": True, "session": x["id"],
                                  "text": f"PR #{ci['number']}'s checks failed: {x.get('name') or 'a session'} on {label}"})
            g = s.get("ghost")
            if g:
                items.append({"level": "warn", "seat": s["id"], "ghost": True,
                              "text": f"{label}'s 5-hour use rose {g['rise']:.0f}% in {g['minutes']} min with nothing running here: "
                                      "claude.ai, the desktop app or another computer is using this login"})
            u = s.get("usage") or {}
            for key, name in (("five_hour", "5-hour"), ("weekly", "weekly")):
                w = u.get(key) or {}
                if w.get("pct", 0) >= 90:
                    items.append({"level": "bad" if w["pct"] >= 100 else "warn", "seat": s["id"],
                                  "text": f"{label} {name} usage at {w['pct']:.0f}%", "resets_at": w.get("resets_at")})
            fc = (s.get("forecast") or {}).get("five_hour") or {}
            if fc.get("state") == "runs_out" and s["status"] not in ("limited", "offline", "benched") \
                    and fc["out_at"] - snap["now"] < 3600:
                left = max(0, round((fc["out_at"] - snap["now"]) / 60))
                items.append({"level": "warn", "seat": s["id"],
                              "text": f"{label} runs out of its 5-hour window in ~{left} min at this pace",
                              "resets_at": (u.get("five_hour") or {}).get("resets_at")})
            if s["status"] == "benched" and any(x["kind"] == "lane" for x in s["sessions"] if x.get("live", True)):
                items.append({"level": "warn", "seat": s["id"],
                              "text": f"{label} is benched but still runs {s['lanes']} lane(s)"})
            for x in s["sessions"]:
                if x["state"] == "stuck":
                    items.append({"level": "warn", "seat": s["id"], "session": x["id"], "stuck": True, "talk": x.get("talk"), "lane_id": x.get("lane_id"),
                                  "nudged_at": (snap.get("nudged") or {}).get(x["id"]),
                                  "text": f"{x['name']} on {label} quiet for {x['quiet_s'] // 60} min"})
                if x["state"] == "limited":
                    items.append({"level": "warn", "seat": s["id"], "session": x["id"], "limited": True, "kind": x.get("kind"),
                                  "text": f"{x['name']} on {label} is stopped by the usage limit"})
                rs = x.get("report_status") or ""
                if sessions.report_blocked(rs) and x.get("live", True):
                    items.append({"level": "warn", "seat": s["id"], "session": x["id"],
                                  "text": f"{x['name']} is blocked: {rs[:120]}"})
        cut = [l for l in snap["lanes"] if l.get("status") == "interrupted"]
        if cut:                                            # one item for all of them, with "Resume all"
            restart = any(l.get("reboot") for l in cut)
            at = time.strftime("%H:%M", time.localtime(min(l.get("interrupted_at") or snap["now"] for l in cut)))
            items.append({"level": "warn", "interrupted": [l["id"] for l in cut],
                          "text": (f"{len(cut)} office lanes were" if len(cut) > 1 else f"Office lane '{cut[0]['title']}' was")
                                  + f" cut off{' by a restart of the machine' if restart else ''} (noticed at {at})"})
        for l in snap["lanes"]:
            if l.get("status") in ("failed", "blocked"):
                items.append({"level": "bad" if l["status"] == "failed" else "warn", "lane": l["id"], "status": l["status"],
                              "text": f"Office lane '{l['title']}' {l['status']}"})
            if l.get("status") == "waiting":
                items.append({"level": "warn", "lane": l["id"], "status": "waiting",
                              "text": f"Office lane '{l['title']}' is waiting for a seat"})
        for u in snap["units"]:
            if u["active"] == "failed":
                items.append({"level": "bad", "unit": u["unit"], "text": f"Service {u['unit']} failed"})
        for a in items:                                    # a key that stays the same while the item does, to snooze it
            a["key"] = attention_key(a)
        return items

    @staticmethod
    def _totals(snap: dict) -> dict:
        live = [x for s in snap["seats"] for x in s["sessions"] if x.get("live", True)]
        claude = [s for s in snap["seats"] if s["kind"] == "claude"]

        def left(key):
            vals = [100 - ((s.get("usage") or {}).get(key) or {}).get("pct", 100) for s in claude
                    if (s.get("health") or {}).get("state") != "login" and s["divider"].get("enabled", True)]
            return round(sum(max(0, v) for v in vals) / 100, 2)

        return {
            "seats": len(snap["seats"]),
            "sessions": len(live),
            "working": sum(1 for x in live if x["state"] in ("working", "waiting")),
            "lanes": sum(1 for x in live if x["kind"] == "lane"),
            "tokens_1h": sum(s.get("tokens_1h") or 0 for s in snap["seats"]),
            "five_hour_left_seats": left("five_hour"),
            "weekly_left_seats": left("weekly"),
        }

    def run(self) -> None:
        threading.Thread(target=self.usage.run, args=(self.stop,), daemon=True, name="usage").start()
        threading.Thread(target=self._tokens_run, daemon=True, name="tokens").start()
        threading.Thread(target=self._credits_run, daemon=True, name="copilot-credits").start()
        threading.Thread(target=self.presence.run, args=(self.stop,), daemon=True, name="presence").start()
        while not self.stop.is_set():
            try:
                self.build()
                self.faults.ok("The refresh")
            except Exception as e:  # keep serving the last good picture
                self.faults.fault("The refresh", e)
            sdnotify.notify("WATCHDOG=1")                  # the loop is alive (a hung refresh stops this, and systemd restarts us)
            light = self._busy()
            if light != self.light:
                self.light = light
                sdnotify.notify("STATUS=" + ("Running light: refreshing every 12 s while the machine is busy" if light else "Refreshing every 4 s"))
            self.stop.wait(12 if self.light else 4)

    def _credits_run(self) -> None:
        """Copilot's plan, read every few minutes while the seat is here (the burn rate is made of these readings)."""
        while not self.stop.is_set():
            if self.copilot_meta:
                self.credits.tick()
            self.stop.wait(20)

    def _check_budgets(self, snap: dict) -> None:
        """The budgets against the ledger (budgets.py), once a ledger read; news once per budget, period and mark."""
        items = self.cfg.get("budgets") or []
        if not items:
            self.budgets_now = []
            return
        seats = {s["id"]: s for s in snap.get("seats", [])}
        codex = next((k for k, s in seats.items() if s.get("kind") == "codex"), None)
        names = {k: s.get("nickname") or s.get("label") or k for k, s in seats.items()}
        try:
            view = budgets.evaluate(items, self.tokens.per_day_seat(set(seats), codex), datetime.now().date(), names)
        except (ValueError, TypeError, KeyError):
            return
        told = getattr(self, "_budget_told", set())
        for b in view:
            for mark, level in ((budgets.OVER, "bad"), (budgets.WARN, "warn")):
                key = (b["id"], b["since"], mark)
                if b["pct"] >= mark and key not in told:
                    told.add(key)
                    used = f"${b['used']:,.0f} of ${b['limit']:,.0f}" if b["unit"] == "usd" else f"{b['used']:,} of {b['limit']:,} fresh tokens"
                    self.emit("budget", f"Budget: {b['label']} is at {b['pct']:.0f}% ({used})", None, level)
                    break
        self._budget_told, self.budgets_now = told, view

    def _tokens_run(self) -> None:
        """The token ledger: a first full read once the seats are known, then what was appended, every minute. PRs
        opened or merged since the last read become office news."""
        self.stop.wait(3)
        while not self.stop.is_set():
            snap = self.get() or {}
            live = {x["id"]: s["id"] for s in snap.get("seats", []) if s.get("kind") == "claude" for x in s.get("sessions", []) if x.get("id")}
            config.backup_state()                          # once a day: the state files, the last 7 days kept
            beacon = (self.cfg.get("beacon") or {}) if isinstance(self.cfg.get("beacon"), dict) else {}
            if beacon.get("path") and snap.get("seats"):    # the public view as a file, for other programs (public.py)
                try:
                    from . import public as public_mod
                    public_mod.write_beacon(snap, str(beacon["path"]))
                    self.faults.ok("The beacon file")
                except (OSError, ValueError, TypeError) as e:
                    self.faults.fault("The beacon file", e)
            if time.time() - getattr(self, "_auto_cp", 0) > 3600 and snap.get("seats"):   # the hourly checkpoint, for after a restart
                try:
                    if checkpoint.write_latest(snap, self.cfg):
                        self._auto_cp = time.time()
                except OSError:
                    pass
            try:                                           # lanes hired for later: start the ones that are due
                cur = self.get() or {}
                for l in lanes.start_scheduled(cur.get("seats", []), can_hire=bool((cur.get("next_pick") or {}).get("seat"))):
                    self.emit("lane", f"{'Backlog' if (l.get('schedule') or {}).get('backlog') else 'Scheduled'} lane '{l['title']}' is starting", None, "good")
                self.faults.ok("Starting scheduled lanes")
            except Exception as e:
                self.faults.fault("Starting scheduled lanes", e)
            try:
                self.tokens.scan(live)
                self._check_budgets(snap)
                seats = {s["id"]: s for s in snap.get("seats", [])}
                labels = {k: s.get("label", k) for k, s in seats.items()}
                commits: dict = {}
                for e in self.tokens.take_events():
                    rec = self.tokens.data["sessions"].get(e["session"]) or {}
                    codex = next((k for k, s in seats.items() if s.get("kind") == "codex"), None)
                    seat = codex if rec.get("s") == "@codex" else rec.get("s") if rec.get("s") in seats else None
                    if seat:                                     # shipped work is XP (career.py)
                        for sid, kind, text in self.career.credit_shipped(seat, labels[seat], e.get("v") or []):
                            self.emit(kind, text, sid, "good")
                    if e["kind"] in ("pr_merged", "pr_opened"):
                        what = f"PR #{e['pr']}" if e.get("pr") else "a PR"
                        self.emit("shipped", f"{rec.get('p') or 'A session'}: {what} {'merged' if e['kind'] == 'pr_merged' else 'opened'}", seat, "good")
                    elif e["kind"] == "commit":                  # commits come often: one line per seat and project a read
                        key = (seat, rec.get("p") or "A session")
                        commits[key] = commits.get(key, 0) + (e.get("v") or [0])[0]
                for (seat, proj), n in commits.items():
                    self.emit("commit", f"{proj}: {n} commit{'' if n == 1 else 's'}", seat, "good")
                for sid, kind, text in self.career.shipped_totals(self.tokens.shipped_by_seat(set(seats), next((k for k, s in seats.items() if s.get("kind") == "codex"), None)), labels):
                    self.emit(kind, text, sid, "good")
                self.faults.ok("The token ledger")
            except Exception as e:                    # the ledger is a nicety; never let it stop the office
                self.faults.fault("The token ledger", e)
            self.stop.wait(60)

    def _gh_repos(self, now: float) -> dict:
        """Repository folder name -> owner/name on GitHub, for the repositories the office knows (a minute's cache)."""
        if now - self._gh_map[0] > 60:
            roots = self.loose.known(self.cfg.get("repos") or [])
            pairs = [(r, g) for r in roots if (g := prs.github_repo(r))]
            self._gh_map = (now, {r.name: g for r, g in pairs})
            self._gh_local = {g: str(r) for r, g in pairs}       # owner/name -> a local clone
        return self._gh_map[1]

    def _ci_lamps(self, seats_out: list, now: float) -> None:
        """Each session on a branch with an open PR gets its checks (the desk's CI lamp); fetched every few minutes."""
        gh = self._gh_repos(now)
        if not gh or not self.prs.available:
            return
        self.prs.view(list(self.loose.known(self.cfg.get("repos") or [])))      # refreshes in the background when stale
        open_prs = self.prs.by_branch()
        asked = set()                                     # the PRs whose review comments are read this tick (at most 10)
        for s in seats_out:
            for x in s.get("sessions", []):
                g = x.get("git") or {}
                p = open_prs.get((gh.get(g.get("repo")), g.get("branch"))) if g.get("branch") else None
                if p:
                    key = (gh.get(g.get("repo")), p["number"])
                    if x.get("live", True) and (key in asked or len(asked) < 10):
                        asked.add(key)
                    threads = self.prs.reviews_for(*key) if key in asked else []   # unresolved review comments
                    x["ci"] = {"checks": p["checks"], "number": p["number"], "url": p["url"], "state": p["state"], "review": p["review"],
                               "title": p.get("title"), "branch": p.get("branch"), "repo": key[0],
                               "threads": threads[:6], "thread_count": len(threads)}

    def _report_news(self, sid: str, x: dict, v: dict | None, s: dict, now: float) -> None:
        """A report's news, with its claim against its own last test run (trust.py) kept for the lane's page."""
        lvl = "warn" if sessions.report_blocked(x["report_status"]) else "good"
        if v:
            self.trust.put(sid, dict(v, at=now, name=x["name"], seat=s["id"], lane=x.get("lane_id")))
            if v["level"] == "contradicted":
                lvl = "warn"
        self.emit("report", f"{x['name']} filed its report: {x['report_status']}"
                  + (f" ({trust.WORDS[v['level']]}: {v['why']})" if v else ""), s["id"], lvl)

    def cabinet_view(self, q: str = "", seat: str | None = None, offset: int = 0) -> dict:
        """The filing cabinet: past sessions matching q, most recent first (cabinet.py)."""
        building = self.cabinet.refresh(self.tokens._projects_dirs())
        with self.tokens.lock:
            sessions = dict((self.tokens._serve or self.tokens.data)["sessions"])
        return dict(self.cabinet.search(sessions, (self.get() or {}).get("seats", []), q, seat, 50, offset), building=building)

    def prs_view(self) -> dict:
        """The PR shelf: every repository's recent PRs, with the session working on each branch."""
        snap = self.get() or {}
        v = self.prs.view(list(self.loose.known(self.cfg.get("repos") or [])))
        gh = {g: name for name, g in self._gh_repos(time.time()).items()}
        on = {}
        for s in snap.get("seats", []):
            for x in s.get("sessions", []):
                g = x.get("git") or {}
                if g.get("branch") and x.get("live", True):
                    on[(g.get("repo"), g["branch"])] = {"seat": s["id"], "session": x["id"], "name": x.get("name")}
        for r in v["repos"]:
            for p in r["prs"]:
                p["at_desk"] = on.get((gh.get(r["repo"]), p.get("branch")))
        return v

    def loose_view(self, force: bool = False) -> dict:
        """Loose ends in the repositories the office's sessions and lanes use (loose.py)."""
        snap = self.get() or {}
        cwds = [x.get("cwd") for s in snap.get("seats", []) for x in s.get("sessions", [])]
        lane_dirs = [l.get("workdir") for l in lanes.list_lanes()]
        if not getattr(self, "_loose_boot", False):        # once a start: where every project's sessions have been
            self._loose_boot = True
            cwds += list(self.tokens.project_cwds())
        self.loose.note(cwds + lane_dirs + list(self.tokens.cwds))
        live = {x.get("cwd") for s in snap.get("seats", []) for x in s.get("sessions", []) if x.get("live", True) and x.get("cwd")}
        return self.loose.view(self.loose.known(self.cfg.get("repos") or []), live, force)

    # -- lane health (health.py) --------------------------------------------------------------------------------------
    def _health_ledger(self, days: int, live: set) -> tuple[dict, dict]:
        """A copy of the ledger's sessions with spend or tokens in the last `days` days (or live), taken under its lock
        so a scan can go on while the view is built; and each session's transcript folder (cached a minute)."""
        keep = set(lanehealth.days_back(days))
        out = {}
        with self.tokens.lock:
            src = self.tokens._serve or self.tokens.data
            for sid, r in src["sessions"].items():
                if sid in live or any(d in keep for d in (r.get("d") or {})):
                    out[sid] = {k: (dict(v) if isinstance(v, dict) else v) for k, v in r.items() if k in ("$", "d", "g", "x", "p", "s", "f", "c")}
            files = list(src.get("files") or {}) if time.time() - self._health_folders[0] > 60 else None
        if files is not None:
            self._health_folders = (time.time(), lanehealth.session_folders(files))
        return {"sessions": out}, self._health_folders[1]

    def health_view(self, rng: str = "2") -> dict:
        snap = self.get() or {}
        live = {x["id"] for s in snap.get("seats", []) for x in s.get("sessions", []) if x.get("id") and x.get("live", True)}
        ledger, folders = self._health_ledger(lanehealth.RANGES[rng], live)
        out = lanehealth.view(snap, ledger, folders, self.health_helpers, self.cfg, rng)
        for r in out["sessions"]:
            r["asked_at"] = self.health_asked.asked(r["id"])
        out["scanning"] = not self.tokens.scanned_at
        return out

    def workstreams_view(self, days: int = 7) -> dict:
        snap = self.get() or {}
        ledger, _ = self._health_ledger(max(days, 14), set())
        out = lanehealth.workstreams(ledger, days, lane_list=snap.get("lanes", []))
        out["scanning"] = not self.tokens.scanned_at
        return out

    def _ask_restart(self, seat: dict, x: dict, lane: dict | None) -> int:
        """Ask one session to write its STATE and end its turn; an office lane then starts again fresh (lanes.py).
        Returns its context in thousands of tokens."""
        from . import messaging
        inbox = getattr(self, "inbox", None)
        if inbox is None or not messaging.valid_target(x.get("socket")):
            raise ValueError("That session cannot take messages right now")
        ctx = (x.get("context") or {}).get("now")
        if lane:
            lanes.request_restart(lane["id"], ctx)
        try:
            msg_id = messaging.send(x["socket"], lanehealth.text_for(ctx), inbox.address, self.cfg.get("message_from_name") or "Claude Office")
        except Exception:
            if lane:                                       # not delivered: no restart waits for a run that was never asked
                with contextlib.suppress(OSError):
                    (lanes.lane_dir(lane["id"]) / "RESTART").unlink()
            raise
        inbox.record_out(msg_id, x["socket"], seat["id"], x["id"], lanehealth.text_for(ctx))
        return round((ctx or 0) / 1000)

    def health_restart(self, seat_id: str, sid: str) -> dict:
        """The CEO's "Save and restart" on one session."""
        if self.demo:
            raise ValueError("The demo office leaves its sessions as they are")
        snap = self.get() or {}
        seat = next((s for s in snap.get("seats", []) if s["id"] == seat_id), None)
        x = next((y for y in (seat or {}).get("sessions", []) if y.get("id") == sid and y.get("live", True)), None)
        if not seat or not x:
            raise ValueError("That session is not running")
        if x.get("talk") not in ("direct", "review"):
            raise ValueError("That session cannot take messages right now")
        lane = next((l for l in snap.get("lanes", []) if l.get("pid") and l.get("pid") == x.get("pid")), None) \
            if x.get("talk") == "direct" else None
        k = self._ask_restart(seat, x, lane)
        self.health_asked.note(sid, time.time())
        self.emit("checkpoint", f"CEO asked {x.get('name') or 'a session'} on {seat.get('label') or seat_id} to save its notes"
                  f"{' and start fresh' if lane else ''} (its context was {k}k tokens)", seat_id)
        return {"ok": True, "delivery": x["talk"], "restart": bool(lane), "context_k": k}

    def tokens_view(self, rng: str = "all", seat: str | None = None, all_sessions: bool = False) -> dict:
        snap = self.get() or {}
        return self.tokens.view(snap.get("seats", []), rng=rng, seat=seat, all_sessions=all_sessions)

    def shipped_list(self, day: str) -> dict:
        """A day's shipped items (tokens.shipped_list): commits with their subjects, PRs opened and merged."""
        seats = (self.get() or {}).get("seats", [])
        items = self.tokens.shipped_list(day, {s["id"] for s in seats}, next((s["id"] for s in seats if s.get("kind") == "codex"), None)) \
            if self.tokens.scanned_at else None
        return {"day": day, "items": items, "scanning": not self.tokens.scanned_at}

    def standup(self) -> dict:
        """This morning's standup (standup.py): yesterday from the news and the ledger, today and blockers from now."""
        snap, now = self.get() or {}, time.time()
        day = standup.yesterday_of(now)
        seats = snap.get("seats", [])
        shipped = self.tokens.shipped_on(day, {s["id"] for s in seats}, next((s["id"] for s in seats if s.get("kind") == "codex"), None)) \
            if self.tokens.scanned_at else None
        return standup.build(snap, standup.events_between(self._events_path, *standup.day_bounds(day)), shipped, now)

    def tokens_project(self, name: str, days: int = 30) -> dict:
        """One project's drill-down (TokenLedger.view_project), with the office lanes whose sessions worked on it."""
        snap = self.get() or {}
        out = self.tokens.view_project(name, snap.get("seats", []), days=days)
        sids = {r["session"] for r in out["sessions"]} | {sid for sid, r in ((self.tokens._serve or self.tokens.data)["sessions"]).items() if r.get("p") == name}
        out["lanes"] = [{"id": l["id"], "title": l.get("title"), "status": l.get("status"), "spent": l.get("spent")}
                        for l in snap.get("lanes", []) if any(r.get("session_id") in sids for r in l.get("runs") or [])]
        for r in out["sessions"]:
            r.pop("session", None)                       # the page gets the short id only
        return out

    def get(self) -> dict:
        with self._lock:
            return self.snapshot

    def find_session(self, seat_id: str, session_id: str) -> dict | None:
        for s in self.get().get("seats", []):
            if s["id"] == seat_id:
                for x in s["sessions"]:
                    if x["id"] == session_id:
                        return x
        return None
