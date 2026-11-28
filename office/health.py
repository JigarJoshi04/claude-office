"""Lane health: which sessions are worth what they cost.

Every step a session takes re-reads its whole context from the cache, so a step at 200k tokens costs about twice one
at 100k. For each session this shows the context of its last response and its trend, its helpers (subagents: how many,
on which models, their share of its tokens), and its list price set against the work it shipped (commits, pull
requests, lane reports). Sessions group into workstreams by ordered glob rules on their project folder's name, kept
only in the personal ``~/.config/claude-office/workstreams.json`` (the repo ships an empty example).

"Save and restart" asks a session past the context threshold to write its STATE file and end its turn; an office lane
then starts again fresh from STATE (lanes.take_restart). No process is ever killed. The automatic policy is off until
turned on in Settings and asks each session once.

Everything here reads what the ledger (tokens.py) and the live tracker (sessions.py) already keep, plus each session's
small helper descriptions (``<session>/subagents/*.meta.json``): nothing re-reads whole transcripts.
"""
from __future__ import annotations

import fnmatch
import json
import mmap
import os
import re
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path

from . import config

DEFAULTS = {"amber_k": 120, "red_k": 160, "auto_restart": False, "max_helpers": 10, "burn_usd": 50}
RANGES = {"today": 1, "2": 2, "7": 7}                 # the view's: today, since yesterday, a week
WS_RANGES = (7, 30)
TEXT = ("A note from Claude Office: your context is at {k}k tokens, and every step re-reads all of it. "
        "Write your STATE file now with what is done and what is next, then end your turn.")
READ_TYPES = {"Explore", "Plan", "web-fetch", "claude-code-guide"}        # helper kinds that only read
_EDIT = re.compile(rb'"type":"tool_use","id":"[^"]{1,100}","name":"(?:Edit|Write|MultiEdit|NotebookEdit)"')
_MODEL = re.compile(rb'"model":\s*"(claude-[\w.\-]{1,60})"')
TAIL = 256 * 1024
TOP = 60                                               # sessions listed (all of them count in the totals)
OTHER = "Other"


# -- settings -------------------------------------------------------------------------------------------------------
def settings(cfg: dict) -> dict:
    h = cfg.get("health") if isinstance(cfg.get("health"), dict) else {}
    out = dict(DEFAULTS)
    try:
        out.update(validate({k: v for k, v in h.items() if k in DEFAULTS}))
    except ValueError:                                 # a hand-edited value out of range: the defaults stand
        pass
    if out["red_k"] <= out["amber_k"]:
        out["red_k"] = out["amber_k"] + 10
    return out


def validate(v) -> dict:
    """The `health` block from the Settings page, checked."""
    if not isinstance(v, dict) or set(v) - set(DEFAULTS):
        raise ValueError("health must be an object with amber_k, red_k, auto_restart, max_helpers and burn_usd")
    out = {}
    for key, lo, hi in (("amber_k", 20, 1000), ("red_k", 30, 1000), ("max_helpers", 1, 500)):
        if key in v:
            x = v[key]
            if type(x) is not int or not lo <= x <= hi:
                raise ValueError(f"{key} must be a whole number from {lo} to {hi}")
            out[key] = x
    if "burn_usd" in v:
        x = v["burn_usd"]
        if isinstance(x, bool) or not isinstance(x, (int, float)) or not 1 <= x <= 100000:
            raise ValueError("burn_usd must be a number from 1 to 100000")
        out["burn_usd"] = x
    if "auto_restart" in v:
        if type(v["auto_restart"]) is not bool:
            raise ValueError("auto_restart must be true or false")
        out["auto_restart"] = v["auto_restart"]
    if "amber_k" in out and "red_k" in out and out["red_k"] <= out["amber_k"]:
        raise ValueError("red must be above amber")
    return out


def level(context: int | None, s: dict) -> str | None:
    if not context:
        return None
    return "red" if context >= s["red_k"] * 1000 else "amber" if context >= s["amber_k"] * 1000 else "ok"


