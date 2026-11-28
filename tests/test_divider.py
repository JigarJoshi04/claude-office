"""Pure divider tests: no account discovery, credentials, or external services."""
import time
import unittest
from unittest.mock import patch

from office import divider


def seat(sid, lanes=0, pct=0, **overrides):
    return dict(dict(id=sid, kind="claude", lanes=lanes, health={"state": "ok"},
                     usage={"five_hour": {"pct": pct}, "weekly": {"pct": 0}}), **overrides)


class DividerTests(unittest.TestCase):
    def cfg(self, ids=("a", "b"), **body):
        return divider.validate(body, list(ids))

    def test_validate_clamps_and_drops_unknown_keys(self):
        with patch.object(divider.time, "time", return_value=1234):
            cfg = self.cfg(mode="junk", global_max_lanes=100, five_hour_guard=-1,
                           weekly_guard=101, unknown="drop", seats={
                               "a": {"enabled": False, "weight": -1, "max_lanes": 99,
                                     "note": "x" * 300, "secret": "drop"},
                               "b": {"weight": 101, "max_lanes": -1}, "unknown": {}})
        self.assertEqual(set(cfg), set(divider.DEFAULTS))
        self.assertEqual(cfg["mode"], "headroom")
        self.assertEqual(cfg["global_max_lanes"], 32)
        self.assertEqual(cfg["five_hour_guard"], 10)
        self.assertEqual(cfg["weekly_guard"], 100)
        self.assertEqual(cfg["updated_at"], 1234)
        self.assertEqual(set(cfg["seats"]), {"a", "b"})
        self.assertEqual(cfg["seats"]["a"], {
            "enabled": False, "weight": 0, "max_lanes": 16, "note": "x" * 200, "free_hours": None})
        self.assertEqual(cfg["seats"]["b"]["weight"], 100)
        self.assertEqual(cfg["seats"]["b"]["max_lanes"], 0)

    def test_validate_defaults_for_bad_numeric_values_and_null_seats(self):
        for junk in (None, "junk", [], {}):
            with self.subTest(junk=junk):
                cfg = self.cfg(global_max_lanes=junk, five_hour_guard=junk, weekly_guard=junk,
                               seats={"a": {"weight": junk, "max_lanes": junk}, "b": None})
                for key in ("global_max_lanes", "five_hour_guard", "weekly_guard"):
                    self.assertEqual(cfg[key], divider.DEFAULTS[key])
                self.assertEqual(cfg["seats"]["a"], divider.DEFAULT_SEAT)
                self.assertEqual(cfg["seats"]["b"], divider.DEFAULT_SEAT)
        self.assertEqual(self.cfg(seats=None)["seats"]["a"], divider.DEFAULT_SEAT)
        self.assertEqual(self.cfg(global_max_lanes=-1)["global_max_lanes"], 0)
        self.assertEqual(self.cfg(seats={"a": {"weight": "42"}})["seats"]["a"]["weight"], 42)

    def test_picks_seat_furthest_below_weighted_share(self):
        cfg = self.cfg(mode="fixed", seats={"a": {"weight": 75, "max_lanes": 4},
                                            "b": {"weight": 25, "max_lanes": 4}})
        ev = divider.evaluate([seat("a", 2), seat("b")], cfg)
        self.assertEqual(ev["pick"], "b")
        scores = {r["seat"]: r["score"] for r in ev["ranking"]}
        self.assertEqual(scores, {"a": .25, "b": .75})
        self.assertIn("b: target share 25%", ev["why"])
        self.assertEqual(divider.evaluate([seat("a"), seat("b", 1)], cfg)["pick"], "a")

    def test_each_blocker_prevents_assignment_and_explains_why(self):
        cases = [
            ({"enabled": False}, {}, {}, "benched"),
            ({"weight": 0}, {}, {}, "weight 0"),
            ({"max_lanes": 1}, {"lanes": 1}, {}, "at its cap"),
            ({"max_lanes": 0}, {}, {}, "at its cap"),
            ({}, {"usage": {"five_hour": {"pct": 90}}}, {}, "5-hour window at 90%"),
            ({}, {"usage": {"weekly": {"pct": 90}}}, {}, "weekly at 90%"),
            ({}, {"health": {"state": "login"}}, {}, "needs /login"),
            ({}, {}, {"exclude": ("a",)}, "excluded"),
            ({}, {}, {"kind": "codex"}, "not a codex seat"),
            ({}, {}, {"limited_until": {"a": 1001}}, "hit its limit, resting until"),
        ]
        for options, fields, kwargs, reason in cases:
            with self.subTest(reason=reason):
                cfg = self.cfg(ids=("a",), seats={"a": options})
                ev = divider.evaluate([seat("a", **fields)], cfg, now=1000, **kwargs)
                self.assertIsNone(ev["pick"])
                self.assertFalse(ev["ranking"][0]["eligible"])
                self.assertIn(reason, ev["why"])
                self.assertTrue(ev["why"].startswith("No seat can take a lane:"))

    def test_global_cap_counts_all_kinds_and_disabled_seats(self):
        cfg = self.cfg(global_max_lanes=1, seats={"a": {"enabled": False}})
        ev = divider.evaluate([seat("a", 1, kind="codex"), seat("b")], cfg, kind="claude")
        self.assertIsNone(ev["pick"])
        self.assertIn("office at its lane cap (1/1)", ev["why"])
        self.assertIsNone(divider.evaluate([seat("a")], self.cfg(global_max_lanes=0))["pick"])

    def test_expired_limit_and_usage_below_guards_are_eligible(self):
        for until in (999, 1000):
            with self.subTest(until=until):
                ev = divider.evaluate([seat("a", pct=89, health={"state": "stale"})],
                                      self.cfg(ids=("a",)), now=1000, limited_until={"a": until})
                self.assertEqual(ev["pick"], "a")

    def test_kind_and_exclude_leave_the_correct_candidate(self):
        seats = [seat("a"), seat("b", kind="codex"), seat("c", kind="codex")]
        ev = divider.evaluate(seats, self.cfg(ids=("a", "b", "c")), kind="codex", exclude=("b",))
        self.assertEqual(ev["pick"], "c")

    def test_fixed_vs_headroom_changes_the_pick(self):
        seats = [seat("a", pct=80), seat("b", pct=0)]
        weights = {"a": {"weight": 75}, "b": {"weight": 25}}
        self.assertEqual(divider.evaluate(seats, self.cfg(mode="fixed", seats=weights))["pick"], "a")
        self.assertEqual(divider.evaluate(seats, self.cfg(mode="headroom", seats=weights))["pick"], "b")

    def test_empty_seats_and_missing_usage(self):
        ev = divider.evaluate([], self.cfg(ids=()))
        self.assertIsNone(ev["pick"])
        self.assertEqual(ev["ranking"], [])
        self.assertIn("No seat can take a lane", ev["why"])
        for usage in (None, {}, {"five_hour": None, "weekly": {"pct": None}}):
            with self.subTest(usage=usage):
                ev = divider.evaluate([seat("a", usage=usage, health=None)], self.cfg(ids=("a",)))
                self.assertEqual(ev["pick"], "a")
                self.assertEqual(ev["ranking"][0]["headroom"], .5)

    def test_headroom_uses_tightest_window_and_returns_next_reset(self):
        seats = [seat("a", usage={"five_hour": {"pct": 10, "resets_at": 2000},
                                  "weekly": {"pct": 70}}),
                 seat("b", usage={"five_hour": {"pct": 120, "resets_at": 1500}})]
        self.assertAlmostEqual(divider.headroom(seats[0]), .3)
        self.assertEqual(divider.headroom(seats[1]), 0)
        self.assertEqual(divider.evaluate(seats, self.cfg())["next_reset"], 1500)

    def test_suggest_sums_to_100_and_gives_benched_and_logged_out_zero(self):
        seats = [seat(sid) for sid in "abcde"]
        seats[-1]["health"] = {"state": "login"}
        cfg = self.cfg(ids=tuple("abcde"), seats={"d": {"enabled": False}})
        suggested = divider.suggest(seats, cfg)
        self.assertEqual(sum(suggested.values()), 100)
        self.assertEqual(suggested["d"], 0)
        self.assertEqual(suggested["e"], 0)
        self.assertEqual(sorted(suggested[s] for s in "abc"), [33, 33, 34])
        self.assertEqual(divider.suggest([], self.cfg(ids=())), {})
        self.assertEqual(divider.suggest([seat("a", pct=100)], self.cfg(ids=("a",))), {"a": 0})


