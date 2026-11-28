"""Office lanes: work the CEO hands out from the office, run headless on whichever seat the divider picks.

Each lane lives in ``~/.local/share/claude-office/lanes/<id>/`` with its brief, STATE (progress notes the
agent keeps, so it can resume on another seat), REPORT (written when done) and log. A lane runs as a transient
systemd user unit ``office-lane-<id>`` at low CPU priority with no display, so it survives the office server
restarting and never pops windows on the desktop. When a seat hits its usage limit mid-run, the runner marks
the seat as resting until its reset and resumes the lane on the next seat the divider picks.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

from . import config, divider, messaging

LANE_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,40}$")
LIMIT_RE = re.compile(r"hit your .*limit|usage limit|limit reached|rate.?limit.*exceeded|session limit", re.I)
NET_RE = re.compile(r"EAI_AGAIN|ENOTFOUND|ECONNREFUSED|ECONNRESET|ETIMEDOUT|Can't reach the API|stream disconnected", re.I)
RESET_RE = re.compile(r"resets\s+([^(\n·]+?)\s*(?:\(([^)]+)\))?\s*$", re.I | re.M)
MODELS = ("opus", "sonnet", "haiku", "fable")
PERMISSIONS = ("acceptEdits", "bypassPermissions", "default", "plan")


def lanes_dir() -> Path:
    return config.DATA_DIR / "lanes"


def lane_dir(lane_id: str) -> Path:
    if not LANE_ID.match(lane_id):
        raise ValueError("bad lane id")
    return lanes_dir() / lane_id


def unit_name(lane_id: str) -> str:
    return f"office-lane-{lane_id}"


def _slug(title: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:24].strip("-")
    return s or "lane"


def load_lane(lane_id: str) -> dict | None:
    try:
        return json.loads((lane_dir(lane_id) / "lane.json").read_text())
    except (OSError, ValueError):
        return None


def save_lane(lane: dict) -> None:
    d = lane_dir(lane["id"])
    tmp = d / "lane.json.tmp"
    tmp.write_text(json.dumps(lane, indent=2))
    tmp.replace(d / "lane.json")


def limits_path() -> Path:
    return config.STATE_DIR / "seat-limits.json"


@contextlib.contextmanager
def office_lock(name: str):
    """A cross-process lock, so two lane runners never pick the same free slot or lose a limit update."""
    config.STATE_DIR.mkdir(parents=True, exist_ok=True)
    with open(config.STATE_DIR / f"{name}.lock", "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def read_limits() -> dict:
    try:
        data = json.loads(limits_path().read_text())
        now = time.time()
        return {k: v for k, v in data.items() if isinstance(v, (int, float)) and v > now}
    except (OSError, ValueError):
        return {}


def mark_limited(seat_id: str, until: float) -> None:
    with office_lock("limits"):
        data = read_limits()
        data[seat_id] = max(until, data.get(seat_id, 0))
        tmp = limits_path().with_suffix(".tmp")
        tmp.write_text(json.dumps(data))
        tmp.replace(limits_path())


def parse_reset(text: str, now: float | None = None) -> float:
    """Epoch of 'resets 3am (Asia/Kolkata)' / 'resets 9:40pm' in a limit line; falls back to 30 minutes."""
    now = now or time.time()
    m = None
    for m in RESET_RE.finditer(text or ""):
        pass
    if m:
        when, tz = m.group(1).strip(), (m.group(2) or "").strip()
        env = dict(os.environ, TZ=tz) if tz else None
        try:
            out = subprocess.run(["date", "-d", when, "+%s"], capture_output=True, text=True, env=env, timeout=5)
            e = int(out.stdout.strip())
            if e <= now:
                e += 86400
            return e + 120
        except (ValueError, OSError, subprocess.SubprocessError):
            pass
    return now + 1800


def active_lane_units() -> set[str] | None:
    """Every running office-lane unit, in one systemctl call; None when systemd could not be asked."""
    try:
        r = subprocess.run(["systemctl", "--user", "list-units", "office-lane-*", "--type=service", "--output=json",
                            "--no-pager"], capture_output=True, text=True, timeout=8)
        if r.returncode != 0:
            return None
        return {u["unit"].removesuffix(".service") for u in json.loads(r.stdout or "[]")
                if u.get("active") in ("active", "activating")}
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def boot_id() -> str | None:
    """This boot of the machine (a new one after every restart)."""
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip() or None
    except OSError:
        return None


GRACE_S = 90                    # a unit just started may not be listed yet


UNFINISHED = ("scheduled", "queued", "starting", "running", "waiting")


def unfinished_lanes(statuses=UNFINISHED) -> list[dict]:
    """Every lane that has not finished, however old (list_lanes shows only the newest 40)."""
    d = lanes_dir()
    out = []
    for p in d.iterdir() if d.is_dir() else []:
        lane = load_lane(p.name)
        if lane and lane.get("status") in statuses:
            out.append(lane)
    return out


def list_lanes() -> list[dict]:
    out = []
    d = lanes_dir()
    every = sorted(d.iterdir() if d.is_dir() else [], key=lambda p: p.stat().st_mtime, reverse=True)
    # The 40 most recently changed, and every older lane still to finish (a long backlog must stay in view).
    dirs = every[:40] + [p for p in every[40:440] if (load_lane(p.name) or {}).get("status") in UNFINISHED + ("interrupted",)]
    active = active_lane_units() if dirs else set()
    now, boot = time.time(), None
    for p in dirs:
        lane = load_lane(p.name)
        if not lane:
            continue
        lane["report_status"] = _first_line(p / "REPORT.md")
        lane["state_tail"] = _tail(p / "STATE.md", 6)
        lane["unit_active"] = active is not None and unit_name(lane["id"]) in active
        if active is not None and not lane["unit_active"] and lane.get("status") in ("running", "starting", "waiting", "queued"):
            started = lane.get("unit_started_at")
            full = load_lane(lane["id"]) or {}
            if started and now - started > GRACE_S and not lane.get("stop_requested") \
                    and full.get("status") == lane["status"] and full.get("unit_started_at") == started:   # not resumed since
                # The unit is gone and nobody stopped it: a restart, a crash or the OOM killer cut it off. Kept, so the
                # office can offer to resume it.
                boot = boot or boot_id()
                full.update(status="interrupted", interrupted_at=now, reboot=bool(boot and lane.get("boot_id") and lane["boot_id"] != boot))
                save_lane(full)
                _log(lane["id"], "interrupted: its unit is gone" + (" after a restart of the machine" if full["reboot"] else ""))
                lane.update(status="interrupted", interrupted_at=now, reboot=full["reboot"])
            else:
                lane["status"] = "stopped"   # the unit died without the runner recording why
        out.append(lane)
    backlog = sorted((l for l in out if l.get("status") == "scheduled" and (l.get("schedule") or {}).get("backlog")),
                     key=lambda l: ((l.get("schedule") or {}).get("order") or l.get("created_at") or 0, l.get("created_at") or 0))
    for i, l in enumerate(backlog):                   # its place in line, in the order backlog_next starts them
        l["backlog_pos"] = i
    return out


def _first_line(path: Path) -> str | None:
    from .sessions import first_line
    return first_line(str(path))


def _tail(path: Path, n: int) -> str | None:
    from .sessions import tail_text
    return tail_text(str(path), n, 8192) or None


def unit_active(unit: str) -> bool:
    try:
        r = subprocess.run(["systemctl", "--user", "is-active", unit], capture_output=True, text=True, timeout=5)
        return r.stdout.strip() in ("active", "activating")
    except (OSError, subprocess.SubprocessError):
        return False


# ------------------------------------------------------------------------------------------------ create

# Chains: stages that follow a lane in the same folder, each started when the one before reports DONE, with that
# report in its brief. The presets the hire form offers:
CHAIN_PRESETS = {
    "review": [("Review", "Review the previous stage's work in this folder with fresh eyes. Read its report below, then the "
                "changes (git log and git diff against the main branch). Check correctness, tests and edge cases, and "
                "anything it skipped. Fix small problems yourself and list the rest in your report; do not redo the work.")],
    "fix-review": [("Fix", "The previous stage investigated; its report is below. Fix what it found, with tests, in this folder, "
                    "and commit on a branch. If it found nothing to fix, say so in your report and stop."),
                   ("Review", "Review the previous stage's fix in this folder with fresh eyes. Read its report below, then the "
                    "changes (git log and git diff against the main branch). Check correctness, tests and edge cases. Fix "
                    "small problems yourself and list the rest in your report; do not redo the work.")],
}
CHAIN_PRESETS["second-opinion"] = [("Second opinion", "You are a second pair of eyes from a different model. Review the previous stage's "
                                   "work in this folder: read its report below, then the changes (git log and git diff against the main "
                                   "branch). Say plainly what is wrong, risky or missing, with file and line; fix only what is clearly "
                                   "broken. Do not redo the work.", "codex")]
MAX_STAGES = 5


def chain_from(body_chain, title: str) -> list[dict]:
    """The stages after a lane: a preset name ("review", "fix-review") or a list of {"title", "brief"}."""
    if not body_chain:
        return []
    if isinstance(body_chain, str):
        if body_chain not in CHAIN_PRESETS:
            raise ValueError("Unknown chain")
        return [{"title": f"{st[0]}: {title}"[:80], "brief": st[1], **({"seat_kind": st[2]} if len(st) > 2 else {})}
                for st in CHAIN_PRESETS[body_chain]]
    if not isinstance(body_chain, list) or len(body_chain) > MAX_STAGES - 1:
        raise ValueError(f"A chain has at most {MAX_STAGES} stages")
    out = []
    for st in body_chain:
        if not isinstance(st, dict) or not isinstance(st.get("title"), str) or not isinstance(st.get("brief"), str) \
                or not st["title"].strip() or not st["brief"].strip() or len(st["brief"]) > 20000:
            raise ValueError("Every stage needs a title and a brief")
        out.append({"title": " ".join(st["title"].split())[:80], "brief": st["brief"].strip()})
    return out


def schedule_from(body_start, now: float | None = None) -> dict | None:
    """When a hired lane starts: None (now), {"at": epoch} within the next week, or {"left": N} (as soon as some
    Claude seat has N% of its 5-hour window left, and is not out of its week)."""
    if not body_start:
        return None
    now = now or time.time()
    if not isinstance(body_start, dict):
        raise ValueError("start must be an object")
    if "at" in body_start:
        at = body_start["at"]
        if isinstance(at, bool) or not isinstance(at, (int, float)) or not now - 60 <= at <= now + 7 * 86400:
            raise ValueError("A lane can be scheduled up to a week ahead")
        return {"at": float(at)}
    if "left" in body_start:
        n = body_start["left"]
        if isinstance(n, bool) or not isinstance(n, int) or not 5 <= n <= 100:
            raise ValueError("left must be a percentage from 5 to 100")
        return {"left": n}
    if body_start.get("backlog") is True:             # the backlog: started oldest first, one at a time, as seats free up
        return {"backlog": True, "order": now}
    raise ValueError("start needs at, left or backlog")


def due(lane: dict, seats: list[dict], now: float) -> bool:
    """Whether a scheduled lane should start now."""
    sch = lane.get("schedule") or {}
    if "at" in sch:
        return now >= sch["at"]
    if "left" in sch:
        for s in seats:
            u = s.get("usage") or {}
            five, week = (u.get("five_hour") or {}).get("pct"), (u.get("weekly") or {}).get("pct")
            if s.get("kind") == "claude" and s.get("status") not in ("limited", "offline", "benched") and five is not None \
                    and (s.get("divider") or {}).get("enabled", True) and (s.get("health") or {}).get("state") != "login" \
                    and 100 - five >= sch["left"] and (week is None or week < 95):
                return True
    return False


def backlog_next(lanes_now: list[dict], can_hire: bool, now: float) -> str | None:
    """The backlog lane to start now: the first in order, when the divider has a seat for a lane and no lane has
    just been started (one at a time, so each finds its seat before the next goes)."""
    if not can_hire or any(l.get("status") in ("queued", "starting") and now - (l.get("unit_started_at") or l.get("created_at") or 0) < 90 for l in lanes_now):
        return None
    queue = sorted((l for l in lanes_now if l.get("status") == "scheduled" and (l.get("schedule") or {}).get("backlog")),
                   key=lambda l: ((l.get("schedule") or {}).get("order") or l.get("created_at") or 0, l.get("created_at") or 0))
    return queue[0]["id"] if queue else None


def to_front(lane_id: str) -> dict:
    """A backlog lane goes to the head of the queue."""
    with office_lock("schedule"):                        # the scheduler may be starting it right now
        lane = load_lane(lane_id)
        if not lane or not (lane.get("schedule") or {}).get("backlog") or lane.get("status") != "scheduled":
            raise ValueError("That lane is not in the backlog")
        first = min(((l.get("schedule") or {}).get("order") or 0) for l in unfinished_lanes(("scheduled",)) if (l.get("schedule") or {}).get("backlog"))
        lane["schedule"]["order"] = first - 1
        save_lane(lane)
    return lane


def start_scheduled(seats: list[dict], now: float | None = None, can_hire: bool = False) -> list[dict]:
    """Start every scheduled lane that is due, and the backlog's next when there is room; returns the lanes started."""
    now = now or time.time()
    started = []
    pending = unfinished_lanes()
    nxt = backlog_next(pending, can_hire, now)
    for lane in pending:
        if lane.get("status") == "scheduled" and ((lane.get("schedule") or {}).get("backlog") and lane["id"] == nxt
                                                  or not (lane.get("schedule") or {}).get("backlog") and due(lane, seats, now)):
            with office_lock("schedule"):                    # never between to_front's read and its save
                full = load_lane(lane["id"])
                if not full or full.get("status") != "scheduled":   # started by hand since the list was read
                    continue
                refused = policy_refuses(full)               # the policy may have changed since it was scheduled
                if refused:
                    (lane_dir(full["id"]) / "REPORT.md").write_text(f"STATUS: BLOCKED - the lane policy refused it: {refused}\n")
                    full.update(status="blocked", finished_at=now, report_status=f"STATUS: BLOCKED - the lane policy refused it: {refused}")
                    save_lane(full)
                    _log(full["id"], f"refused by the lane policy: {refused}")
                    continue
                full["status"] = "queued"
                save_lane(full)
            try:
                start_unit(full["id"])
                started.append(full)
            except (ValueError, OSError) as e:
                if "already running" in str(e):             # someone started it a moment ago: leave it running
                    continue
                full["status"] = "scheduled"
                save_lane(full)
                _log(full["id"], f"could not start on schedule: {e}")
            except RuntimeError as e:                      # systemd-run refused: start_unit marked it failed
                _log(full["id"], f"could not start on schedule: {e}")
    return started


