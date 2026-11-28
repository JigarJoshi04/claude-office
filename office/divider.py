"""The load divider: how the CEO splits new work across seats, and the rule that picks the next seat.

A seat gets the next lane when it is on duty, healthy, under its lane cap, below the usage guards and outside the
hours it is kept free. Among those, "headroom" mode (the default) picks the seat with the most of its week left per
day until that week resets: 95% left with 4 days to go (about 24% a day) beats 40% left with 3 days to go (13% a
day), so seats spend their weeks evenly instead of the first ones in the list hitting the wall while the rest sit
idle. A seat past 70% of its 5-hour window is picked after every seat with a fresher window. "fixed" mode picks the
seat furthest below its target share of the running lanes; "pace" mode scales that share by how far the seat's week
is from being spent evenly. A lane that names its model is also kept off a seat whose week for that model (Opus,
say) is past the weekly guard.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from . import config

DEFAULT_SEAT = {"enabled": True, "weight": 25, "max_lanes": 2, "note": "", "free_hours": None}   # [from, to] local hours
# A seat that bills per use starts small: the Copilot seat's AI credits past the included ones are paid overage.
KIND_DEFAULTS = {"copilot": {"weight": 10, "max_lanes": 1}}
WEEK = 7 * 86400
DAY = 86400
FIVE_HOUR_WARM = 70             # past this % of its 5-hour window a seat is picked after the seats with fresh windows
MIN_DAYS = 0.25                 # room per day never divides by less than six hours
EVEN_DAY = 100.0 / 7            # a week this cannot see into counts as spent evenly: a seventh of it a day
FAMILIES = ("opus", "sonnet", "haiku", "fable")
DEFAULTS = {
    "mode": "headroom",          # "headroom" = most week left per day to its reset; "fixed" = honour weights; "pace" = x week pace
    "global_max_lanes": 4,
    "five_hour_guard": 90,       # no new lane on a seat at or above this % of its 5-hour window
    "weekly_guard": 90,          # ... or of its weekly allowance
    "seats": {},
    "updated_at": None,
}


def path() -> Path:
    return config.CONFIG_DIR / "divider.json"


def default_for(kind: str | None) -> dict:
    """A seat's divider entry before the CEO sets one: the same for every seat, smaller for one that bills per use."""
    return dict(DEFAULT_SEAT, **KIND_DEFAULTS.get(kind or "", {}))


def load(seat_ids: list[str], kinds: dict | None = None) -> dict:
    """The divider, with an entry for every seat in seat_ids (kinds: seat id -> kind, for its default entry)."""
    try:
        raw = json.loads(path().read_text())
    except (OSError, ValueError):
        raw = {}
    out = dict(DEFAULTS, **{k: v for k, v in raw.items() if k in DEFAULTS})
    seats = {}
    for sid in seat_ids:
        seats[sid] = dict(default_for((kinds or {}).get(sid)), **(raw.get("seats", {}).get(sid) or {}))
    out["seats"] = seats
    return out


def validate(body: dict, seat_ids: list[str]) -> dict:
    """Clamp everything a page can send into sane ranges; unknown keys and wrong shapes are dropped."""
    if not isinstance(body, dict):
        body = {}
    out = dict(DEFAULTS)
    mode = body.get("mode")
    out["mode"] = mode if mode in ("fixed", "headroom", "pace") else DEFAULTS["mode"]
    out["global_max_lanes"] = _clamp_int(body.get("global_max_lanes"), 0, 32, DEFAULTS["global_max_lanes"])
    out["five_hour_guard"] = _clamp_int(body.get("five_hour_guard"), 10, 100, DEFAULTS["five_hour_guard"])
    out["weekly_guard"] = _clamp_int(body.get("weekly_guard"), 10, 100, DEFAULTS["weekly_guard"])
    seats = {}
    given = body.get("seats") if isinstance(body.get("seats"), dict) else {}
    for sid in seat_ids:
        s = given.get(sid) if isinstance(given.get(sid), dict) else {}
        seats[sid] = {
            "enabled": bool(s.get("enabled", True)),
            "weight": _clamp_int(s.get("weight"), 0, 100, DEFAULT_SEAT["weight"]),
            "max_lanes": _clamp_int(s.get("max_lanes"), 0, 16, DEFAULT_SEAT["max_lanes"]),
            "note": str(s.get("note") or "")[:200],
            "free_hours": _hours(s.get("free_hours")),
        }
    out["seats"] = seats
    out["updated_at"] = time.time()
    return out