if __name__ == "__main__":
    unittest.main()


class PaceModeTests(unittest.TestCase):
    """Divider v2: spend each seat's week evenly, keep seats free in chosen hours, mind a model's own weekly cap."""
    NOW = 1_800_000_000.0

    def seat(self, sid, pw, days_left, p5=10.0, scoped=()):
        return {"id": sid, "kind": "claude", "lanes": 0, "health": {"state": "ok"},
                "usage": {"five_hour": {"pct": p5, "resets_at": self.NOW + 3600},
                          "weekly": {"pct": pw, "resets_at": self.NOW + days_left * 86400}, "scoped": list(scoped)}}

    def cfg(self, mode="pace", **seats):
        c = divider.validate({"mode": mode, "seats": {k: dict({"weight": 50}, **v) for k, v in seats.items()}}, list(seats))
        return c

    def test_pace_is_plan_left_per_share_of_the_week_left(self):
        self.assertAlmostEqual(divider.pace(self.seat("a", 50, 3.5), self.NOW), 1.0)
        self.assertAlmostEqual(divider.pace(self.seat("a", 40, 1), self.NOW), 3.0)          # 60% left, a day to go: capped
        self.assertAlmostEqual(divider.pace(self.seat("a", 80, 5), self.NOW), 0.28, places=2)
        self.assertIsNone(divider.pace({"id": "x", "usage": {}}, self.NOW))
        self.assertEqual(divider.pace(self.seat("a", 100, 2), self.NOW), 0.0)

    def test_pace_mode_sends_the_lane_to_the_seat_behind_its_week(self):
        seats = [self.seat("ahead", 70, 5), self.seat("behind", 50, 1.5)]
        headroom = divider.evaluate(seats, self.cfg("headroom", ahead={}, behind={}), now=self.NOW)
        paced = divider.evaluate(seats, self.cfg("pace", ahead={}, behind={}), now=self.NOW)
        self.assertEqual(paced["pick"], "behind")
        self.assertIn("behind its week", paced["why"])
        self.assertGreater(next(r["target"] for r in paced["ranking"] if r["seat"] == "behind"),
                           next(r["target"] for r in headroom["ranking"] if r["seat"] == "behind"))

    def test_free_hours_block_inside_them_and_wrap_past_midnight(self):
        lt = time.localtime(self.NOW)
        h = lt.tm_hour
        inside = [h, (h + 2) % 24 or 24]
        outside = [(h + 2) % 24, (h + 4) % 24 or 24]
        self.assertIsNotNone(divider.kept_free(inside, self.NOW))
        self.assertIsNone(divider.kept_free(outside, self.NOW))
        self.assertIsNotNone(divider.kept_free([0, 24], self.NOW))
        self.assertIsNotNone(divider.kept_free([(h - 1) % 24, (h + 1) % 24 or 24], self.NOW))   # wraps when h is 0
        ev = divider.evaluate([self.seat("a", 10, 3)], self.cfg(a={"free_hours": inside}), now=self.NOW)
        self.assertIsNone(ev["pick"])
        self.assertTrue(any("kept free for you until" in b for b in ev["ranking"][0]["blockers"]))

    def test_free_hours_are_checked(self):
        for bad in ([9], [9, 9], [25, 3], ["9", "18"], [True, 18], "9-18", [0, 0]):
            self.assertIsNone(divider._hours(bad), bad)
        self.assertEqual(divider._hours([22, 6]), [22, 6])
        self.assertEqual(divider._hours([0, 24]), [0, 24])

    def test_a_model_whose_week_is_spent_keeps_the_lane_off_that_seat(self):
        seats = [self.seat("a", 20, 3, scoped=[{"label": "Opus", "pct": 96.0}]), self.seat("b", 60, 3)]
        cfg = self.cfg("headroom", a={}, b={})
        self.assertEqual(divider.evaluate(seats, cfg, now=self.NOW)["pick"], "a")
        ev = divider.evaluate(seats, cfg, now=self.NOW, model="claude-opus-5-5")
        self.assertEqual(ev["pick"], "b")
        self.assertIn("its Opus week at 96%", next(r for r in ev["ranking"] if r["seat"] == "a")["blockers"])
        self.assertEqual(divider.evaluate(seats, cfg, now=self.NOW, model="sonnet")["pick"], "a")


