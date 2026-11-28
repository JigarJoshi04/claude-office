"""When seats run out. Two projections, both straight lines that say where today's habits lead, not what will happen:

- burn(): a seat's burn rate from its recent readings (the last 6 hours for the week, the last hour for the 5-hour
  window, only since the window last reset) and when each window reaches 100% at that rate. "runs_out" when that is
  before the window resets, "lasts" when the reset comes first. This is what the seat page, the briefing's pace card
  and /api/public show ("runs out Thu 14:00 at this pace").
- capacity(): the next seven days of plan: for every Claude seat, when its weekly plan resets and, at this week's
  pace so far (the week's use spread over the time gone, the same as Par for the week), when it runs dry before
  that; and the stretches when no seat on duty could take work.
"""
from __future__ import annotations

WEEK = 7 * 86400
HORIZON = 7 * 86400
BURN_WINDOWS = {"five_hour": 3600, "weekly": 6 * 3600}   # how far back the burn rate looks
MIN_SPAN = 480                                           # readings must span 8 minutes before a rate means anything


def burn(rows: list, usage: dict | None, now: float, windows: dict | None = None) -> dict:
    """{five_hour, weekly}: {state, per_hour, out_at, margin_s} for one seat from its readings [[ts, p5, pw], ...].
    state: "learning" (too few readings), "flat" (not burning), "runs_out" (reaches 100% before the reset at this
    rate) or "lasts"; per_hour in % of the window an hour; out_at when it reaches 100% (epoch)."""
    windows = windows or BURN_WINDOWS
    out = {}
    for i, key in enumerate(("five_hour", "weekly"), start=1):
        w = (usage or {}).get(key) or {}
        pct, resets = w.get("pct"), w.get("resets_at")
        pts = [(r[0], r[i]) for r in rows or [] if len(r) > i and isinstance(r[i], (int, float))
               and r[0] >= now - windows[key]]
        # Only the readings since the last reset count: a drop means the window started again.
        for j in range(len(pts) - 1, 0, -1):
            if pts[j][1] < pts[j - 1][1] - 2:
                pts = pts[j:]
                break
        if pct is None or len(pts) < 2 or pts[-1][0] - pts[0][0] < MIN_SPAN:
            out[key] = {"state": "learning"}
            continue
        rate = (pts[-1][1] - pts[0][1]) / (pts[-1][0] - pts[0][0])   # % per second
        if rate <= 0:
            out[key] = {"state": "flat", "per_hour": 0.0}
            continue
        eta = now + max(0.0, 100 - pct) / rate
        state = "runs_out" if (resets and eta < resets) or (not resets) else "lasts"
        out[key] = {"state": state, "per_hour": round(rate * 3600, 1), "out_at": eta,
                    "margin_s": (resets - eta) if resets else None}
    return out


def runs_out_at(fc: dict | None) -> float | None:
    """When a window reaches 100% at the seat's pace, only when that comes before its reset and the seat is burning
    now; None when it lasts, is idle (flat, or paused between lanes) or the pace is still being learned."""
    return fc.get("out_at") if isinstance(fc, dict) and fc.get("state") == "runs_out" else None


def seat_capacity(s: dict, now: float, guard: float = 95.0) -> dict | None:
    """{seat, resets_at, out_at, out_now, benched} for one Claude seat, or None without a weekly reading."""
    wk = (s.get("usage") or {}).get("weekly") or {}
    pct, resets = wk.get("pct"), wk.get("resets_at")
    if s.get("kind") != "claude" or not isinstance(pct, (int, float)) or not isinstance(resets, (int, float)):
        return None
    benched = not (s.get("divider") or {}).get("enabled", True) or s.get("status") in ("benched", "offline")
    out_now = pct >= guard or (s.get("status") == "limited" and pct >= 99)
    out_at = None
    if not out_now and pct > 0:
        starts = resets - WEEK
        gone = max(1.0, now - starts)
        t = starts + gone * guard / pct            # when the straight line from the week's start reaches the guard
        if now < t < resets:
            out_at = t
    return {"seat": s["id"], "resets_at": resets, "out_at": now if out_now else out_at, "out_now": out_now, "benched": benched, "pct": pct}


def dry_spells(caps: list[dict], now: float, horizon: float = HORIZON) -> list[list[float]]:
    """[from, to] stretches within the horizon when every on-duty seat is out (from its run-out to its reset)."""
    duty = [c for c in caps if not c["benched"]]
    if not duty:
        return []
    out = []
    for c in duty:
        if c["out_at"] is None:
            return []                                   # a seat that lasts the week: never dry before its reset
    lo = max(c["out_at"] for c in duty)                 # the last seat to run out
    hi = min(c["resets_at"] for c in duty)              # the first seat to get its week back
    if lo < hi and lo < now + horizon:
        out.append([max(lo, now), min(hi, now + horizon)])
    return out


def capacity(seats: list[dict], now: float, guard: float = 95.0) -> dict:
    caps = [c for c in (seat_capacity(s, now, guard) for s in seats) if c]
    # A seat on duty that this cannot see into (Codex, or Claude with no weekly reading) might take the work: no
    # stretch is called dry while one is there.
    unknown = any((s.get("divider") or {}).get("enabled", True) and s.get("status") not in ("benched", "offline")
                  and (s.get("kind") != "claude" or not any(c["seat"] == s["id"] for c in caps)) for s in seats)
    return {"now": now, "horizon": HORIZON, "seats": caps, "dry": [] if unknown else dry_spells(caps, now)}