# -- workstreams ----------------------------------------------------------------------------------------------------
def load_rules(path: Path | None = None) -> list[dict]:
    """[{"name", "match": [globs], "weekly_usd"}], in order: the first rule whose glob matches a session's project
    folder name wins. A missing or damaged file is no rules (every session is "Other")."""
    path = path or config.CONFIG_DIR / "workstreams.json"
    try:
        d = json.loads(path.read_text())
    except (OSError, ValueError):
        return []
    rows = d.get("workstreams") if isinstance(d, dict) else None
    out = []
    for r in rows if isinstance(rows, list) else []:
        if not isinstance(r, dict) or not isinstance(r.get("name"), str) or not r["name"].strip():
            continue
        m = r.get("match")
        globs = [m] if isinstance(m, str) else [g for g in m if isinstance(g, str) and g] if isinstance(m, list) else []
        target = r.get("weekly_usd")
        ok = isinstance(target, (int, float)) and not isinstance(target, bool) and target > 0
        out.append({"name": r["name"].strip()[:60], "match": globs[:40], "weekly_usd": target if ok else None})
    return out[:50]


def workstream_of(project: str | None, rules: list[dict]) -> str:
    name = (project or "").lower()
    for r in rules:
        if any(fnmatch.fnmatchcase(name, g.lower()) for g in r["match"]):
            return r["name"]
    return OTHER


# -- money and shipped work -----------------------------------------------------------------------------------------
def days_back(n: int, today: date | None = None) -> list[str]:
    today = today or date.today()
    return [(today - timedelta(days=i)).isoformat() for i in range(n)]


def usd(r: dict, keep) -> float:
    c = r.get("$") or {}
    return sum(c.get(d, 0) for d in keep) / 1e6


def tokens(r: dict, keep) -> int:
    d = r.get("d") or {}
    return sum(d[k][0] + d[k][1] for k in keep if isinstance(d.get(k), list) and len(d[k]) >= 2)


def shipped(r: dict, keep, reports: int = 0) -> dict:
    """A shipped item is a commit, a merged pull request or a report marked done (as the Tokens view's "gets the most
    done" counts: a pull request opened is its commits again, so it is shown but not counted)."""
    g = r.get("g") or {}
    commits = opened = merged = 0
    for k in keep:
        v = g.get(k)
        if isinstance(v, list) and len(v) >= 4:
            commits += v[0]; opened += v[2]; merged += v[3]
    return {"commits": commits, "prs_opened": opened, "prs_merged": merged, "reports": reports, "items": commits + merged + reports}


def per_item(cost: float, items: int) -> float | None:
    return round(cost / items, 2) if items else None


def lane_reports(lane_list: list, keep, seats: list | None = None) -> dict:
    """session id -> reports marked done in these days: an office lane's (credited to its last session), or the
    REPORT file a session the office sees was told to write (its prompt names one; sessions.py reads its first line)."""
    out: dict = {}
    credited = set()
    for l in lane_list or []:
        if not isinstance(l, dict) or l.get("status") != "done" or not l.get("finished_at"):
            continue
        day = datetime.fromtimestamp(l["finished_at"]).date().isoformat()
        sid = next((r.get("session_id") for r in reversed(l.get("runs") or []) if r.get("session_id")), None)
        credited.update(r.get("session_id") for r in l.get("runs") or [])
        if sid and day in keep:
            out[sid] = out.get(sid, 0) + 1
    for seat in seats or []:
        for x in seat.get("sessions") or []:
            sid, rs = x.get("id"), str(x.get("report_status") or "")
            at = x.get("updated_at")
            if sid and sid not in credited and rs.upper().startswith("STATUS: DONE") and at \
                    and datetime.fromtimestamp(at).date().isoformat() in keep:
                out[sid] = out.get(sid, 0) + 1
                credited.add(sid)
    return out


# -- helpers (subagents) --------------------------------------------------------------------------------------------
def family(model: str | None) -> str:
    m = (model or "").lower()
    for f in ("fable", "opus", "sonnet", "haiku"):
        if f in m:
            return f.capitalize()
    return "Other" if m else "?"


