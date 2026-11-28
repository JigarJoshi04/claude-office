// Lane health (web/ui/health.js): the context meter's levels, trend and markup.
import test from "node:test";
import assert from "node:assert/strict";
import { ctxLevel, ctxSlope, kTok, meterSpan, ctxChip, sparkline, HEALTH_TABS } from "../../web/ui/health.js";

test("levels follow amber and red, in thousands", () => {
  assert.equal(ctxLevel(0), null);
  assert.equal(ctxLevel(119_999), "ok");
  assert.equal(ctxLevel(120_000), "amber");
  assert.equal(ctxLevel(160_000), "red");
  assert.equal(ctxLevel(150_000, [100, 140]), "red");
});

test("the trend is the growth per step of a straight-line fit", () => {
  assert.equal(ctxSlope([100, 200]), null);                        // too few to say
  assert.equal(ctxSlope([1000, 2000, 3000, 4000]), 1000);
  assert.equal(ctxSlope([5000, 5000, 5000]), 0);
  assert.equal(ctxSlope([9000, 6000, 3000]), -3000);               // compacted
});

test("token sizes and the meter's span", () => {
  assert.deepEqual([kTok(null), kTok(172_400), kTok(1_250_000)], ["–", "172k", "1.3M"]);
  assert.equal(meterSpan(100_000), 200_000);                       // a quarter past red
  assert.equal(meterSpan(450_000), 450_000);
  assert.equal(meterSpan(0, [80, 100]), 125_000);
});

test("the chip says the level in words and an icon, not colour alone", () => {
  assert.equal(ctxChip({}), "");
  assert.equal(ctxChip({ context: { now: 0 } }), "");
  const red = ctxChip({ context: { now: 172_000, trend: [150_000, 160_000, 172_000], steps: 240, window: 1_000_000 } });
  assert.match(red, /lv-red/);
  assert.match(red, /<b>172k<\/b>/);
  assert.match(red, /Very high/);
  assert.match(red, /240 steps/);
  assert.match(red, /<svg/);
  const ok = ctxChip({ context: { now: 40_000, window: 200_000 } }, null, { compact: true });
  assert.match(ok, /lv-ok compact/);
  assert.doesNotMatch(ok, /<svg/);
});

test("the sparkline draws every point and the thresholds in range", () => {
  const svg = sparkline([100_000, 130_000, 150_000, 170_000]);
  assert.equal((svg.match(/polyline points="([^"]+)"/)[1].trim().split(" ")).length, 4);
  assert.match(svg, /class="amb"/);
  assert.match(svg, /class="red"/);
  assert.match(sparkline([5]), /empty/);
  assert.equal(HEALTH_TABS.length, 4);
});
