"""The next seven days of plan (office/forecast.py)."""
import unittest

from office.forecast import burn, capacity, runs_out_at, seat_capacity, WEEK


def seat(sid, pct, resets, status="working", enabled=True):
    return {"id": sid, "kind": "claude", "status": status, "divider": {"enabled": enabled}, "usage": {"weekly": {"pct": pct, "resets_at": resets}}}


class ForecastTests(unittest.TestCase):
    def test_run_dry_at_this_weeks_pace(self):
        now = 1_000_000.0
        start = now - 2 * 86400                                       # two days into the week, 40% used: 20% a day
        c = seat_capacity(seat("a", 40, start + WEEK), now, guard=90)
        self.assertAlmostEqual(c["out_at"], start + 2 * 86400 * 90 / 40)   # 4.5 days in
        self.assertFalse(c["out_now"])
        self.assertIsNone(seat_capacity(seat("b", 10, start + WEEK), now, 90)["out_at"])   # lasts the week
        self.assertEqual(seat_capacity(seat("c", 96, start + WEEK), now, 90)["out_at"], now)   # out already
        self.assertIsNone(seat_capacity({"id": "x", "kind": "codex"}, now))

    def test_dry_spells_only_when_every_seat_on_duty_is_out(self):
        now, start = 1_000_000.0, 1_000_000.0 - 2 * 86400
        a, b = seat("a", 40, start + WEEK), seat("b", 45, start + WEEK + 86400)
        cap = capacity([a, b], now, guard=90)
        lo = max(x["out_at"] for x in cap["seats"])
        self.assertEqual(cap["dry"], [[lo, start + WEEK]])               # from the last to run out to the first reset
        self.assertEqual(capacity([a, b, seat("c", 5, start + WEEK)], now, 90)["dry"], [])   # one seat lasts: never dry
        self.assertEqual(capacity([a, b, seat("c", 5, start + WEEK, enabled=False)], now, 90)["dry"], cap["dry"])   # holiday seats do not count


class UnknownSeatTests(unittest.TestCase):
    def test_no_dry_spell_while_a_seat_it_cannot_see_into_is_on_duty(self):
        from office import forecast
        now = 1_800_000_000.0
        out = {"id": "a", "kind": "claude", "status": "ok", "usage": {"weekly": {"pct": 90, "resets_at": now + 5 * 86400}}}
        self.assertTrue(forecast.capacity([out], now)["dry"])                          # alone: it runs dry
        codex = {"id": "x", "kind": "codex", "status": "ok", "usage": {}}
        blind = {"id": "b", "kind": "claude", "status": "ok", "usage": {}}
        self.assertEqual(forecast.capacity([out, codex], now)["dry"], [])
        self.assertEqual(forecast.capacity([out, blind], now)["dry"], [])
        self.assertTrue(forecast.capacity([out, dict(codex, status="offline")], now)["dry"])


class BurnTests(unittest.TestCase):
    """When a seat runs out at its recent pace (the last 6 hours for the week, the last hour for the 5-hour window)."""
    NOW = 1_800_000_000.0

    def usage(self, p5, pw, r5=3 * 3600, rw=3 * 86400):
        return {"five_hour": {"pct": p5, "resets_at": self.NOW + r5}, "weekly": {"pct": pw, "resets_at": self.NOW + rw}}

    def test_week_runs_out_before_its_reset_at_the_last_six_hours_pace(self):
        # 2% of the week an hour for the last 6 hours (and older readings that would say otherwise).
        rows = [[self.NOW - 7 * 3600, 0, 0]] + [[self.NOW - h * 3600, 10, 60 - 2 * h] for h in range(6, -1, -1)]
        fc = burn(rows, self.usage(10, 60), self.NOW)
        w = fc["weekly"]
        self.assertEqual((w["state"], w["per_hour"]), ("runs_out", 2.0))
        self.assertAlmostEqual(w["out_at"], self.NOW + 20 * 3600)
        self.assertAlmostEqual(w["margin_s"], 52 * 3600)
        self.assertEqual(runs_out_at(w), w["out_at"])
        self.assertEqual(fc["five_hour"]["state"], "flat")                # the 5-hour window did not move
        self.assertIsNone(runs_out_at(fc["five_hour"]))

    def test_lasts_flat_learning_and_a_reset_in_the_readings(self):
        slow = [[self.NOW - h * 3600, 10, 20 - 0.1 * h] for h in range(6, -1, -1)]
        self.assertEqual(burn(slow, self.usage(10, 20), self.NOW)["weekly"]["state"], "lasts")
        self.assertIsNone(runs_out_at(burn(slow, self.usage(10, 20), self.NOW)["weekly"]))
        self.assertEqual(burn([[self.NOW - 60, 10, 20], [self.NOW, 11, 21]], self.usage(11, 21), self.NOW)["weekly"]["state"], "learning")
        self.assertEqual(burn([], self.usage(1, 2), self.NOW), {"five_hour": {"state": "learning"}, "weekly": {"state": "learning"}})
        self.assertEqual(burn(slow, None, self.NOW)["weekly"]["state"], "learning")
        # The 5-hour window reset 20 minutes ago (95% -> 5%): only the readings since then count.
        rows = [[self.NOW - 50 * 60, 0, 30], [self.NOW - 30 * 60, 95, 30], [self.NOW - 20 * 60, 5, 30], [self.NOW, 25, 30]]
        f5 = burn(rows, self.usage(25, 30, r5=5 * 3600), self.NOW)["five_hour"]
        self.assertEqual((f5["state"], f5["per_hour"]), ("runs_out", 60.0))
        self.assertAlmostEqual(f5["out_at"], self.NOW + 75 * 60)
        self.assertIsNone(runs_out_at({"state": "paused", "out_at": 1}))
        self.assertIsNone(runs_out_at(None))