class Helpers:
    """What a session's helpers were: count, models and kinds from their small .meta.json files, and for each helper
    on Opus or Fable whether it ever edited (a byte search of its own transcript, cached by size)."""

    def __init__(self):
        self._dirs: dict = {}                          # folder -> (mtime_ns, result)
        self._edits: dict = {}                         # helper transcript -> (size, edited)
        self.lock = threading.Lock()

    def _edited(self, path: Path) -> bool:
        try:
            size = path.stat().st_size
        except OSError:
            return False
        hit = self._edits.get(str(path))
        if hit and hit[0] == size:
            return hit[1]
        found = False
        try:
            with open(path, "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as mm:
                found = _EDIT.search(mm) is not None
        except (OSError, ValueError):
            pass
        if len(self._edits) > 4000:
            self._edits.clear()
        self._edits[str(path)] = (size, found)
        return found

    @staticmethod
    def _ran_on(path: Path) -> str | None:
        """The model of the helper's own last response, from the end of its transcript."""
        try:
            with open(path, "rb") as f:
                f.seek(max(0, os.path.getsize(path) - TAIL))
                found = _MODEL.findall(f.read())
            return found[-1].decode() if found else None
        except OSError:
            return None

    def of(self, folder: Path | None) -> dict:
        empty = {"count": 0, "models": {}, "kinds": {}, "big_reads": 0}
        if not folder:
            return empty
        try:
            st = os.stat(folder)
        except OSError:
            return empty
        with self.lock:
            hit = self._dirs.get(str(folder))
            if hit and hit[0] == st.st_mtime_ns:
                return hit[1]
            models: dict = {}
            kinds: dict = {}
            count = big_reads = 0
            try:
                names = os.listdir(folder)
            except OSError:
                names = []
            for name in names:
                if not (name.startswith("agent-") and name.endswith(".jsonl")):
                    continue
                count += 1
                path = folder / name
                meta = {}
                try:
                    meta = json.loads((folder / (name[:-6] + ".meta.json")).read_text())
                except (OSError, ValueError):
                    pass
                model = meta.get("model") if isinstance(meta, dict) else None
                ran = self._ran_on(path)                   # what it ran on (a fork's file starts with its parent's lines)
                fam = family(ran or (model if isinstance(model, str) and model != "inherit" else None))
                models[fam] = models.get(fam, 0) + 1
                kind = meta.get("agentType") if isinstance(meta, dict) and isinstance(meta.get("agentType"), str) else "helper"
                kinds[kind[:40]] = kinds.get(kind[:40], 0) + 1
                if fam in ("Opus", "Fable") and (kind in READ_TYPES or not self._edited(path)):
                    big_reads += 1
            out = {"count": count, "models": models, "kinds": dict(sorted(kinds.items(), key=lambda kv: -kv[1])[:6]), "big_reads": big_reads}
            if len(self._dirs) > 2000:
                self._dirs.clear()
            self._dirs[str(folder)] = (st.st_mtime_ns, out)
            return out


def helper_share(r: dict) -> float | None:
    """The helpers' share of all the session's tokens (the ledger keeps their tokens per day)."""
    total = r.get("f", 0) + r.get("c", 0)
    if not total:
        return None
    mine = sum(v[0] for v in (r.get("x") or {}).values() if isinstance(v, list) and v)
    return round(min(1.0, mine / total), 3)


def session_folders(files: dict) -> dict:
    """session id -> its folder (where subagents/ lives), from the ledger's transcript paths."""
    out = {}
    for key in files:
        if key.endswith(".jsonl") and "/subagents/" not in key:
            p = Path(key)
            out[p.stem] = p.with_suffix("")
    return out


# -- the view -------------------------------------------------------------------------------------------------------
def view(snap: dict, ledger: dict, folders: dict, helpers: Helpers, cfg: dict, rng: str = "2",
         rules: list | None = None, now: float | None = None, today: date | None = None) -> dict:
    """/api/health: the live sessions and the sessions with spend in the range, most expensive first."""
    s = settings(cfg)
    now = now or time.time()
    keep = set(days_back(RANGES[rng], today))
    rules = load_rules() if rules is None else rules
    sessions = ledger.get("sessions") or {}
    lane_list = [l for l in snap.get("lanes") or [] if isinstance(l, dict)]
    reports = lane_reports(lane_list, keep, snap.get("seats"))
    lane_by_sid, lane_by_pid = {}, {}
    for l in lane_list:
        for r in l.get("runs") or []:
            if r.get("session_id"):
                lane_by_sid[r["session_id"]] = l
        if l.get("pid"):
            lane_by_pid[l["pid"]] = l
    live, labels = {}, {}
    for seat in snap.get("seats") or []:
        labels[seat["id"]] = seat.get("nickname") or seat.get("label") or seat["id"]
        for x in seat.get("sessions") or []:
            if x.get("id") and x.get("live", True):
                live[x["id"]] = (seat, x)
    rows, totals = [], {"usd": 0.0, "items": 0, "tokens": 0, "sessions": 0}
    burned = []
    for sid in set(live) | {k for k, r in sessions.items() if any(d in keep for d in (r.get("$") or {}))}:
        r = sessions.get(sid) or {}
        cost = usd(r, keep)
        ship = shipped(r, keep, reports.get(sid, 0))
        tok = tokens(r, keep)
        totals["usd"] += cost; totals["items"] += ship["items"]; totals["tokens"] += tok; totals["sessions"] += 1
        seat, x = live.get(sid, (None, None))
        lane = (lane_by_pid.get(x.get("pid")) if x else None) or lane_by_sid.get(sid)
        row = {"id": sid, "seat": (seat or {}).get("id") or r.get("s"), "project": r.get("p") or (os.path.basename(x["cwd"]) if x and x.get("cwd") else None),
               "name": (x or {}).get("name") or (lane or {}).get("title") or None, "live": x is not None,
               "state": (x or {}).get("state"), "lane": (lane or {}).get("id"), "usd": round(cost, 2), "tokens": tok, "shipped": ship,
               "usd_per_item": per_item(cost, ship["items"]), "usd_all": round(sum((r.get("$") or {}).values()) / 1e6, 2),
               "helper_share": helper_share(r)}
        row["seat_label"] = labels.get(row["seat"]) or row["seat"]
        row["workstream"] = workstream_of(row["project"], rules)
        c = (x or {}).get("context")
        if c:
            row["context"] = {**c, "level": level(c.get("now"), s)}
        if x and x.get("talk") in ("direct", "review"):
            row["restart"] = {"talk": x["talk"], "lane": bool(lane and x.get("talk") == "direct")}
        rows.append(row)
        if cost >= s["burn_usd"] and not ship["items"]:
            burned.append(sid)
    rows.sort(key=lambda r: (not r["live"] or r["state"] not in ("working", "waiting"), -r["usd"]))
    shown = [r for r in rows if r["live"]] + [r for r in rows if not r["live"]][:max(0, TOP - sum(1 for r in rows if r["live"]))]
    by_id = {r["id"]: r for r in rows}
    for r in shown + [by_id[b] for b in burned if by_id[b] not in shown]:
        h = helpers.of(folders.get(r["id"]) / "subagents" if folders.get(r["id"]) else None)
        flags = []
        if h["count"] > s["max_helpers"]:
            flags.append("many")
        if h["big_reads"]:
            flags.append("big_reads")
        r["helpers"] = {**h, "flags": flags}
    burned_rows = sorted((by_id[b] for b in burned), key=lambda r: -r["usd"])[:20]
    totals["usd"] = round(totals["usd"], 2)
    totals["usd_per_item"] = per_item(totals["usd"], totals["items"])
    return {"at": now, "range": rng, "settings": s, "sessions": shown, "burned": burned_rows, "totals": totals,
            "top": sorted((r for r in rows), key=lambda r: -r["usd"])[:5], "workstreams_configured": bool(rules)}


def workstreams(ledger: dict, days: int, rules: list | None = None, today: date | None = None, lane_list: list | None = None) -> dict:
    """/api/workstreams: per workstream over the range, and this week (from Monday) against the same days last week."""
    rules = load_rules() if rules is None else rules
    today = today or date.today()
    keep = set(days_back(days, today))
    monday = today - timedelta(days=today.weekday())
    this_week = {(monday + timedelta(days=i)).isoformat() for i in range(today.weekday() + 1)}
    last_week = {(monday - timedelta(days=7 - i)).isoformat() for i in range(today.weekday() + 1)}   # the same days of it
    reports = lane_reports(lane_list or [], keep)
    names = [r["name"] for r in rules]
    rows = {n: {"name": n, "usd": 0.0, "tokens": 0, "items": 0, "sessions": 0, "week_usd": 0.0, "last_week_usd": 0.0,
                "weekly_usd": next((r["weekly_usd"] for r in rules if r["name"] == n), None)} for n in names + [OTHER]}
    for sid, r in (ledger.get("sessions") or {}).items():
        spend = r.get("$") or {}
        days_of = set(spend) | set(r.get("d") or {})
        if not days_of & (keep | last_week):
            continue
        row = rows[workstream_of(r.get("p"), rules)]
        cost = usd(r, keep)
        if cost or tokens(r, keep):
            row["sessions"] += 1
        row["usd"] += cost
        row["tokens"] += tokens(r, keep)
        row["items"] += shipped(r, keep, reports.get(sid, 0))["items"]
        row["week_usd"] += usd(r, this_week)
        row["last_week_usd"] += usd(r, last_week)
    total = sum(r["usd"] for r in rows.values()) or 0
    out = []
    for r in rows.values():
        if not r["sessions"] and not r["last_week_usd"] and not r["week_usd"] and r["name"] == OTHER:
            continue
        r["usd"] = round(r["usd"], 2); r["week_usd"] = round(r["week_usd"], 2); r["last_week_usd"] = round(r["last_week_usd"], 2)
        r["share"] = round(r["usd"] / total, 4) if total else 0
        r["usd_per_item"] = per_item(r["usd"], r["items"])
        r["progress"] = round(r["week_usd"] / r["weekly_usd"], 3) if r["weekly_usd"] else None
        out.append(r)
    return {"days": days, "rows": out, "total_usd": round(total, 2), "configured": bool(rules),
            "week_from": monday.isoformat(), "file": "~/.config/claude-office/workstreams.json"}


# -- save and restart -----------------------------------------------------------------------------------------------
class Restarter:
    """Sessions asked to save and restart (state/health.json): the automatic policy asks each one once."""

    def __init__(self, path: Path | None):
        self.path, self.lock = path, threading.Lock()
        d = config.read_state(path) if path else None
        self.sent: dict[str, float] = {k: v for k, v in d.items() if isinstance(v, (int, float))} if isinstance(d, dict) else {}

    def asked(self, sid: str) -> float | None:
        return self.sent.get(sid)

    def note(self, sid: str, now: float) -> None:
        with self.lock:
            self.sent[sid] = now
            self.sent = {k: v for k, v in self.sent.items() if now - v < 8 * 86400}
            if not self.path:
                return
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.path.with_suffix(".tmp")
                tmp.write_text(json.dumps(self.sent, separators=(",", ":")))
                os.replace(tmp, self.path)
            except OSError:
                pass

    def auto(self, seats: list[dict], lane_list: list, cfg: dict, now: float, ask) -> list[tuple]:
        """The automatic policy: each office lane past red, once. ask(seat, x, lane) delivers (raising on failure) and
        returns the context in thousands. Returns [(seat, name, thousands)] for the news."""
        s = settings(cfg)
        if not s["auto_restart"]:
            return []
        by_pid = {l.get("pid"): l for l in lane_list or [] if isinstance(l, dict) and l.get("pid")}
        out = []
        for seat in seats:
            if seat.get("kind") != "claude":
                continue
            for x in seat.get("sessions", []):
                c = x.get("context") or {}
                lane = by_pid.get(x.get("pid"))
                if not x.get("live", True) or x.get("talk") != "direct" or not lane or x.get("id") in self.sent \
                        or level(c.get("now"), s) != "red" or x.get("state") not in ("working", "waiting"):
                    continue
                try:
                    k = ask(seat, x, lane)
                except Exception:                      # not delivered: try again on the next look
                    continue
                self.note(x["id"], now)
                out.append((seat, x.get("name") or "a lane", k))
        return out


def text_for(context: int | None) -> str:
    return TEXT.format(k=round((context or 0) / 1000))


# -- the terminal table (claude-office health) ----------------------------------------------------------------------
def _usd(v) -> str:
    return "–" if v is None else f"${v:,.0f}" if v >= 100 else f"${v:,.2f}"


def _k(n) -> str:
    return "–" if not n else f"{n / 1e6:.1f}M" if n >= 1e6 else f"{round(n / 1000)}k"


def _cut(s, n: int) -> str:
    s = str(s or "")
    return s if len(s) <= n else s[:n - 1] + "…"


def table(h: dict, ws: dict | None = None, width: int = 120) -> str:
    """/api/health (and /api/workstreams) as plain text: the working sessions by context, the most expensive, the ones
    that shipped nothing, and the workstreams."""
    words = {"today": "today", "2": "since yesterday", "7": "last 7 days"}
    t, s = h.get("totals") or {}, h.get("settings") or DEFAULTS
    out = [f"Lane health · {words.get(h.get('range'), '')} · {_usd(t.get('usd', 0))} at list price · {t.get('items', 0)} shipped"
           f" · {_usd(t.get('usd_per_item'))} per shipped item · amber {s['amber_k']}k, red {s['red_k']}k", ""]
    live = sorted((r for r in h.get("sessions") or [] if r.get("live") and r.get("context")), key=lambda r: -r["context"]["now"])
    out.append(f"{'CONTEXT':>8}  {'LEVEL':<6} {'STEPS':>6}  {'SESSION':<34} {'SEAT':<10} {'LIST $':>8}  {'HELPERS':>7}")
    for r in live:
        c = r["context"]
        out.append(f"{_k(c['now']):>8}  {(c.get('level') or '').upper() if c.get('level') != 'ok' else '':<6} {c.get('steps') or 0:>6}  "
                   f"{_cut(r.get('name') or r.get('project') or r['id'][:8], 34):<34} {_cut(r.get('seat_label'), 10):<10} {_usd(r.get('usd')):>8}  "
                   f"{(r.get('helpers') or {}).get('count', 0):>7}")
    if not live:
        out.append("  nobody is working right now")
    out += ["", f"{'LIST $':>8}  {'SHIPPED':>7}  {'$/ITEM':>8}  {'SESSION':<34} WORKSTREAM"]
    for r in h.get("top") or []:
        out.append(f"{_usd(r['usd']):>8}  {r['shipped']['items']:>7}  {_usd(r.get('usd_per_item')):>8}  "
                   f"{_cut(r.get('name') or r.get('project') or r['id'][:8], 34):<34} {r.get('workstream') or ''}")
    burned = h.get("burned") or []
    if burned:
        out += ["", f"Spent at least {_usd(s['burn_usd'])} and shipped nothing:"]
        out += [f"{_usd(r['usd']):>8}  {_cut(r.get('name') or r.get('project') or r['id'][:8], 34):<34} "
                f"{(r.get('helpers') or {}).get('count', 0)} helpers" for r in burned]
    if ws:
        out += ["", f"Workstreams, last {ws['days']} days" + ("" if ws.get("configured") else f" (no rules yet: {ws.get('file')})"),
                f"{'WORKSTREAM':<22} {'LIST $':>9} {'SHARE':>6} {'$/ITEM':>8} {'THIS WEEK':>10} {'LAST WEEK':>10} {'TARGET':>8}"]
        for r in ws.get("rows") or []:
            tg = f"{round(r['progress'] * 100)}%" if r.get("progress") is not None else "–"
            out.append(f"{_cut(r['name'], 22):<22} {_usd(r['usd']):>9} {round(r['share'] * 100):>5}% {_usd(r.get('usd_per_item')):>8} "
                       f"{_usd(r['week_usd']):>10} {_usd(r['last_week_usd']):>10} {tg:>8}")
    return "\n".join(line[:width] for line in out)