class RoomPerDayTests(unittest.TestCase):
    """Headroom mode: the most week left per day until the week resets goes first, fresh 5-hour windows before warm ones."""
    NOW = 1_800_000_000.0
    KEYS = {"seat", "kind", "eligible", "blockers", "share", "target", "pace", "headroom", "lanes", "max_lanes", "score"}

    def seat(self, sid, pw, days_left, p5=10.0, lanes=0, **kw):
        return dict({"id": sid, "kind": "claude", "lanes": lanes, "health": {"state": "ok"},
                     "usage": {"five_hour": {"pct": p5, "resets_at": self.NOW + 3600},
                               "weekly": {"pct": pw, "resets_at": self.NOW + days_left * 86400}, "scoped": []}}, **kw)

    def cfg(self, *ids, **body):
        return divider.validate(dict({"mode": "headroom", "global_max_lanes": 20,
                                      "seats": {i: {"weight": 12, "max_lanes": 3} for i in ids}}, **body), list(ids))

    def test_room_is_week_left_per_day_to_the_reset(self):
        r = divider.room(self.seat("a", 5, 4.2), self.NOW)
        self.assertAlmostEqual(r["per_day"], 95 / 4.2)
        self.assertEqual((r["left_pct"], round(r["days"], 1)), (95, 4.2))
        self.assertAlmostEqual(divider.room(self.seat("a", 50, 0.01), self.NOW)["per_day"], 200.0)   # never under six hours
        self.assertEqual(divider.room(self.seat("a", 50, -1), self.NOW)["days"], 0.0)
        self.assertEqual(divider.room(self.seat("a", 100, 2), self.NOW)["per_day"], 0.0)
        fresh = {"id": "a", "usage": {"weekly": {"pct": 0.0, "resets_at": None, "reset_since_read": True}}}
        self.assertAlmostEqual(divider.room(fresh, self.NOW)["per_day"], 100 / 7)
        self.assertIsNone(divider.room({"id": "a", "usage": {"weekly": {"pct": 30}}}, self.NOW))
        self.assertIsNone(divider.room({"id": "a", "usage": None}, self.NOW))
        self.assertIsNone(divider.room({"id": "a", "usage": {"weekly": {"pct": True, "resets_at": self.NOW}}}, self.NOW))

    def test_words(self):
        self.assertEqual(divider.room_words(divider.room(self.seat("a", 5, 4.2), self.NOW)),
                         "95% of the week left, 4.2 days to reset (about 23% a day)")
        self.assertIn("18 hours to reset", divider.room_words(divider.room(self.seat("a", 40, 0.75), self.NOW)))
        self.assertIn("under an hour to reset", divider.room_words(divider.room(self.seat("a", 40, 0.01), self.NOW)))
        self.assertIn("1 hour to reset", divider.room_words(divider.room(self.seat("a", 40, 1.2 / 24), self.NOW)))
        self.assertIn("1 day to reset", divider.room_words(divider.room(self.seat("a", 40, 1.0), self.NOW)))
        self.assertIn("3 days to reset", divider.room_words(divider.room(self.seat("a", 40, 3.0), self.NOW)))
        self.assertIn("no weekly reading yet", divider.room_words(None))
        self.assertIn("billed per AI credit", divider.room_words(None, kind="copilot"))
        self.assertIn("5-hour window is at 82%", divider.room_words(divider.room(self.seat("a", 5, 4), self.NOW), 82))

    def test_the_seat_with_most_room_per_day_goes_first_whatever_the_list_order(self):
        # The first seats in the list have the most left but the longest to go: they used to fill first.
        seats = [self.seat("a", 20, 6.5), self.seat("b", 10, 5.0), self.seat("c", 40, 1.5), self.seat("d", 95, 3)]
        ev = divider.evaluate(seats, self.cfg("a", "b", "c", "d"), now=self.NOW)
        self.assertEqual([r["seat"] for r in ev["ranking"]][:3], ["c", "b", "a"])   # 40, 18, 12.3 a day
        self.assertEqual(ev["pick"], "c")
        self.assertTrue(ev["why"].startswith("c: 60% of the week left, 1.5 days to reset (about 40% a day)"), ev["why"])
        d = next(r for r in ev["ranking"] if r["seat"] == "d")
        self.assertFalse(d["eligible"])
        self.assertIn("weekly at 95%", d["blockers"])
        for r in ev["ranking"]:
            self.assertTrue(self.KEYS <= set(r), r)                      # the keys a caller already reads stay
            self.assertTrue(r["reason"])
        c = ev["ranking"][0]
        self.assertEqual((c["room_per_day"], c["week_left_pct"], c["days_to_reset"], c["score"]), (40.0, 60.0, 1.5, 40.0))

    def test_a_warm_five_hour_window_goes_after_the_fresh_ones(self):
        seats = [self.seat("hot", 5, 2, p5=75), self.seat("cool", 50, 5, p5=20), self.seat("edge", 60, 5, p5=70)]
        ev = divider.evaluate(seats, self.cfg("hot", "cool", "edge"), now=self.NOW)
        self.assertEqual([r["seat"] for r in ev["ranking"]], ["cool", "edge", "hot"])   # 70% is still fresh
        hot = ev["ranking"][-1]
        self.assertTrue(hot["eligible"] and hot["five_hour_warm"])
        self.assertIn("goes after the fresher seats", hot["reason"])
        ev = divider.evaluate([seats[0]], self.cfg("hot"), now=self.NOW)
        self.assertEqual(ev["pick"], "hot")                              # a warm seat still takes work when it is the only one

    def test_a_week_this_cannot_see_counts_as_an_even_week_and_per_use_billing_goes_last(self):
        blind = {"id": "x", "kind": "codex", "lanes": 0, "health": {"state": "ok"}, "usage": None}
        paid = {"id": "p", "kind": "copilot", "lanes": 0, "health": {"state": "ok"}, "usage": None}
        seats = [paid, blind, self.seat("low", 70, 6), self.seat("high", 20, 3)]     # 5 and 26.7 a day
        ev = divider.evaluate(seats, self.cfg("p", "x", "low", "high"), now=self.NOW)
        self.assertEqual([r["seat"] for r in ev["ranking"]], ["high", "x", "low", "p"])
        x = ev["ranking"][1]
        self.assertIsNone(x["room_per_day"])
        self.assertEqual(x["score"], 14.29)
        self.assertIn("no weekly reading yet, counted as an even week (about 14% a day)", x["reason"])
        self.assertIn("billed per AI credit", ev["ranking"][-1]["reason"])
        ev = divider.evaluate([paid], self.cfg("p"), now=self.NOW)
        self.assertEqual(ev["pick"], "p")                                # still picked when it is the only seat

    def test_every_blocker_still_holds(self):
        seats = [self.seat("cap", 5, 4, lanes=3), self.seat("five", 5, 4, p5=93), self.seat("week", 91, 4),
                 self.seat("login", 5, 4, health={"state": "login"}), self.seat("bench", 5, 4),
                 self.seat("opus", 5, 4), self.seat("ok", 80, 6)]
        seats[5]["usage"]["scoped"] = [{"label": "Opus", "pct": 95.0}]
        cfg = self.cfg(*[s["id"] for s in seats])
        cfg["seats"]["bench"]["enabled"] = False
        ev = divider.evaluate(seats, cfg, now=self.NOW, model="opus", kind="claude")
        self.assertEqual(ev["pick"], "ok")
        why = {r["seat"]: " ".join(r["blockers"]) for r in ev["ranking"]}
        self.assertIn("at its cap (3/3 lanes)", why["cap"])
        self.assertIn("5-hour window at 93%", why["five"])
        self.assertIn("weekly at 91%", why["week"])
        self.assertIn("needs /login", why["login"])
        self.assertIn("benched", why["bench"])
        self.assertIn("its Opus week at 95%", why["opus"])
        cfg["global_max_lanes"] = 3
        ev = divider.evaluate(seats, cfg, now=self.NOW)
        self.assertIsNone(ev["pick"])
        self.assertIn("office at its lane cap (3/3)", ev["why"])

    def test_the_weighted_share_decides_between_equal_room(self):
        seats = [self.seat("light", 40, 3), self.seat("heavy", 40, 3)]
        cfg = self.cfg("light", "heavy")
        cfg["seats"]["heavy"]["weight"] = 60
        self.assertEqual(divider.evaluate(seats, cfg, now=self.NOW)["pick"], "heavy")
        seats[0]["usage"]["weekly"]["pct"] = 39                          # a point more room wins over the weight
        self.assertEqual(divider.evaluate(seats, cfg, now=self.NOW)["pick"], "light")

    def test_fixed_and_pace_modes_are_unchanged(self):
        seats = [self.seat("a", 10, 6, lanes=1), self.seat("b", 60, 1.5)]
        fixed = divider.evaluate(seats, self.cfg("a", "b", mode="fixed"), now=self.NOW)
        self.assertEqual(fixed["pick"], "b")
        self.assertIn("target share", fixed["why"])
        self.assertEqual(fixed["ranking"][0]["score"], 1.0)              # still the lane deficit there