def create_lane(title: str, brief: str, workdir: str, seat: str, model: str, permission_mode: str,
                seat_ids: list[str], cfg: dict, launch: bool = True, allow_messages: bool = True,
                resume_session: str | None = None, chain: list[dict] | None = None, chain_of: dict | None = None,
                schedule: dict | None = None, max_minutes: int | None = None, bakeoff: dict | None = None,
                worktree: bool = False, handoff: str = "cold", fork: bool = False) -> dict:
    title = " ".join(str(title).split())[:80]
    if max_minutes is not None and (isinstance(max_minutes, bool) or not isinstance(max_minutes, int) or not 5 <= max_minutes <= 1440):
        raise ValueError("A time limit is 5 to 1440 minutes")
    if not title or not str(brief).strip():
        raise ValueError("A lane needs a title and a brief")
    workdir = os.path.realpath(os.path.expanduser(workdir or cfg["default_workdir"]))
    if not os.path.isdir(workdir):
        raise ValueError(f"Working directory does not exist: {workdir}")
    if seat != "auto" and seat not in seat_ids:
        raise ValueError(f"Unknown seat {seat}")
    if model not in MODELS:
        raise ValueError(f"Model must be one of {', '.join(MODELS)}")
    if permission_mode not in PERMISSIONS:
        raise ValueError(f"Permission mode must be one of {', '.join(PERMISSIONS)}")
    check_policy(workdir, permission_mode, cfg)
    if resume_session is not None and (not isinstance(resume_session, str)
                                       or not messaging.SESSION_ID.fullmatch(resume_session)):
        raise ValueError("A follow-up needs a session id")
    if handoff not in ("cold", "warm"):
        raise ValueError("A hand-off is cold (fresh from its notes) or warm (the same conversation)")
    lane_id = f"{time.strftime('%m%d-%H%M%S')}-{_slug(title)}"
    if lane_dir(lane_id).exists():                       # two hires in the same second with the same title
        lane_id = f"{lane_id[:-4] if len(lane_id) > 40 else lane_id}-{os.urandom(2).hex()}"
    tree = None
    if worktree:                                         # its own checkout on a new branch, next to the repository
        workdir, tree = make_worktree(workdir, lane_id)
        try:
            check_policy(workdir, permission_mode, cfg)
        except ValueError:
            remove_worktree(tree)
            raise
    d = lane_dir(lane_id)
    d.mkdir(parents=True, exist_ok=False)
    d.chmod(0o700)   # briefs and logs can hold private details
    (d / "brief.md").write_text(str(brief).strip() + "\n")
    (d / "STATE.md").write_text("")
    lane = {
        "id": lane_id, "title": title, "workdir": workdir, "seat_pref": seat, "model": model,
        "permission_mode": permission_mode, "created_at": time.time(), "status": "queued",
        "seat": None, "runs": [], "unit": unit_name(lane_id), "allow_messages": bool(allow_messages),
        "resume_session": resume_session,
        "chain": chain or [],                                  # the stages still to come after this one
        "chain_of": chain_of or ({"step": 1, "of": 1 + len(chain), "first": lane_id} if chain else None),
        "schedule": schedule,
        "max_minutes": max_minutes,                            # its time budget, from when it first starts (None: none)
        "bakeoff": bakeoff,                                    # {"id", "side": "A" | "B", "winner"}: one of two contenders
        "worktree": tree,                                      # {"path", "branch", "repo"}: its own git worktree, or None
        "handoff": handoff,                                    # on a limit: cold (a fresh start from STATE) or warm (the same conversation)
        "fork": bool(fork and resume_session),                 # continue a copy of a live session's conversation (--fork-session)
    }
    if schedule:                                       # starts later: the office starts it when it is due
        lane["status"] = "scheduled"
    save_lane(lane)
    if launch and not schedule:
        start_unit(lane_id)
    return load_lane(lane_id) or lane