def save(cfg: dict) -> None:
    config.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    tmp = path().with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=2))
    tmp.replace(path())


def _clamp_int(v, lo, hi, default):
    if isinstance(v, bool):
        return default
    try:
        return max(lo, min(hi, int(v)))
    except (TypeError, ValueError, OverflowError):
        return default


def _hours(v) -> list[int] | None:
    """[from, to] whole local hours (0-24, from != to, wrapping past midnight when to < from), or None."""
    if not isinstance(v, (list, tuple)) or len(v) != 2 or any(isinstance(h, bool) or not isinstance(h, int) for h in v):
        return None
    a, b = v
    return [a, b] if 0 <= a <= 23 and 1 <= b <= 24 and a != b else None


def kept_free(hours, now: float) -> float | None:
    """When a seat's free hours end (epoch) if `now` is inside them, else None."""
    if not hours:
        return None
    a, b = hours
    lt = time.localtime(now)
    h = lt.tm_hour + lt.tm_min / 60
    inside = a <= h < b if a < b else (h >= a or h < b % 24)
    if not inside:
        return None
    end = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, b % 24, 0, 0, 0, 0, -1))
    return end if end > now else end + 86400


def pace(seat: dict, now: float) -> float | None:
    """The week's plan left per share of the week left: 1 is on pace to spend it evenly, 2 means twice the even rate
    would use it all before it resets, 0 is spent. None without a weekly reading."""
    w = (seat.get("usage") or {}).get("weekly") or {}
    pct, resets = w.get("pct"), w.get("resets_at")
    if not isinstance(pct, (int, float)) or not isinstance(resets, (int, float)):
        return None
    left_t = min(1.0, max(0.02, (resets - now) / WEEK))
    return max(0.0, min(3.0, (100.0 - pct) / 100.0 / left_t))


def family(model: str | None) -> str | None:
    m = (model or "").lower()
    return next((f for f in FAMILIES if f in m), None)


def headroom(seat: dict) -> float:
    """0..1: the smaller of what is left in the 5-hour window and the week. Unknown usage counts as half."""
    u = seat.get("usage") or {}
    left = []
    for key in ("five_hour", "weekly"):
        w = u.get(key)
        if w and w.get("pct") is not None:
            left.append(max(0.0, 100.0 - w["pct"]) / 100.0)
    return min(left) if left else 0.5


def _num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def room(seat: dict, now: float) -> dict | None:
    """What a seat's week has left per day until it resets: {per_day, left_pct, days} (per_day in % of the week a day),
    or None without a weekly reading. A week that reset since the last reading counts as a fresh week."""
    w = (seat.get("usage") or {}).get("weekly") or {}
    pct, resets = w.get("pct"), w.get("resets_at")
    if not _num(pct):
        return None
    if _num(resets):
        days = (resets - now) / DAY
    elif w.get("reset_since_read"):
        days = WEEK / DAY
    else:
        return None
    days = max(0.0, min(WEEK / DAY, days))
    left = max(0.0, min(100.0, 100.0 - pct))
    return {"per_day": left / max(MIN_DAYS, days), "left_pct": left, "days": days}


def room_view(seat: dict, now: float) -> dict | None:
    """room() rounded for the page, with its words: {per_day, left_pct, days, words}, or None without a reading."""
    r = room(seat, now)
    if r is None:
        return None
    return {"per_day": round(r["per_day"], 1), "left_pct": round(r["left_pct"], 1), "days": round(r["days"], 2),
            "words": room_words(r)}


def days_words(days: float) -> str:
    """4.2 days, 1 day, 18 hours: how long until a week resets."""
    if days * 24 < 1:
        return "under an hour"
    if days < 1:
        h = round(days * 24)
        return f"{h} hour{'' if h == 1 else 's'}"
    d = f"{days:.1f}".removesuffix(".0")
    return "1 day" if d == "1" else f"{d} days"


