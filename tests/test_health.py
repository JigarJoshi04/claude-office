"""Lane health (health.py): settings, workstream rules, $ per shipped item, helpers, the restart policy, the runner's
fresh start from STATE, and the live tracker's context and steps."""
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch

from office import config, health, lanes, sessions

REPO = Path(__file__).resolve().parent.parent
TODAY = date(2026, 3, 11)                      # a Wednesday: the week runs from Monday 9 March


def rec(project, usd_by_day=None, ship_by_day=None, tokens_by_day=None, helper=0, seat="claude2"):
    """A ledger session record as tokens.py keeps it ($ in micro-dollars, g = shipped per day)."""
    d = {day: [t, t * 9, t // 10] for day, t in (tokens_by_day or {}).items()}
    f = sum(v[0] for v in d.values()); c = sum(v[1] for v in d.values())
    return {"p": project, "s": seat, "f": f, "c": c, "d": d, "$": {k: int(v * 1e6) for k, v in (usd_by_day or {}).items()},
            "g": {k: list(v) + [0, 0] for k, v in (ship_by_day or {}).items()},
            "x": {next(iter(d)): [helper, 0, 0, 0]} if helper and d else {}}


RULES = [{"name": "Walks", "match": ["wt-app-walk-*"], "weekly_usd": 100},
         {"name": "Fixes", "match": ["wt-app-fix-*"], "weekly_usd": None},
         {"name": "App lanes", "match": ["wt-app-*"], "weekly_usd": None},
         {"name": "Desk", "match": ["app", "desk-*"], "weekly_usd": None}]


class SettingsTests(unittest.TestCase):
    def test_defaults_and_bounds(self):
        self.assertEqual(health.settings({}), health.DEFAULTS)
        self.assertEqual(health.settings({"health": {"amber_k": 100, "red_k": 140, "auto_restart": True}})["red_k"], 140)
        self.assertEqual(health.settings({"health": {"amber_k": "lots"}}), health.DEFAULTS)     # hand-edited: defaults
        for bad in ({"amber_k": 5}, {"red_k": 2000}, {"auto_restart": "yes"}, {"max_helpers": 0}, {"burn_usd": True},
                    {"amber_k": 150, "red_k": 120}, {"other": 1}, []):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                health.validate(bad)
        self.assertEqual(health.validate({"amber_k": 90, "red_k": 130, "burn_usd": 25.5}), {"amber_k": 90, "red_k": 130, "burn_usd": 25.5})

    def test_levels(self):
        s = health.settings({})
        self.assertEqual([health.level(v, s) for v in (None, 0, 80_000, 120_000, 159_999, 160_000)],
                         [None, None, "ok", "amber", "amber", "red"])

    def test_settings_page_round_trip(self):
        from office import settings
        self.assertEqual(settings.validate({"health": {"amber_k": 100, "red_k": 150}})["health"], {"amber_k": 100, "red_k": 150})
        with self.assertRaises(ValueError):
            settings.validate({"health": {"red_k": "high"}})


class WorkstreamTests(unittest.TestCase):
    def test_first_matching_rule_wins_and_the_rest_is_other(self):
        cases = {"wt-app-walk-3": "Walks", "wt-app-fix-12": "Fixes", "wt-app-search": "App lanes", "app": "Desk",
                 "DESK-notes": "Desk", "apps": "Other", None: "Other", "": "Other"}
        for project, want in cases.items():
            with self.subTest(project=project):
                self.assertEqual(health.workstream_of(project, RULES), want)

    def test_rules_file_is_read_leniently(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "workstreams.json"
            self.assertEqual(health.load_rules(p), [])                                   # no file: no rules
            p.write_text("{broken")
            self.assertEqual(health.load_rules(p), [])
            p.write_text(json.dumps({"workstreams": [{"name": "A", "match": "a-*", "weekly_usd": 50},
                                                     {"name": "", "match": ["x"]}, {"match": ["y"]}, "junk",
                                                     {"name": "B", "match": ["b", 3], "weekly_usd": -1}]}))
            self.assertEqual(health.load_rules(p), [{"name": "A", "match": ["a-*"], "weekly_usd": 50},
                                                    {"name": "B", "match": ["b"], "weekly_usd": None}])

    def test_the_repo_example_is_empty(self):
        self.assertEqual(json.loads((REPO / "docs" / "workstreams.example.json").read_text()), {"workstreams": []})

    def test_week_against_last_week_and_target(self):
        ledger = {"sessions": {
            "a": rec("wt-app-walk-1", {"2026-03-11": 30, "2026-03-09": 10, "2026-03-04": 50}, tokens_by_day={"2026-03-11": 1000}),
            "b": rec("wt-app-fix-2", {"2026-03-10": 8}, {"2026-03-10": [3, 1, 1, 1]}, {"2026-03-10": 500}),
            "c": rec("elsewhere", {"2026-03-11": 2}, tokens_by_day={"2026-03-11": 10}),
            "old": rec("wt-app-fix-9", {"2026-01-01": 99}, tokens_by_day={"2026-01-01": 10}),
        }}
        w = health.workstreams(ledger, 7, rules=RULES, today=TODAY)
        rows = {r["name"]: r for r in w["rows"]}
        self.assertEqual(w["week_from"], "2026-03-09")
        self.assertEqual((rows["Walks"]["usd"], rows["Walks"]["week_usd"], rows["Walks"]["last_week_usd"]), (40, 40, 50))   # 4 March is 8 days back
        self.assertEqual(rows["Walks"]["progress"], 0.4)
        self.assertIsNone(rows["Walks"]["usd_per_item"])                                    # nothing shipped
        self.assertEqual((rows["Fixes"]["items"], rows["Fixes"]["usd_per_item"]), (4, 2))   # 3 commits and 1 merged (the opened one is not counted)
        self.assertEqual(rows["Other"]["usd"], 2)
        self.assertAlmostEqual(sum(r["share"] for r in w["rows"]), 1, places=3)
        self.assertNotIn("old", json.dumps(w))


class ViewTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def helper_dir(self, sid, helpers):
        d = self.root / sid / "subagents"
        d.mkdir(parents=True)
        for i, (kind, model, edits) in enumerate(helpers):
            (d / f"agent-a{i}.meta.json").write_text(json.dumps({"agentType": kind, "model": model}))
            tool = "Edit" if edits else "Read"
            (d / f"agent-a{i}.jsonl").write_text(json.dumps({"type": "assistant", "message": {"model": model, "content": [
                {"type": "tool_use", "id": f"toolu_{i}", "name": tool, "input": {}}]}}, separators=(",", ":")) + "\n")
        return self.root / sid

    def test_sessions_costs_and_flags(self):
        now = datetime(2026, 3, 11, 12).timestamp()
        snap = {"seats": [{"id": "claude2", "label": "Two", "kind": "claude", "sessions": [
                    {"id": "lane1", "pid": 11, "name": "Fix the search", "state": "working", "talk": "direct", "cwd": "/w/wt-app-fix-1",
                     "context": {"now": 172_000, "trend": [150_000, 172_000], "steps": 240, "window": 200_000}},
                    {"id": "desk1", "pid": 12, "name": "Desk", "state": "working", "talk": "review",
                     "context": {"now": 60_000, "trend": [], "steps": 3, "window": 200_000}}]}],
                "lanes": [{"id": "L1", "pid": 11, "title": "Fix the search", "status": "running", "runs": [{"session_id": "lane1"}]},
                          {"id": "L2", "status": "done", "finished_at": now, "runs": [{"session_id": "rep"}]}]}
        many = [("general-purpose", "sonnet", True)] * 11 + [("Explore", "claude-opus-5-5", False), ("general-purpose", "opus", False),
                                                            ("general-purpose", "claude-opus-5-5", True)]
        ledger = {"sessions": {
            "lane1": rec("wt-app-fix-1", {"2026-03-11": 12}, {"2026-03-11": [2, 1, 1, 1]}, {"2026-03-11": 1000}, helper=5000),
            "burn": rec("wt-app-walk-4", {"2026-03-10": 80, "2026-03-11": 1}, tokens_by_day={"2026-03-10": 9000}),
            "rep": rec("wt-app-x", {"2026-03-11": 4}, tokens_by_day={"2026-03-11": 100}),
            "old": rec("app", {"2026-03-01": 500}, tokens_by_day={"2026-03-01": 100}),
        }}
        folders = {"lane1": self.helper_dir("lane1", many), "burn": self.helper_dir("burn", [])}
        v = health.view(snap, ledger, folders, health.Helpers(), {}, "2", rules=RULES, now=now, today=TODAY)
        rows = {r["id"]: r for r in v["sessions"]}
        self.assertEqual([r["id"] for r in v["sessions"]][:2], ["lane1", "desk1"])           # working first, then by $
        self.assertNotIn("old", rows)
        lane = rows["lane1"]
        self.assertEqual((lane["usd"], lane["shipped"]["items"], lane["usd_per_item"]), (12, 3, 4))
        self.assertEqual((lane["lane"], lane["workstream"], lane["context"]["level"]), ("L1", "Fixes", "red"))
        self.assertEqual(lane["restart"], {"talk": "direct", "lane": True})
        self.assertEqual(rows["desk1"]["restart"], {"talk": "review", "lane": False})
        self.assertEqual(rows["desk1"]["context"]["level"], "ok")
        h = lane["helpers"]
        self.assertEqual((h["count"], h["models"], h["big_reads"]), (14, {"Sonnet": 11, "Opus": 3}, 2))
        self.assertEqual(h["flags"], ["many", "big_reads"])
        self.assertAlmostEqual(lane["helper_share"], 5000 / (1000 + 9000))
        self.assertEqual(rows["rep"]["shipped"]["reports"], 1)                              # a lane's done report counts
        self.assertEqual([r["id"] for r in v["burned"]], ["burn"])                          # $81, nothing shipped
        self.assertEqual(v["top"][0]["id"], "burn")
        self.assertEqual(v["totals"]["usd"], 97)
        self.assertEqual(v["totals"]["items"], 4)

    def test_helpers_are_cached_until_the_folder_changes(self):
        h = health.Helpers()
        folder = self.helper_dir("s", [("Explore", "claude-opus-5-5", False)]) / "subagents"
        self.assertEqual(h.of(folder)["big_reads"], 1)
        with patch.object(health.json, "loads", side_effect=AssertionError("read again")):
            self.assertEqual(h.of(folder)["count"], 1)
        self.assertEqual(h.of(None)["count"], 0)
        self.assertEqual(h.of(self.root / "missing")["count"], 0)

    def test_session_folders_from_ledger_paths(self):
        files = {"/p/proj/abc.jsonl": [1], "/p/proj/abc/subagents/agent-x.jsonl": [1], "/p/other/def.jsonl": [1]}
        self.assertEqual(health.session_folders(files), {"abc": Path("/p/proj/abc"), "def": Path("/p/other/def")})


class TableTests(unittest.TestCase):
    def test_terminal_table(self):
        h = {"range": "2", "settings": health.DEFAULTS, "totals": {"usd": 1234.5, "items": 10, "usd_per_item": 123.45},
             "sessions": [{"id": "s1", "live": True, "name": "Fix the search", "seat_label": "Two", "usd": 12.0,
                           "context": {"now": 172_000, "steps": 240, "level": "red"}, "helpers": {"count": 3}},
                          {"id": "s2", "live": False, "name": "Old", "usd": 1.0}],
             "top": [{"id": "s3", "name": "Walk", "usd": 100.4, "shipped": {"items": 0}, "usd_per_item": None, "workstream": "Walks"}],
             "burned": [{"id": "s3", "name": "Walk", "usd": 100.4, "helpers": {"count": 49}}]}
        ws = {"days": 7, "configured": True, "rows": [{"name": "Walks", "usd": 1901.4, "share": 0.43, "usd_per_item": None,
                                                        "week_usd": 1600, "last_week_usd": 1100, "progress": 0.8}]}
        out = health.table(h, ws)
        self.assertIn("since yesterday · $1,234 at list price · 10 shipped · $123 per shipped item", out)
        self.assertRegex(out, r"172k\s+RED\s+240\s+Fix the search\s+Two\s+\$12\.00\s+3")
        self.assertNotIn("Old", out)                                        # finished sessions have no meter
        self.assertIn("shipped nothing", out)
        self.assertRegex(out, r"Walks\s+\$1,901\s+43%\s+–\s+\$1,600\s+\$1,100\s+80%")
        self.assertIn("nobody is working", health.table({"range": "today"}))


class RestartPolicyTests(unittest.TestCase):
    def seats(self, ctx=170_000, talk="direct", state="working"):
        return [{"id": "claude2", "kind": "claude", "sessions": [
            {"id": "s1", "pid": 7, "name": "Lane one", "state": state, "talk": talk, "context": {"now": ctx}}]}]

    def test_off_by_default_then_once_per_session(self):
        lanes_ = [{"id": "L", "pid": 7}]
        asked = []
        ask = lambda seat, x, lane: asked.append((x["id"], lane["id"])) or 170
        r = health.Restarter(None)
        self.assertEqual(r.auto(self.seats(), lanes_, {}, 1.0, ask), [])
        on = {"health": {"auto_restart": True}}
        out = r.auto(self.seats(), lanes_, on, 1.0, ask)
        self.assertEqual([(n, k) for _, n, k in out], [("Lane one", 170)])
        self.assertEqual(r.auto(self.seats(), lanes_, on, 2.0, ask), [])                    # asked once
        self.assertEqual(asked, [("s1", "L")])

    def test_only_red_working_lanes_that_take_messages(self):
        on = {"health": {"auto_restart": True}}
        lanes_ = [{"id": "L", "pid": 7}]
        ask = lambda *a: 1
        for seats, lane_list in ((self.seats(ctx=150_000), lanes_), (self.seats(talk="review"), lanes_),
                                 (self.seats(state="idle"), lanes_), (self.seats(), [])):
            with self.subTest(seats=seats[0]["sessions"][0], lanes=lane_list):
                self.assertEqual(health.Restarter(None).auto(seats, lane_list, on, 1.0, ask), [])

    def test_a_failed_delivery_is_tried_again(self):
        def boom(*a):
            raise OSError("socket gone")
        r = health.Restarter(None)
        on = {"health": {"auto_restart": True}}
        self.assertEqual(r.auto(self.seats(), [{"id": "L", "pid": 7}], on, 1.0, boom), [])
        self.assertIsNone(r.asked("s1"))

    def test_sent_survives_a_restart_of_the_office(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "health.json"
            health.Restarter(p).note("s1", time.time())
            self.assertIsNotNone(health.Restarter(p).asked("s1"))

    def test_message_text(self):
        t = health.text_for(171_600)
        self.assertIn("172k", t)
        self.assertIn("Write your STATE file now with what is done and what is next, then end your turn.", t)


class RestartMarkerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = patch.object(config, "DATA_DIR", Path(tmp.name))
        p.start()
        self.addCleanup(p.stop)
        self.d = lanes.lane_dir("0311-120000-probe")
        self.d.mkdir(parents=True)
        (self.d / "lane.json").write_text("{}")

    def test_a_marker_from_this_run_restarts_once(self):
        lane = {"runs": [{"started_at": time.time() - 5}]}
        lanes.request_restart("0311-120000-probe", 170_000)
        self.assertTrue(lanes.take_restart(self.d, lane))
        self.assertFalse((self.d / "RESTART").exists())
        self.assertFalse(lanes.take_restart(self.d, lane))

    def test_an_old_marker_or_too_many_restarts_does_not(self):
        lanes.request_restart("0311-120000-probe")
        self.assertFalse(lanes.take_restart(self.d, {"runs": [{"started_at": time.time() + 5}]}))
        lanes.request_restart("0311-120000-probe")
        self.assertFalse(lanes.take_restart(self.d, {"runs": [{"started_at": 0}], "restarts": lanes.RESTART_MAX}))
        with self.assertRaises(ValueError):
            lanes.request_restart("nope")


class AskRestartTests(unittest.TestCase):
    """Office._ask_restart and health_restart with a fake inbox: the message goes out, and an office lane gets its marker."""
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = patch.object(config, "DATA_DIR", Path(tmp.name))
        p.start()
        self.addCleanup(p.stop)
        lanes.lane_dir("0311-120000-probe").mkdir(parents=True)
        (lanes.lane_dir("0311-120000-probe") / "lane.json").write_text("{}")
        from types import SimpleNamespace
        from office import snapshot
        self.out = []
        self.inbox = SimpleNamespace(address="uds:/x.sock", record_out=lambda *a: self.out.append(a))
        x = {"id": "s1", "pid": 7, "name": "Lane one", "live": True, "talk": "direct", "socket": "/run/s.sock", "context": {"now": 171_000}}
        snap = {"seats": [{"id": "claude2", "label": "Two", "sessions": [x]}], "lanes": [{"id": "0311-120000-probe", "pid": 7}]}
        self.events = []
        self.office = SimpleNamespace(inbox=self.inbox, cfg={}, demo=False, get=lambda: snap, health_asked=health.Restarter(None),
                                      emit=lambda *a: self.events.append(a))
        self.office._ask_restart = lambda *a: snapshot.Office._ask_restart(self.office, *a)
        self.health_restart = lambda seat, sid: snapshot.Office.health_restart(self.office, seat, sid)

    def test_a_lane_is_asked_and_marked(self):
        from office import messaging
        with patch.object(messaging, "valid_target", return_value=True), patch.object(messaging, "send", return_value="m1") as send:
            r = self.health_restart("claude2", "s1")
        self.assertEqual(r, {"ok": True, "delivery": "direct", "restart": True, "context_k": 171})
        self.assertIn("then end your turn", send.call_args[0][1])
        self.assertTrue((lanes.lane_dir("0311-120000-probe") / "RESTART").exists())
        self.assertEqual(self.out[0][:4], ("m1", "/run/s.sock", "claude2", "s1"))
        self.assertIsNotNone(self.office.health_asked.asked("s1"))
        self.assertIn("start fresh", self.events[0][1])

    def test_an_undelivered_message_leaves_no_marker(self):
        from office import messaging
        with patch.object(messaging, "valid_target", return_value=True), patch.object(messaging, "send", side_effect=OSError("gone")):
            with self.assertRaises(OSError):
                self.health_restart("claude2", "s1")
        self.assertFalse((lanes.lane_dir("0311-120000-probe") / "RESTART").exists())
        self.assertIsNone(self.office.health_asked.asked("s1"))
        with self.assertRaises(ValueError):
            self.health_restart("claude2", "nope")


FAKE_CLAUDE = textwrap.dedent("""\
    #!/usr/bin/env python3
    import json, os, re, sys, time
    prompt = sys.argv[sys.argv.index("-p") + 1]
    state = re.search(r"STATE file: (\\S+)", prompt).group(1)
    report = re.search(r"REPORT file: (\\S+)", prompt).group(1)
    lane_dir = os.path.dirname(state)
    calls = open(os.environ["FAKE_CALLS"], "a+")
    calls.seek(0)
    n = len(calls.read().split())
    calls.write("run\\n"); calls.close()
    if n == 0:                                   # the first run is asked to save and restart (the office's marker)
        open(state, "a").write("half done; next: the rest\\n")
        if os.environ.get("FAKE_MARK") == "1":
            json.dump({"at": time.time()}, open(os.path.join(lane_dir, "RESTART"), "w"))
        sys.exit(0)
    open(report, "w").write("STATUS: DONE - finished from STATE\\n")
""")

DRIVER = textwrap.dedent("""\
    import json, sys
    from office import config, lanes
    cfg = config.load_config()
    lane = lanes.create_lane("Restart test", "Do the thing.", sys.argv[1], "claude2", "haiku", "acceptEdits",
                             ["claude2"], cfg, launch=False)
    rc = lanes.run_lane(lane["id"])
    print(json.dumps({"rc": rc, "lane": lanes.load_lane(lane["id"])}))
""")


class RunnerRestartTest(unittest.TestCase):
    def run_lane(self, mark: bool):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            now = time.time()
            d = home / ".claude2"
            (d / "sessions").mkdir(parents=True)
            (d / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {
                "accessToken": "fake-access", "refreshToken": "fake-refresh",
                "expiresAt": int((now + 3600) * 1000), "rateLimitTier": "default_claude_max_5x"}}))
            cfg_dir, state_dir, data_dir = home / "cfg", home / "state", home / "data"
            for x in (cfg_dir, state_dir, data_dir):
                x.mkdir(parents=True)
            (state_dir / "usage-cache.json").write_text(json.dumps({"claude2": {
                "five_hour": {"pct": 10.0, "resets_at": now + 3600}, "weekly": {"pct": 10.0, "resets_at": now + 86400}, "fetched_at": now}}))
            bindir = Path(tmp) / "bin"
            bindir.mkdir()
            (bindir / "claude").write_text(FAKE_CLAUDE)
            (bindir / "claude").chmod(0o755)
            work = Path(tmp) / "work"
            work.mkdir()
            calls = Path(tmp) / "calls.txt"
            env = dict(os.environ, CLAUDE_OFFICE_HOME=str(home), CLAUDE_OFFICE_CONFIG=str(cfg_dir),
                       CLAUDE_OFFICE_STATE=str(state_dir), CLAUDE_OFFICE_DATA=str(data_dir),
                       PATH=f"{bindir}:{os.environ.get('PATH', '')}", PYTHONPATH=str(REPO),
                       FAKE_CALLS=str(calls), FAKE_MARK="1" if mark else "0")
            out = subprocess.run([sys.executable, "-c", DRIVER, str(work)], env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual(out.returncode, 0, out.stderr)
            return json.loads(out.stdout.strip().splitlines()[-1])["lane"], calls.read_text().split()

    def test_saved_notes_start_a_fresh_run(self):
        lane, calls = self.run_lane(mark=True)
        self.assertEqual(len(calls), 2)
        self.assertEqual(lane["status"], "done")
        self.assertEqual(lane["restarts"], 1)
        self.assertEqual(lane["runs"][0]["ended_by"], "save and restart")

    def test_without_a_request_a_clean_exit_is_finished(self):
        lane, calls = self.run_lane(mark=False)
        self.assertEqual(len(calls), 1)
        self.assertEqual(lane["status"], "finished")


class TrackerTests(unittest.TestCase):
    def line(self, i, ctx, side=False, pad=0):
        return json.dumps({"type": "assistant", "isSidechain": side, "requestId": f"req_{i:06d}", "timestamp": "2026-03-11T10:00:00Z",
                           "message": {"id": f"msg_{i}", "model": "claude-opus-5-5", "content": [{"type": "text", "text": "x" * pad}],
                                       "usage": {"input_tokens": 1, "cache_read_input_tokens": ctx - 1, "cache_creation_input_tokens": 0,
                                                 "output_tokens": 5}}}) + "\n"

    def test_context_trend_and_steps_of_a_big_transcript(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "s.jsonl"
            n = 2000
            with open(p, "w") as f:
                for i in range(n):
                    f.write(self.line(i, 1000 + i, pad=2000))
                    if i == 400:                                            # a task list line in the middle is read twice
                        f.write(self.line(i, 1000 + i, pad=10).replace('"text", "text": "x"', '"tool_use", "name": "TaskCreate", "input": {}, "x": "x"'))
            self.assertGreater(p.stat().st_size, sessions.HEAD_BYTES + sessions.TAIL_BYTES)
            st = sessions.TranscriptCache().read(p)
            v = sessions.context_view(st)
            self.assertEqual(v["now"], 1000 + n - 1)
            self.assertEqual(v["trend"], [1000 + i for i in range(n - 12, n)])
            self.assertEqual(v["steps"], n)
            with open(p, "a") as f:
                f.write(self.line(n, 99_000))
                f.write(self.line(n + 1, 1, side=True))                   # a helper's line is not the session's context
            v = sessions.context_view(_reread(p, st))
            self.assertEqual(v["now"], 99_000)

    def test_middle_turns_counts_one_per_request(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "m.jsonl"
            p.write_text("".join(self.line(i // 3, 10) for i in range(30)))    # each response written as three lines
            with open(p, "rb") as f:
                self.assertEqual(sessions.middle_turns(f, 0, p.stat().st_size), 10)
                self.assertEqual(sessions.middle_turns(f, 50, 10), 0)


def _reread(path, st):
    cache = sessions.TranscriptCache()
    cache._states[str(path)] = st
    return cache.read(path)


if __name__ == "__main__":
    unittest.main()
