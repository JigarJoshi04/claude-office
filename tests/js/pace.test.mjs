// The briefing's pace card and the seat page's week line (web/ui/pace.js). Run with `node --test tests/js`.
// Epoch arithmetic only, with a fixed formatter: the same answers in every time zone.
import { test } from "node:test";
import assert from "node:assert/strict";
import { paceRows, paceVerdict, paceDetail, weekBurn, spanWords, whereWords } from "../../web/ui/pace.js";

const NOW = 1_800_000_000, H = 3600, D = 86400;
const fmt = (t) => `@${Math.round((t - NOW) / H)}h`;
const seat = (id, pw, days, weekly = {}, extra = {}) => ({
  id, kind: "claude", status: "working", divider: { enabled: true },
  usage: { weekly: { pct: pw, resets_at: NOW + days * D }, five_hour: { pct: 20, resets_at: NOW + H } },
  room: { per_day: (100 - pw) / Math.max(0.25, days), left_pct: 100 - pw, days },
  forecast: { weekly, five_hour: { state: "flat", per_hour: 0 } }, ...extra,
});

test("spanWords reads like a person would say it", () => {
  assert.equal(spanWords(59), "1 min");
  assert.equal(spanWords(45 * 60), "45 min");
  assert.equal(spanWords(H), "1 hour");
  assert.equal(spanWords(5 * H), "5 hours");
  assert.equal(spanWords(35 * H), "35 hours");
  assert.equal(spanWords(1.5 * D), "1.5 days");
  assert.equal(spanWords(4.2 * D), "4.2 days");
  assert.equal(spanWords(-5), "1 min");
  assert.equal(whereWords(1), "On pace");
  assert.equal(whereWords(12.4), "12% ahead of pace");
  assert.equal(whereWords(-8), "8% behind pace");
});

test("pace rows: most room per day first, whatever the list order", () => {
  const seats = [seat("a", 20, 6.5), seat("b", 10, 5), seat("c", 40, 1.5), seat("x", 5, 4, {}, { kind: "copilot" })];
  const { rows, hidden } = paceRows(seats, NOW);
  assert.deepEqual(rows.map(r => r.id), ["c", "b", "a"]);          // 40, 18, 12.3 a day; Copilot has no week
  assert.equal(hidden, 0);
  assert.equal(paceDetail(rows[0], NOW), "60% left · 1.5 days to reset");
  assert.equal(paceDetail(rows[1], NOW), "90% left · 5 days to reset");
});

test("a seat whose week runs out before its reset at its recent pace is red", () => {
  const walls = seat("w", 60, 3, { state: "runs_out", per_hour: 2, out_at: NOW + 20 * H });
  const lasts = seat("l", 10, 3, { state: "lasts", per_hour: 0.4, out_at: NOW + 9 * D });
  const spent = seat("s", 100, 1);
  const idle = seat("i", 30, 3, { state: "paused", per_hour: 3, out_at: NOW + 5 * H });
  const learning = seat("n", 30, 3, { state: "learning" });
  const { rows } = paceRows([walls, lasts, spent, idle, learning], NOW);
  const by = Object.fromEntries(rows.map(r => [r.id, r]));
  assert.equal(by.w.tone, "bad");
  assert.equal(paceVerdict(by.w, NOW, fmt), "Runs out @20h");
  assert.equal(by.l.tone, "");
  assert.equal(paceVerdict(by.l, NOW, fmt), "Lasts to its reset");
  assert.equal(by.s.tone, "bad");
  assert.equal(paceVerdict(by.s, NOW, fmt), "Spent until @24h");
  assert.equal(by.i.tone, "");                                       // stopped between lanes: no alarm
  assert.equal(paceVerdict(by.i, NOW, fmt), "Resting");
  assert.equal(paceVerdict(by.n, NOW, fmt), "Learning its pace");
  assert.equal(rows[rows.length - 1].id, "s");                       // nothing left a day goes last
});

test("benched seats and seats without a reading stay off the card", () => {
  const off = seat("off", 5, 4, {}, { divider: { enabled: false } });
  const blind = { id: "b", kind: "claude", status: "working", usage: {}, room: null };
  const { rows, hidden } = paceRows([off, blind, seat("ok", 50, 2)], NOW);
  assert.deepEqual(rows.map(r => r.id), ["ok"]);
  assert.equal(hidden, 1);
  assert.deepEqual(paceRows([], NOW), { rows: [], hidden: 0 });
  assert.deepEqual(paceRows(undefined, NOW), { rows: [], hidden: 0 });
});

test("a runs-out time past the reset is not red", () => {
  const late = seat("late", 60, 1, { state: "runs_out", per_hour: 1, out_at: NOW + 2 * D });   // a stale state
  assert.equal(paceRows([late], NOW).rows[0].tone, "");
});

test("the seat page's week line at the recent pace", () => {
  const walls = seat("w", 60, 3, { state: "runs_out", per_hour: 2, out_at: NOW + 20 * H });
  assert.deepEqual(weekBurn(walls, NOW, fmt), { tone: "bad", text: "Lately 2% of the week an hour: runs out @20h, 2.2 days before the reset." });
  const lasts = seat("l", 10, 3, { state: "lasts", per_hour: 0.4, out_at: NOW + 9 * D });
  assert.equal(weekBurn(lasts, NOW, fmt).tone, "good");
  assert.match(weekBurn(lasts, NOW, fmt).text, /^Lately 0.4% of the week an hour: lasts until the reset\.$/);
  assert.equal(weekBurn(seat("f", 10, 3, { state: "flat", per_hour: 0 }), NOW, fmt), null);    // idle: the whole-week line instead
  assert.equal(weekBurn(seat("n", 10, 3, { state: "learning" }), NOW, fmt), null);
  assert.equal(weekBurn(seat("s", 100, 3, { state: "runs_out", per_hour: 2, out_at: NOW }), NOW, fmt), null);
  assert.equal(weekBurn({ id: "z" }, NOW, fmt), null);
});
