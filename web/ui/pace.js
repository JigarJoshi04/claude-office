// Pace: how much of each seat's week is left per day until it resets (divider.py room, the order new lanes go in), and
// when a seat runs out at its recent pace (forecast.py burn: the last 6 hours for the week, the last hour for the
// 5-hour window). Pure functions over snapshot seats; panels.js draws them on the briefing's pace card and seat pages.

const H = 3600, D = 86400;

// "45 min", "5 hours", "1.5 days": a stretch of time in words.
export function spanWords(s) {
  s = Math.max(0, s || 0);
  if (s < H) return `${Math.max(1, Math.round(s / 60))} min`;
  if (s < 36 * H) { const h = Math.round(s / H); return `${h} hour${h === 1 ? "" : "s"}`; }
  const d = Math.round(s / D * 10) / 10;
  return `${d} day${d === 1 ? "" : "s"}`;
}

const benched = (s) => (s.divider && s.divider.enabled === false) || s.status === "benched";

// The pace card's rows: every seat on duty with a weekly reading, most room per day first.
// { rows: [{ id, perDay, leftPct, days, resetsAt, tone, state, outAt, perHour }], hidden: benched seats not shown }
// tone "bad" when the seat's week runs out before its reset at its recent pace (or is already spent).
export function paceRows(seats, now) {
  const rows = [];
  let hidden = 0;
  for (const s of seats || []) {
    const r = s.room, w = (s.usage || {}).weekly || {};
    if (!r || s.kind === "copilot") continue;
    if (benched(s)) { hidden++; continue; }
    const fc = (s.forecast || {}).weekly || {};
    const spent = r.left_pct <= 0 || (w.pct != null && w.pct >= 100);
    const walls = !spent && fc.state === "runs_out" && fc.out_at > now && (!w.resets_at || fc.out_at < w.resets_at);
    rows.push({
      id: s.id, perDay: r.per_day, leftPct: r.left_pct, days: r.days, resetsAt: w.resets_at || null,
      state: spent ? "spent" : walls ? "runs_out" : fc.state === "lasts" ? "lasts" : fc.state === "learning" || !fc.state ? "learning" : "idle",
      outAt: walls ? fc.out_at : null, perHour: fc.per_hour ?? null, tone: spent || walls ? "bad" : "",
    });
  }
  rows.sort((a, b) => b.perDay - a.perDay || a.id.localeCompare(b.id));
  return { rows, hidden };
}

// The right-hand words of a pace row: what happens to the week at the recent pace.
export function paceVerdict(row, now, fmt) {
  if (row.state === "spent") return row.resetsAt ? `Spent until ${fmt(row.resetsAt)}` : "Spent for the week";
  if (row.state === "runs_out") return `Runs out ${fmt(row.outAt)}`;
  if (row.state === "lasts") return "Lasts to its reset";
  if (row.state === "idle") return "Resting";
  return "Learning its pace";
}

// The middle words of a pace row: "93% left · 2.5 days to reset".
export function paceDetail(row, now) {
  const to = row.resetsAt ? spanWords(row.resetsAt - now) : row.days != null ? spanWords(row.days * D) : null;
  return `${Math.round(row.leftPct)}% left${to ? ` · ${to} to reset` : ""}`;
}

// A seat page's line on its week at the recent pace, or null when there is no recent pace to speak of (then the
// page keeps the whole-week projection). { tone, text }
export function weekBurn(seat, now, fmt) {
  const fc = (seat.forecast || {}).weekly || {}, w = (seat.usage || {}).weekly || {};
  if (w.pct == null || w.pct >= 100 || !fc.per_hour) return null;
  const rate = `Lately ${fc.per_hour}% of the week an hour`;
  if (fc.state === "runs_out" && fc.out_at > now) {
    const before = w.resets_at ? `, ${spanWords(w.resets_at - fc.out_at)} before the reset` : "";
    return { tone: "bad", text: `${rate}: runs out ${fmt(fc.out_at)}${before}.` };
  }
  if (fc.state === "lasts") return { tone: "good", text: `${rate}: lasts until the reset.` };
  return null;
}

// "On pace", "12% ahead of pace", "8% behind pace": weekPace's pace (personas.js) in words.
export const whereWords = (p) => Math.abs(p) < 3 ? "On pace" : `${Math.round(Math.abs(p))}% ${p > 0 ? "ahead of" : "behind"} pace`;