REPO_UMASK = -1      # the umask the office started with (serve() sets its own to 077): git checkouts in your repositories use it


def make_worktree(workdir: str, lane_id: str) -> tuple[str, dict]:
    """A git worktree for a lane: a new branch lane/<id> from the repository's HEAD, checked out in <repo>.lanes/<id>
    beside the repository (never inside it, where its tests and searches would find the copy). Returns the folder the
    lane works in (the same place inside the copy as workdir was in the repository) and {path, branch, repo}."""
    git = lambda *a: subprocess.run(["git", *a], capture_output=True, text=True, timeout=60, umask=REPO_UMASK)
    r = git("-C", workdir, "rev-parse", "--show-toplevel")
    if r.returncode != 0:
        raise ValueError(f"{workdir} is not in a git repository, so the lane cannot have its own worktree there")
    top = r.stdout.strip()
    main = top                                           # beside the main checkout, even when hired from inside a worktree
    c = git("-C", top, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if c.returncode == 0 and os.path.basename(c.stdout.strip().rstrip("/")) == ".git":
        main = os.path.dirname(c.stdout.strip().rstrip("/"))
    dest, branch = os.path.join(os.path.dirname(main), os.path.basename(main) + ".lanes", lane_id), f"lane/{lane_id}"
    try:
        if not os.path.isdir(os.path.dirname(dest)):
            try:
                os.makedirs(os.path.dirname(dest))
                if REPO_UMASK >= 0:                          # made like your other folders, not like the office's own
                    os.chmod(os.path.dirname(dest), 0o777 & ~REPO_UMASK)
            except FileExistsError:                          # another hire made it at the same moment
                pass
    except OSError as e:
        raise ValueError(f"Could not make a folder for the lane's worktree beside the repository: {e.strerror or e}") from None
    r = git("-C", top, "worktree", "add", "-q", "-b", branch, dest, "HEAD")
    if r.returncode != 0:
        raise ValueError("Could not make the lane's worktree: " + (r.stderr or r.stdout).strip()[:200])
    rel = os.path.relpath(workdir, top)
    return (dest if rel == "." else os.path.join(dest, rel)), {"path": dest, "branch": branch, "repo": top}


def remove_worktree(tree: dict | None) -> None:
    """Take a lane's worktree and its new branch away again, when the lane could not be hired after all."""
    if not tree:
        return
    subprocess.run(["git", "-C", tree["repo"], "worktree", "remove", "--force", tree["path"]], capture_output=True, text=True, timeout=60)
    subprocess.run(["git", "-C", tree["repo"], "branch", "-D", tree["branch"]], capture_output=True, text=True, timeout=30)


def policy(cfg: dict) -> dict:
    """The lane safety policy from config.json, checked: the folders lanes may work under, whether full trust is
    allowed, and the systemd caps on each lane (anything malformed reads as no cap)."""
    p = cfg.get("lane_policy") if isinstance(cfg.get("lane_policy"), dict) else {}
    roots = p.get("roots") if isinstance(p.get("roots"), list) else []
    mem = str(p.get("memory_max") or "").strip()
    tasks = p.get("tasks_max")
    return {"roots": [os.path.realpath(os.path.expanduser(r)) for r in roots if isinstance(r, str) and r.strip()][:20],
            "allow_full_trust": p.get("allow_full_trust", True) is not False,
            "memory_max": _mem(mem),
            "tasks_max": tasks if isinstance(tasks, int) and not isinstance(tasks, bool) and 64 <= tasks <= 1_000_000 else None}


def _mem(v: str) -> str | None:
    """A memory cap for systemd: "8G", "8g", "512M", "50%"; zero, "" or anything else is no cap."""
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([KMGTkmgt]?)|(\d{1,2})%", v)
    if not m or float(m.group(1) or m.group(3)) <= 0:
        return None
    return f"{m.group(3)}%" if m.group(3) else m.group(1) + m.group(2).upper()


def check_policy(workdir: str, permission_mode: str, cfg: dict) -> None:
    """Refuse a lane the policy does not allow (raised as the reason, for the page and the CLI)."""
    p = policy(cfg)
    if p["roots"] and not any(workdir == r or workdir.startswith(r.rstrip("/") + "/") for r in p["roots"]):
        raise ValueError(f"Lanes work only under {', '.join(p['roots'])} (lane_policy.roots in config.json): {workdir} is outside")
    if permission_mode == "bypassPermissions":
        if not p["allow_full_trust"]:
            raise ValueError("Full trust is off for lanes (lane_policy.allow_full_trust in config.json): choose Edit files instead")
        if workdir in ("/", os.path.realpath(str(config.HOME))):
            raise ValueError("Full trust is never given to a lane in / or your whole home folder: pick a project folder")


def policy_refuses(lane: dict) -> str | None:
    """Why the lane policy, as config.json says now, will not let this lane run (None: it may)."""
    if not lane.get("workdir"):
        return None
    try:
        check_policy(lane["workdir"], lane.get("permission_mode") or "acceptEdits", config.load_config())
    except ValueError as e:
        return str(e)
    return None


def unit_limits(cfg: dict) -> list[str]:
    """systemd-run properties that cap a lane's memory and processes."""
    p, out = policy(cfg), []
    if p["memory_max"]:
        out += ["-p", f"MemoryMax={p['memory_max']}"]
    if p["tasks_max"]:
        out += ["-p", f"TasksMax={p['tasks_max']}"]
    return out


def start_unit(lane_id: str) -> None:
    lane = load_lane(lane_id)
    if not lane:
        raise ValueError("No such lane")
    if unit_active(unit_name(lane_id)):
        raise ValueError("Lane is already running")
    env_path = os.environ.get("PATH", "/usr/bin:/bin")
    cmd = ["systemd-run", "--user", f"--unit={unit_name(lane_id)}", "--collect", "--quiet",
           "--nice=15", "-p", "CPUWeight=20", *unit_limits(config.load_config()),
           "--setenv=DISPLAY=", "--setenv=WAYLAND_DISPLAY=",
           f"--setenv=PATH={env_path}", f"--setenv=HOME={config.HOME}",
           f"--setenv=PYTHONPATH={config.REPO_DIR}",
           # The runner starts in the office's own folder: `python -m` imports from the current directory first,
           # so starting in the lane's workdir would run any `office/` package found there. The agent itself still
           # works in the lane's workdir (see _command).
           f"--working-directory={config.REPO_DIR}",
           sys.executable, "-m", "office", "run-lane", lane_id]
    for var in ("CLAUDE_OFFICE_HOME", "CLAUDE_OFFICE_CONFIG", "CLAUDE_OFFICE_STATE", "CLAUDE_OFFICE_DATA"):
        if os.environ.get(var):
            cmd.insert(-5, f"--setenv={var}={os.environ[var]}")
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
    if r.returncode != 0:
        lane["status"] = "failed"
        lane["error"] = (r.stderr or r.stdout).strip()[:300]
        save_lane(lane)
        raise RuntimeError(f"systemd-run failed: {lane['error']}")
    lane["status"] = "starting"
    lane.pop("stop_requested", None)
    lane.update(boot_id=boot_id(), unit_started_at=time.time())    # to tell a lane cut off by a restart (list_lanes)
    lane.pop("interrupted_at", None); lane.pop("reboot", None)
    save_lane(lane)


def stop_lane(lane_id: str) -> dict:
    lane = load_lane(lane_id)
    if not lane:
        raise ValueError("No such lane")
    lane["stop_requested"] = time.time()
    save_lane(lane)
    subprocess.run(["systemctl", "--user", "stop", unit_name(lane_id)], capture_output=True, timeout=30)
    lane = load_lane(lane_id) or lane
    if lane.get("status") not in ("done", "blocked", "failed"):
        lane["status"] = "stopped"
        lane["finished_at"] = time.time()                 # when it stopped (the lanes board's time, its archive)
    save_lane(lane)
    return lane


def interrupted_lanes() -> list[dict]:
    d = lanes_dir()
    return [l for p in (d.iterdir() if d.is_dir() else []) if (l := load_lane(p.name)) and l.get("status") == "interrupted"]


BAKEOFF_NOTE = ("\n\nThis is a bake-off: two agents get this same brief and the CEO compares the results. You are contender "
                "{side}. Make your changes on a new branch named bakeoff/{id}-{low} in a new git worktree under this folder, never "
                "on the current branch and never on the other contender's. Lead your report with a one-line summary, then what you "
                "did, how you checked it, and what you would do next, so the two reports can be read side by side.")


def hire_bakeoff(title: str, brief: str, workdir: str, sides: dict, permission_mode: str, seat_ids: list[str], cfg: dict,
                 max_minutes: int | None = None) -> list[dict]:
    """The same brief to two contenders, A and B (each {"seat", "model"}), each on its own branch: two lanes."""
    if set(sides) != {"A", "B"} or not all(isinstance(v, dict) for v in sides.values()):
        raise ValueError("A bake-off needs contenders A and B")
    title, brief = " ".join(str(title or "").split())[:72], str(brief or "").strip()
    if not title or not brief:
        raise ValueError("A lane needs a title and a brief")
    for side in ("A", "B"):                         # both contenders checked before either is hired
        v = sides[side]
        if (v.get("seat") or "auto") != "auto" and v.get("seat") not in seat_ids:
            raise ValueError(f"Contender {side}: unknown seat {v.get('seat')}")
        if (v.get("model") or cfg["lane_defaults"]["model"]) not in MODELS:
            raise ValueError(f"Contender {side}: model must be one of {', '.join(MODELS)}")
    bid = os.urandom(3).hex()
    out = []
    for side in ("A", "B"):                         # both written down first, then both started: never one alone
        v = sides[side]
        out.append(create_lane(f"{title} · {side}", brief + BAKEOFF_NOTE.format(side=side, id=bid, low=side.lower()),
                               workdir, v.get("seat") or "auto", v.get("model") or cfg["lane_defaults"]["model"], permission_mode,
                               seat_ids, cfg, launch=False, max_minutes=max_minutes, bakeoff={"id": bid, "side": side}))
    started = []
    try:
        for lane in out:
            start_unit(lane["id"])
            started.append(lane["id"])
    except Exception:                               # B could not start: A does not race alone
        for lid in started:
            try:
                stop_lane(lid)
            except (ValueError, OSError):
                pass
        for lane in out:
            full = load_lane(lane["id"]) or lane
            full.update(status="failed", error="the bake-off could not start both contenders")
            save_lane(full)
        raise
    return [load_lane(l["id"]) or l for l in out]


def judge_bakeoff(bid: str, winner: str) -> list[dict]:
    """The CEO's verdict on a bake-off: "A", "B" or "tie", kept on both lanes."""
    if winner not in ("A", "B", "tie"):
        raise ValueError("The winner is A, B or tie")
    both = [l for l in (load_lane(p.name) for p in (lanes_dir().iterdir() if lanes_dir().is_dir() else [])) if l and (l.get("bakeoff") or {}).get("id") == bid]
    if len(both) != 2:
        raise ValueError("No such bake-off")
    for l in both:
        l["bakeoff"] = dict(l["bakeoff"], winner=winner, judged_at=time.time())
        save_lane(l)
    return both


def resume_interrupted(seat_ids: list[str], gap: float = 3.0, ids: list[str] | None = None) -> list[str]:
    """Start the interrupted lanes again (those of `ids`, or all), one after another (the launch lock seats them one at a
    time). Each is read again just before: one stopped or resumed meanwhile is left alone."""
    out = []
    for lane in sorted(interrupted_lanes(), key=lambda l: l.get("interrupted_at") or 0):
        if ids is not None and lane["id"] not in ids:
            continue
        now = load_lane(lane["id"]) or {}
        if now.get("status") != "interrupted":
            continue
        try:
            resume_lane(lane["id"], None, seat_ids)
            out.append(lane["id"])
            time.sleep(gap)
        except (ValueError, OSError, RuntimeError) as e:
            _log(lane["id"], f"could not resume: {e}")
    return out


def resume_lane(lane_id: str, seat: str | None, seat_ids: list[str]) -> dict:
    lane = load_lane(lane_id)
    if not lane:
        raise ValueError("No such lane")
    refused = policy_refuses(lane)                      # the policy as it is now, not as it was at hire time
    if refused:
        raise ValueError(refused)
    lane.pop("warm_from", None)                         # a resume starts from its notes, not a stuck conversation
    rep = lane_dir(lane_id) / "REPORT.md"                # stopped by the policy before, allowed now: that report goes
    if rep.exists() and (_first_line(rep) or "").startswith("STATUS: BLOCKED - the lane policy refused it"):
        rep.unlink()
        lane.pop("report_status", None)
    if seat:
        if seat != "auto" and seat not in seat_ids:
            raise ValueError(f"Unknown seat {seat}")
        lane["seat_pref"] = seat
    lane["fails"] = 0
    lane.pop("deadline", None); lane.pop("stopped_reason", None)   # resumed by hand: a fresh time budget
    if lane.get("status") == "scheduled":             # started early: off the schedule, so it never starts twice
        lane["status"] = "queued"
    save_lane(lane)
    start_unit(lane_id)
    return load_lane(lane_id) or lane


# --------------------------------------------------------------------------------------------- the runner

def build_prompt(lane: dict, seat_id: str, cfg: dict) -> str:
    d = lane_dir(lane["id"])
    pre = cfg["lane_defaults"].get("preamble") or ""
    return (
        f'{messaging.LANE_PROMPT_START}{lane["title"]}" (lane id {lane["id"]}), working headless on the '
        f"seat {seat_id} in Claude Office. Nobody is watching this terminal; do not ask questions, decide. "
        f"Only when a decision is truly the CEO's (money, someone else's data, anything that cannot be undone), ask it "
        f"once with `PYTHONPATH={Path(__file__).resolve().parent.parent} python3 -P -m office ask \"<the question>\"` and keep "
        f"working on what does not depend on it: the answer comes back to you as a message. "
        f"Do not end your turn while a background task or workflow you still need is running.\n"
        f"Working directory: {lane['workdir']}\n"
        f"STATE file: {d / 'STATE.md'} - read it FIRST. If it has content you are RESUMING after a restart or a "
        f"seat switch: continue from it and do not redo finished steps. After every meaningful step append one "
        f"dated line to it: what you did and what is next.\n"
        f"REPORT file: {d / 'REPORT.md'} - write it only when finished. First line exactly "
        f"`STATUS: DONE - <one line>` or `STATUS: BLOCKED - <reason>`, then a short summary of what changed "
        f"and how you verified it.\n"
        + (f"TIME BUDGET: finish and write the REPORT by {time.strftime('%H:%M', time.localtime(lane['deadline']))} local time "
           f"(check the clock with `date` now and then). If you cannot finish by then, write a BLOCKED report saying how far "
           f"you got and what is left; the lane is stopped a few minutes after.\n" if lane.get("deadline") else "")
        + f"{pre}\n\nTHE BRIEF:\n{(d / 'brief.md').read_text()}"
    )


def _next_stage(lane: dict, cfg: dict) -> None:
    """Start the chain's next stage in the same folder, with this stage's report in its brief; a BLOCKED report stops it."""
    from .trust import _CLAIM
    if lane["status"] != "done" or not _CLAIM.match(_first_line(lane_dir(lane["id"]) / "REPORT.md") or ""):
        _log(lane["id"], "chain stopped: this stage did not report its work done, so the next one does not start")
        return
    nxt, rest = lane["chain"][0], lane["chain"][1:]
    report = (lane_dir(lane["id"]) / "REPORT.md").read_text(errors="replace")[:20000]
    of = lane.get("chain_of") or {"step": 1, "of": 1 + len(lane["chain"]), "first": lane["id"]}
    brief = (f"{nxt['brief']}\n\n---\nYou are stage {of['step'] + 1} of {of['of']} in a chain. The previous stage, "
             f"\"{lane['title']}\", worked in this same folder and reported:\n\n{report}")
    codex = config.codex_seat_meta(cfg)
    seats = [s["id"] for s in config.discover_claude_seats(cfg)] + [m["id"] for m in (codex, config.copilot_seat_meta(cfg)) if m]
    seat = (codex["id"] if codex else "auto") if nxt.get("seat_kind") == "codex" else lane.get("seat_pref") or "auto"   # a second opinion: another model
    try:
        new = create_lane(nxt["title"], brief, lane["workdir"], seat, lane["model"],
                          lane["permission_mode"], seats, cfg, allow_messages=lane.get("allow_messages", True),
                          chain=rest, chain_of={"step": of["step"] + 1, "of": of["of"], "first": of["first"], "after": lane["id"]})
        lane["chain_next"] = new["id"]
        save_lane(lane)
        _log(lane["id"], f"chain: started the next stage {new['id']}")
    except (ValueError, OSError) as e:
        _log(lane["id"], f"chain: could not start the next stage: {e}")


def _log(lane_id: str, text: str) -> None:
    with open(lane_dir(lane_id) / "lane.log", "a") as f:
        f.write(f"=== {time.strftime('%Y-%m-%dT%H:%M:%S%z')} {text}\n")


def _log_tail(lane_id: str, n: int = 6, since: int = 0) -> str:
    """The log's last lines, from `since` (a byte offset: this run's own output, never an earlier run's limit line)."""
    try:
        with open(lane_dir(lane_id) / "lane.log", "rb") as f:
            f.seek(0, 2)
            f.seek(max(since, f.tell() - 4096))
            return "\n".join(f.read().decode(errors="replace").splitlines()[-n:])
    except OSError:
        return ""


def _choose_seat(lane: dict, exclude: tuple = ()) -> tuple[str | None, str, float | None]:
    from .snapshot import quick_seats
    seats = quick_seats()
    ids = [s["id"] for s in seats]
    cfg = divider.load(ids, {s["id"]: s.get("kind") for s in seats})
    if lane["seat_pref"] != "auto":
        # A pinned lane overrides the split and caps (the CEO chose), but not a dead login or a spent plan.
        pinned = next((s for s in seats if s["id"] == lane["seat_pref"]), None)
        if not pinned:
            return None, f"{lane['seat_pref']} is not a seat any more", None
        if (pinned.get("health") or {}).get("state") == "login":
            return None, f"{lane['seat_pref']} needs /login", time.time() + 600
        lu = read_limits().get(lane["seat_pref"], 0)
        if lu > time.time():
            return None, f"{lane['seat_pref']} is resting until {time.strftime('%H:%M', time.localtime(lu))}", lu
        for key in ("five_hour", "weekly"):
            w = (pinned.get("usage") or {}).get(key) or {}
            if (w.get("pct") or 0) >= 100:
                return None, f"{lane['seat_pref']} has used all of its {key.replace('_', '-')} plan", w.get("resets_at")
        fam = divider.family(lane.get("model"))           # the model's own week, spent: wait for it (pinned, so no other seat)
        for m in (pinned.get("usage") or {}).get("scoped") or []:
            if fam and fam in str(m.get("label") or "").lower() and (m.get("pct") or 0) >= 100:
                return None, f"{lane['seat_pref']} has used all of its {m['label']} week", m.get("resets_at")
        return lane["seat_pref"], "pinned by the CEO", None
    ev = divider.evaluate(seats, cfg, exclude=exclude, limited_until=read_limits(),
                          kind="claude" if lane.get("resume_session") else None, model=lane.get("model"))
    return ev["pick"], ev["why"], ev.get("next_reset")


def transcript_on(seat: dict, sid: str) -> bool:
    """Whether a seat can see a session's transcript (its projects folder holds it), so it can resume it."""
    if seat.get("kind") != "claude" or not messaging.SESSION_ID.fullmatch(sid or ""):
        return False
    return any((Path(seat["config_dir"]) / "projects").glob(f"*/{sid}.jsonl"))


def _command(lane: dict, seat: dict, prompt: str, d: Path, cfg: dict) -> tuple[list[str], dict]:
    resume = lane.get("resume_session")
    if resume is not None and (not isinstance(resume, str) or not messaging.SESSION_ID.fullmatch(resume)):
        raise ValueError("A follow-up needs a session id")
    if resume and seat["kind"] not in ("claude", "copilot"):
        raise ValueError("Claude follow-ups require a Claude seat")
    if seat["kind"] == "copilot":
        cmd = copilot_command(lane, seat, prompt, d, cfg)
        env = {k: v for k, v in os.environ.items() if not k.startswith("CLAUDE")}   # never a Claude seat's settings
    elif seat["kind"] == "codex":
        # The gpt wrapper around Codex when it is installed; otherwise the Codex CLI itself, with the same sandbox.
        local = config.HOME / ".local" / "bin" / "gpt"
        gpt = shutil.which("gpt") or (str(local) if local.exists() else None)
        if gpt:
            cmd = [gpt, "-w", "-C", lane["workdir"], "--add-dir", str(d), prompt]
        else:
            codex = shutil.which("codex")
            if not codex:
                raise ValueError("The Codex seat needs the codex CLI on PATH to run a lane")
            cmd = [codex, "exec", "--skip-git-repo-check", "-C", lane["workdir"], "-s", "workspace-write",
                   "--add-dir", str(d), prompt]
        env = dict(os.environ)
    else:
        ld = cfg["lane_defaults"]
        warm = lane.get("warm_from") if lane.get("warm_from") and transcript_on(seat, lane["warm_from"]) else None
        if lane.get("resume_session"):
            # A follow-up: continue that session's own conversation with the CEO's message (a copy of it, --fork-session,
            # when the session is still open in its terminal).
            prompt = messaging.FOLLOWUP_PREFIX + (d / "brief.md").read_text()
            cmd = ["claude", "--resume", lane["resume_session"], *(["--fork-session"] if lane.get("fork") else []), "-p", prompt,
                   "--permission-mode", lane["permission_mode"], "--allowedTools", ld["allowed_tools"]]
        elif warm:
            # A warm hand-off: the same conversation, on the seat it moved to after a limit.
            prompt = (f"You were moved to the seat {seat['id']} because the seat you were on hit its usage limit. This is the same "
                      f"conversation: carry on from where you were. Keep your STATE file ({d / 'STATE.md'}) up to date, and write "
                      f"the REPORT ({d / 'REPORT.md'}) when you are done, as before.")
            cmd = ["claude", "--resume", warm, "-p", prompt, "--model", lane["model"], "--permission-mode", lane["permission_mode"],
                   "--allowedTools", ld["allowed_tools"], "--add-dir", str(d)]
        else:
            cmd = ["claude", "-p", prompt, "--model", lane["model"], "--permission-mode", lane["permission_mode"],
                   "--allowedTools", ld["allowed_tools"], "--add-dir", str(d)]
        if lane.get("allow_messages", True):
            # The CEO chose to be able to message this lane from the office: deliver instead of holding.
            cmd += ["--settings", json.dumps({"crossSessionInbound": "accept"})]
        for extra in ld.get("add_dirs") or []:
            cmd += ["--add-dir", os.path.expanduser(extra)]
        # Headless runs stop their background tasks 10 minutes after the last turn unless told not to.
        env = dict(os.environ, CLAUDE_CONFIG_DIR=seat["config_dir"], CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS="0")
        if seat["id"] == "claude":   # the main account keeps its .claude.json in $HOME, so it runs without the variable
            env.pop("CLAUDE_CONFIG_DIR")
    env.pop("DISPLAY", None)
    env.pop("WAYLAND_DISPLAY", None)
    return cmd, env


def copilot_command(lane: dict, seat: dict, prompt: str, d: Path, cfg: dict) -> list[str]:
    """A lane on the GitHub Copilot CLI: `copilot -p` with the seat's model and reasoning effort (Settings: config
    "copilot"). A new run gets its session id up front (--session-id), so the office can follow up on it later with
    `copilot --resume=<id> -p`. Every tool is allowed (a headless run cannot ask); files outside the working folder,
    the lane's own folder and lane_defaults.add_dirs only when the lane has full trust (bypassPermissions)."""
    exe = config.copilot_binary()
    if not exe:
        raise ValueError("The Copilot seat needs the copilot CLI on PATH to run a lane")
    st = config.copilot_settings(cfg)
    resume = lane.get("resume_session")
    if resume:
        head = [exe, f"--resume={resume}", "-p", messaging.FOLLOWUP_PREFIX + (d / "brief.md").read_text()]
    else:
        head = [exe, f"--session-id={lane['copilot_session']}" if lane.get("copilot_session") else None, "-p", prompt]
    cmd = [x for x in head if x] + ["--model", st["model"], "--reasoning-effort", st["effort"], "--no-color", "--allow-all-tools"]
    if lane.get("permission_mode") == "bypassPermissions":
        cmd.append("--allow-all-paths")
    else:
        cmd += ["--add-dir", str(d)]
        for extra in cfg["lane_defaults"].get("add_dirs") or []:
            cmd += ["--add-dir", os.path.expanduser(extra)]
    return cmd


WAKE = ".wake"                   # the office touches it the moment a seat can take a lane again


def wake_waiting() -> None:
    """Wake the lanes waiting for a seat (they check every 15 s instead of sleeping until their next guess)."""
    try:
        lanes_dir().mkdir(parents=True, exist_ok=True)
        (lanes_dir() / WAKE).touch()
    except OSError:
        pass


def woken_since(mark: float) -> bool:
    try:
        return (lanes_dir() / WAKE).stat().st_mtime >= mark - 0.05     # file times are coarser than time.time()
    except OSError:
        return False


def queue_position(lane_id: str) -> int:
    """This lane's place among those waiting for a seat, oldest first (0 = next)."""
    waiting = sorted((l for l in unfinished_lanes(("waiting",))), key=lambda l: l.get("created_at") or 0)
    return next((i for i, l in enumerate(waiting) if l["id"] == lane_id), 0)


def _sleep_or_wake(lane_id: str, delay: float, step: float = 15.0) -> None:
    """Wait up to `delay` for a seat; when the office says one is free, go at once, the oldest waiting lane first."""
    mark, waited = time.time(), 0.0
    while waited < delay:
        time.sleep(min(step, delay - waited))
        waited += step
        if woken_since(mark):
            time.sleep(min(60, 5 * queue_position(lane_id)))    # older lanes get the seat first
            return


OVERTIME_S = 300                 # how long past its deadline a lane may run before it is stopped


def wait_with_budget(proc, deadline: float | None) -> tuple[bytes | None, int, bool]:
    """The agent's output and exit code; with a deadline, stop it OVERTIME_S after it. (out, rc, over budget)."""
    if not deadline:
        out, _ = proc.communicate()
        return out, proc.returncode, False
    try:
        out, _ = proc.communicate(timeout=max(1.0, deadline + OVERTIME_S - time.time()))
        return out, proc.returncode, False
    except subprocess.TimeoutExpired:
        proc.terminate()
        try:
            out, _ = proc.communicate(timeout=20)
        except subprocess.TimeoutExpired:
            proc.kill()
            out, _ = proc.communicate()
        return out, proc.returncode, True


def _wait_until_seated(seat: dict, proc, timeout: float = 30.0) -> str | None:
    """Block until the new agent shows up as a live session on its seat (or exits, or the timeout passes).
    Returns its Claude session id when it can be read, so the CEO can follow up on it later."""
    t0 = time.time()
    sdir = Path(seat["config_dir"]) / "sessions"
    while time.time() - t0 < timeout and proc.poll() is None:
        if seat["kind"] == "copilot":                  # its id was given at launch (or it resumes a known one)
            return None
        if seat["kind"] == "codex":
            if time.time() - t0 > 8:
                return None
        else:
            try:
                mine = sdir / f"{proc.pid}.json"
                if mine.exists():
                    return json.loads(mine.read_text()).get("sessionId")
                if any(f.stat().st_mtime >= t0 - 1 for f in sdir.glob("*.json")) and time.time() - t0 > 12:
                    return None
            except (OSError, ValueError):
                pass
        time.sleep(1)
    return None


RESTART_MAX = 6     # save-and-restarts per lane: one that keeps outgrowing its context still ends one day


def request_restart(lane_id: str, context: int | None = None) -> None:
    """Lane health's "save and restart": the lane has been asked to write its STATE and end its turn. When that run
    ends cleanly, the runner starts it again fresh from STATE instead of calling it finished (see take_restart)."""
    d = lane_dir(lane_id)
    if not (d / "lane.json").is_file():
        raise ValueError("Unknown lane")
    tmp = d / "RESTART.tmp"
    tmp.write_text(json.dumps({"at": time.time(), "context": context}))
    os.replace(tmp, d / "RESTART")


def take_restart(d: Path, lane: dict) -> bool:
    """True once for a restart asked during the run that just ended (an older request is dropped), within RESTART_MAX."""
    p = d / "RESTART"
    try:
        at = float(json.loads(p.read_text()).get("at") or 0)
    except (OSError, ValueError, AttributeError, TypeError):
        return False
    with contextlib.suppress(OSError):
        p.unlink()
    started = float((lane.get("runs") or [{}])[-1].get("started_at") or 0)
    return at >= started and lane.get("restarts", 0) < RESTART_MAX


def run_lane(lane_id: str) -> int:
    """Supervise one lane until it reports, gets stopped, or fails three times."""
    cfg = config.load_config()
    lane = load_lane(lane_id)
    if not lane:
        print(f"no such lane {lane_id}", file=sys.stderr)
        return 2
    d = lane_dir(lane_id)
    fails = lane.get("fails", 0)
    while True:
        lane = load_lane(lane_id) or lane
        run_from = 0                                       # where this run's own log output starts (set when it starts)
        if (d / "REPORT.md").exists() and (d / "REPORT.md").stat().st_size:
            status_line = _first_line(d / "REPORT.md") or ""
            from .sessions import report_blocked
            lane["status"] = "blocked" if report_blocked(status_line) else "done"
            lane["finished_at"] = time.time()
            save_lane(lane)
            _log(lane_id, f"report written: {status_line}")
            if lane.get("chain") and not lane.get("chain_next"):   # run again after a resume: its next stage already started
                _next_stage(lane, cfg)
            return 0
        dl = lane.get("deadline")
        if dl and time.time() > dl + OVERTIME_S:          # its time ran out while it waited for a seat: never relaunched
            lane.update(status="stopped", stopped_reason="time budget", finished_at=time.time())
            save_lane(lane)
            _log(lane_id, f"stopped: over its time budget of {lane.get('max_minutes')} min (it was waiting for a seat)")
            return 0
        refused = policy_refuses(lane)                     # the policy as it is now, not as it was when it was hired
        if refused:
            (d / "REPORT.md").write_text(f"STATUS: BLOCKED - the lane policy refused it: {refused}\n")
            _log(lane_id, f"refused by the lane policy: {refused}")
            continue                                       # the top of the loop records it as blocked
        # Choosing a seat and starting the agent happen under one lock, and the lock is held until the new
        # session shows up on that seat, so two runners never both take the last free slot.
        proc, log, seat_id = None, None, None
        with office_lock("launch"):
            seat_id, why, wake = _choose_seat(lane)
            seat = None
            if seat_id:
                seats = {s["id"]: s for s in config.discover_claude_seats(cfg)}
                for other in (config.codex_seat_meta(cfg), config.copilot_seat_meta(cfg)):
                    if other:
                        seats[other["id"]] = other
                seat = seats.get(seat_id)
            if seat:
                if lane.get("max_minutes") and not lane.get("deadline"):   # the budget runs from its first start
                    lane["deadline"] = time.time() + lane["max_minutes"] * 60
                prompt = build_prompt(lane, seat_id, cfg)
                lane.update(status="running", seat=seat_id, waiting_reason=None, last_pick_reason=why)
                lane["runs"].append({"seat": seat_id, "started_at": time.time(), "why": why})
                save_lane(lane)
                _log(lane_id, f"start on {seat_id} ({why})")
                if seat["kind"] == "copilot":                # a new Copilot run gets its session id now; a follow-up keeps its own
                    lane["copilot_session"] = None if lane.get("resume_session") else str(uuid.uuid4())
                    lane["runs"][-1]["session_id"] = lane.get("resume_session") or lane["copilot_session"]
                    lane["last_session_id"] = lane["runs"][-1]["session_id"]
                    save_lane(lane)
                cmd, env = _command(lane, seat, prompt, d, cfg)
                if lane.pop("warm_from", None):              # a warm hand-off is used once; a later start is fresh
                    save_lane(lane)
                log = open(d / "lane.log", "ab")
                run_from = log.tell()                        # this run's own output starts here
                try:
                    proc = subprocess.Popen(cmd, cwd=lane["workdir"], env=env, stdin=subprocess.DEVNULL,
                                            stdout=subprocess.PIPE if seat["kind"] in ("codex", "copilot") or lane.get("resume_session") else log,
                                            stderr=log)
                    lane["pid"] = proc.pid
                    save_lane(lane)
                    sid = _wait_until_seated(seat, proc)
                    if sid:
                        lane["runs"][-1]["session_id"] = sid
                        lane["last_session_id"] = sid
                        if lane.get("fork"):                     # the fork is made: a retry carries on with it, not a new copy
                            lane.update(resume_session=sid, fork=False)
                        save_lane(lane)
                except OSError as e:
                    _log(lane_id, f"could not start: {e}")
        if not seat_id:
            lane["status"] = "waiting"
            lane["waiting_reason"] = why
            save_lane(lane)
            _log(lane_id, f"waiting for a seat: {why}")
            delay = max(60, min(1800, (wake or time.time() + 600) - time.time() + 60))
            if lane.get("deadline"):                       # wake in time to stop it at its time limit
                delay = max(5, min(delay, lane["deadline"] + OVERTIME_S - time.time() + 1))
            _sleep_or_wake(lane_id, delay)
            continue
        if not seat:
            _log(lane_id, f"seat {seat_id} vanished")
            time.sleep(60)
            continue
        try:
            if proc is None:
                raise OSError("the agent did not start")
            out, rc, over = wait_with_budget(proc, lane.get("deadline"))
            if over:                                       # past its time budget: stopped, its notes kept
                if out:
                    with open(d / "lane.log", "ab") as f:
                        f.write(out)
                lane = load_lane(lane_id) or lane
                lane.update(status="stopped", stopped_reason="time budget", finished_at=time.time())
                save_lane(lane)
                _log(lane_id, f"stopped: over its time budget of {lane.get('max_minutes')} min")
                return 0
        except OSError as e:
            rc, out = 127, None
            _log(lane_id, f"could not start: {e}")
        finally:
            if log:
                log.close()
        restart = rc == 0 and take_restart(d, lane)      # asked to save its notes and start fresh (lane health)
        if out:
            with open(d / "lane.log", "ab") as f:
                f.write(out)
            if not (d / "REPORT.md").exists() and rc == 0 and not restart:
                head = b"STATUS: DONE - replied\n\n" if lane.get("resume_session") else b"STATUS: DONE - see summary\n\n"
                (d / "REPORT.md").write_bytes(head + out)
        lane = load_lane(lane_id) or lane
        lane["runs"][-1].update(ended_at=time.time(), rc=rc)
        lane["pid"] = None
        save_lane(lane)
        _log(lane_id, f"exit rc={rc} on {seat_id}")
        tail = _log_tail(lane_id, since=run_from)
        if (d / "REPORT.md").exists() and (d / "REPORT.md").stat().st_size:
            continue  # top of loop records done/blocked
        if restart:                                        # its STATE is written: a fresh conversation picks it up
            lane["restarts"] = lane.get("restarts", 0) + 1
            lane["runs"][-1]["ended_by"] = "save and restart"
            lane.update(resume_session=None, fork=False)
            lane.pop("warm_from", None)
            save_lane(lane)
            _log(lane_id, "saved its notes for a fresh start (lane health); starting again from STATE")
            fails = 0
            continue
        if LIMIT_RE.search(tail):
            until = parse_reset(tail)
            mark_limited(seat_id, until)
            lane["runs"][-1]["ended_by"] = "limit"
            if lane.get("handoff") == "warm" and lane["runs"][-1].get("session_id"):   # the next seat picks up this conversation
                lane["warm_from"] = lane["runs"][-1]["session_id"]
            save_lane(lane)
            _log(lane_id, f"{seat_id} hit its limit; resting until {time.strftime('%H:%M', time.localtime(until))}")
            fails = 0
            continue
        if NET_RE.search(tail):
            _log(lane_id, "network trouble; retrying in 2 minutes (not counted as a failure)")
            time.sleep(120)
            continue
        if rc == 0:
            lane["status"] = "finished"
            lane["finished_at"] = time.time()
            save_lane(lane)
            _log(lane_id, "exited cleanly without a report")
            return 0
        fails += 1
        lane["fails"] = fails
        save_lane(lane)
        if fails >= 3:
            lane["status"] = "failed"
            save_lane(lane)
            _log(lane_id, "three failures in a row; giving up")
            return rc or 1
        time.sleep(90)