def room_words(r: dict | None, five_hour: float | None = None, kind: str | None = None) -> str:
    """One line on a seat's week in plain words: "95% of the week left, 4.2 days to reset (about 23% a day)"."""
    if kind == "copilot" and r is None:
        return "billed per AI credit, no weekly plan"
    if r is None:
        return f"no weekly reading yet, counted as an even week (about {EVEN_DAY:.0f}% a day)"
    out = (f"{r['left_pct']:.0f}% of the week left, {days_words(r['days'])} to reset "
           f"(about {r['per_day']:.0f}% a day)")
    if five_hour is not None and five_hour > FIVE_HOUR_WARM:
        out += f"; its 5-hour window is at {five_hour:.0f}%"
    return out


def _sort_room(r: dict | None, kind: str | None) -> float:
    """The room per day a seat ranks by: its own, an even week's when it has no reading, none when billed per use."""
    if r is not None:
        return r["per_day"]
    return -1.0 if kind == "copilot" else EVEN_DAY


def _pct(seat: dict, key: str) -> float | None:
    w = (seat.get("usage") or {}).get(key)
    return w.get("pct") if w else None


def evaluate(seats: list[dict], cfg: dict, kind: str | None = None, exclude: tuple = (),
             limited_until: dict | None = None, now: float | None = None, model: str | None = None) -> dict:
    """Rank every seat for the next lane. ``seats`` are snapshot seats (with usage, health, lanes count)."""
    now = now or time.time()
    limited_until = limited_until or {}
    by_room = cfg["mode"] == "headroom"            # the most week left per day to its reset goes first
    total_lanes = sum(s.get("lanes", 0) for s in seats)
    enabled_weight = sum(cfg["seats"].get(s["id"], DEFAULT_SEAT)["weight"] for s in seats
                         if cfg["seats"].get(s["id"], DEFAULT_SEAT)["enabled"]) or 1
    # In headroom mode each share is scaled by the plan left, then renormalised so the shares still sum to 1.
    scaled = {}
    for s in seats:
        sc = cfg["seats"].get(s["id"], DEFAULT_SEAT)
        w = sc["weight"] / enabled_weight if sc["enabled"] else 0.0
        if cfg["mode"] == "pace":                    # the week's pace, still within what the 5-hour window allows
            p5 = _pct(s, "five_hour")
            pc = pace(s, now)
            scaled[s["id"]] = w * (1.0 if pc is None else pc) * ((100.0 - p5) / 100.0 if p5 is not None else 1.0)
        else:
            scaled[s["id"]] = w * (headroom(s) if cfg["mode"] == "headroom" else 1.0)
    scaled_total = sum(scaled.values()) or 1.0
    rows, deficits = [], {}
    for s in seats:
        sc = cfg["seats"].get(s["id"], DEFAULT_SEAT)
        lanes = s.get("lanes", 0)
        share = sc["weight"] / enabled_weight if sc["enabled"] else 0.0
        blockers = []
        if kind and s.get("kind") != kind:
            blockers.append(f"not a {kind} seat")
        if s["id"] in exclude:
            blockers.append("excluded")
        if not sc["enabled"]:
            blockers.append("benched")
        elif sc["weight"] <= 0:
            blockers.append("weight 0")
        if (s.get("health") or {}).get("state") == "login":
            blockers.append("needs /login")
        if lanes >= sc["max_lanes"]:
            blockers.append(f"at its cap ({lanes}/{sc['max_lanes']} lanes)")
        p5, pw = _pct(s, "five_hour"), _pct(s, "weekly")
        if p5 is not None and p5 >= cfg["five_hour_guard"]:
            blockers.append(f"5-hour window at {p5:.0f}%")
        if pw is not None and pw >= cfg["weekly_guard"]:
            blockers.append(f"weekly at {pw:.0f}%")
        fam = family(model)
        for sc_lim in (s.get("usage") or {}).get("scoped") or []:     # the model's own weekly cap (Opus, say)
            if fam and fam in str(sc_lim.get("label") or "").lower() and (sc_lim.get("pct") or 0) >= cfg["weekly_guard"]:
                blockers.append(f"its {sc_lim['label']} week at {sc_lim['pct']:.0f}%")
        free = kept_free(sc.get("free_hours"), now)
        if free:
            blockers.append("kept free for you until " + time.strftime("%H:%M", time.localtime(free)))
        lu = limited_until.get(s["id"], 0)
        if lu > now:
            blockers.append("hit its limit, resting until " + time.strftime("%H:%M", time.localtime(lu)))
        hr = headroom(s)
        target = scaled[s["id"]] / scaled_total
        # Expected lanes at this share once one more lane runs, minus what it already runs.
        deficit = target * (total_lanes + 1) - lanes
        deficits[s["id"]] = deficit
        pc = pace(s, now)
        rm = room(s, now)
        warm = p5 is not None and p5 > FIVE_HOUR_WARM
        rows.append({"seat": s["id"], "kind": s.get("kind"), "eligible": not blockers, "blockers": blockers, "share": round(share, 3),
                     "target": round(target, 3), "pace": None if pc is None else round(pc, 2),
                     "headroom": round(hr, 3), "lanes": lanes, "max_lanes": sc["max_lanes"],
                     "score": round(_sort_room(rm, s.get("kind")), 2) if by_room else round(deficit, 4),
                     "room_per_day": None if rm is None else round(rm["per_day"], 2),
                     "week_left_pct": None if rm is None else round(rm["left_pct"], 1),
                     "days_to_reset": None if rm is None else round(rm["days"], 2),
                     "five_hour_pct": p5, "five_hour_warm": warm,
                     "reason": room_words(rm, p5, s.get("kind"))})
    if total_lanes >= cfg["global_max_lanes"]:
        for r in rows:
            if r["eligible"]:
                r["eligible"] = False
                r["blockers"].append(f"office at its lane cap ({total_lanes}/{cfg['global_max_lanes']})")
    if by_room:
        for r in rows:
            if r["eligible"] and r["five_hour_warm"]:
                r["reason"] += ", so it goes after the fresher seats"
        # Fresh 5-hour windows first, then most room a day (score; an unseen week as an even one, a seat billed per
        # use last); the weighted share decides between equals.
        ranked = sorted(rows, key=lambda r: (not r["eligible"], r["five_hour_warm"], -r["score"], -deficits[r["seat"]],
                                             r["lanes"]))
    else:
        ranked = sorted(rows, key=lambda r: (not r["eligible"], -r["score"], -r["headroom"], r["lanes"]))
    pick = ranked[0] if ranked and ranked[0]["eligible"] else None
    if pick and by_room:
        why = f"{pick['seat']}: {pick['reason']}; runs {pick['lanes']} of its {pick['max_lanes']} lanes"
    elif pick:
        left = "billed per AI credit" if pick.get("kind") == "copilot" else f"{pick['headroom'] * 100:.0f}% of its plan left"
        why = (f"{pick['seat']}: target share {pick['target'] * 100:.0f}%, runs {pick['lanes']} of "
               f"{total_lanes} lanes, {left}")
        if cfg["mode"] == "pace" and pick["pace"] is not None:
            why += ", " + pace_words(pick["pace"])
    else:
        why = "No seat can take a lane: " + "; ".join(f"{r['seat']} {', '.join(r['blockers'])}" for r in rows)
    resets = [w.get("resets_at") for s in seats for w in ((s.get("usage") or {}).get("five_hour") or {},)
              if w.get("resets_at")]
    return {"pick": pick["seat"] if pick else None, "why": why, "ranking": ranked,
            "next_reset": min(resets) if resets else None}


def pace_words(p: float) -> str:
    """How a seat's week stands, in words: "on pace", "1.6× behind its week", "ahead of its week"."""
    if p <= 0:
        return "its week spent"
    if 0.85 <= p <= 1.15:
        return "on pace for its week"
    return f"{p:.1f}× behind its week (use it or lose it)" if p > 1 else "ahead of its week"


def suggest(seats: list[dict], cfg: dict) -> dict:
    """Weights proportional to what each on-duty, healthy seat has left. Benched seats stay at zero."""
    raw = {}
    for s in seats:
        sc = cfg["seats"].get(s["id"], DEFAULT_SEAT)
        ok = sc["enabled"] and (s.get("health") or {}).get("state") != "login"
        raw[s["id"]] = headroom(s) if ok else 0.0
    total = sum(raw.values())
    if total <= 0:
        return {sid: 0 for sid in raw}
    weights = {sid: int(round(v / total * 100)) for sid, v in raw.items()}
    drift = 100 - sum(weights.values())
    if drift and weights:
        top = max(weights, key=lambda k: raw[k])
        weights[top] += drift
    return weights
