"""Provider usage limits wait or fall back instead of using up an issue's turns."""

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from halfwild import agents
from halfwild.engine import Engine, finish_reply
from halfwild.routes import Rejected

RESETS_AT = 1796322000  # 2026-12-03 18:20 UTC
NOW = RESETS_AT - 1800


def claude_limit_stream(resets_at=RESETS_AT):
    """The events Claude Code printed when a Claude Max 5-hour limit rejected a turn."""
    info = {"status": "rejected", "resetsAt": resets_at, "rateLimitType": "five_hour"}
    text = "You've hit your 5-hour limit · resets 6:20pm (UTC)"
    return [
        json.dumps({"type": "system", "subtype": "init", "session_id": "s"}),
        json.dumps({"type": "rate_limit_event", "rate_limit_info": info}),
        json.dumps({"type": "assistant", "error": "rate_limit", "api_error_status": 429,
                    "api_error": "usage_limit_reached",
                    "api_error_params": {"rate_limit_info": info, "plan_limit_line": text},
                    "message": {"model": "<synthetic>", "content": [{"type": "text", "text": text}]}}),
        json.dumps({"type": "result", "subtype": "success", "is_error": True, "api_error_status": 429,
                    "api_error": "usage_limit_reached", "terminal_reason": "api_error", "result": text}),
    ]


class Recognition(unittest.TestCase):
    def rejected(self, lines):
        with patch("halfwild.agents.time.time", return_value=NOW), self.assertRaises(Rejected) as caught:
            agents.route_error(lines)
        return caught.exception

    def test_structured_usage_limit_waits_until_reset(self):
        exc = self.rejected(claude_limit_stream())
        self.assertEqual(str(exc), "provider usage limit")
        self.assertTrue(exc.account_limit)
        self.assertEqual(exc.delay, 1800)

    def test_reset_time_from_rate_limit_event_alone(self):
        lines = [
            json.dumps({"type": "rate_limit_event", "rate_limit_info": {"status": "rejected", "resetsAt": NOW + 600}}),
            json.dumps({"type": "result", "is_error": True, "api_error": "usage_limit_reached", "result": "limit"}),
        ]
        self.assertEqual(self.rejected(lines).delay, 600)

    def test_structured_code_without_wording(self):
        lines = [json.dumps({"type": "result", "is_error": True, "api_error": "usage_limit_reached", "result": "?"})]
        exc = self.rejected(lines)
        self.assertTrue(exc.account_limit)
        self.assertEqual(exc.delay, 300)

    def test_any_named_limit_window_and_utc_clock_reset(self):
        lines = [json.dumps({"type": "result", "is_error": True,
                             "result": "You've hit your 5-hour limit · resets 6:20pm (UTC)"})]
        self.assertEqual(self.rejected(lines).delay, 1800)

    def test_utc_clock_reset_rolls_to_the_next_day(self):
        after = RESETS_AT + 60
        self.assertEqual(agents.utc_clock_reset("resets 6:20pm (utc)", after), RESETS_AT + 86400)
        self.assertEqual(agents.utc_clock_reset("resets 12am (utc)", NOW), RESETS_AT - 18 * 3600 - 1200 + 86400)
        self.assertIsNone(agents.utc_clock_reset("resets 6:20pm (pst)", NOW))

    def test_allowed_rate_limit_event_in_a_useful_turn_is_ignored(self):
        lines = [
            json.dumps({"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "resetsAt": NOW}}),
            json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "done"}]}}),
        ]
        agents.route_error(lines)


def agy_error_stream(error):
    """Antigravity CLI 1.5.24 stream-json for a turn the provider refused.

    The envelope is the one agy printed for a refused request on this host; the
    quota wording is the CLI's own ("You have exhausted your quota on this
    model.") and Gemini's capacity message, since no real quota was exhausted.
    """
    return [
        json.dumps({"event": "init", "conversation_id": "c", "init": {"model": "gemini-4-neon-high"}}),
        json.dumps({"event": "step_update", "step_update": {"conversation_id": "c", "step_index": 0,
                                                            "state": "DONE", "step_type": "user_input"}}),
        json.dumps({"event": "step_update", "step_update": {"conversation_id": "c", "step_index": 1,
                                                            "state": "DONE", "step_type": "error_message"}}),
        json.dumps({"event": "result", "result": {"conversation_id": "c", "status": "ERROR", "response": "",
                                                  "error": error, "num_turns": 1, "finished_reason": "error"}}),
    ]


class GeminiRecognition(unittest.TestCase):
    """Google AI plan limits reported by Antigravity CLI hold the login."""

    def rejected(self, error):
        with patch("halfwild.agents.time.time", return_value=NOW), self.assertRaises(Rejected) as caught:
            agents.route_error(agy_error_stream(error))
        return caught.exception

    def test_quota_exhausted_holds_the_login(self):
        exc = self.rejected("RESOURCE_EXHAUSTED (code 429): You have exhausted your quota on this model.")
        self.assertEqual(str(exc), "provider usage limit")
        self.assertTrue(exc.account_limit)
        self.assertEqual(exc.delay, 300)

    def test_capacity_message_waits_for_the_stated_reset(self):
        exc = self.rejected("RESOURCE_EXHAUSTED (code 429): You have exhausted your capacity on this model. "
                            "Your quota will reset after 1h2m3s.")
        self.assertTrue(exc.account_limit)
        self.assertEqual(exc.delay, 3723)

    def test_individual_quota_and_iso_reset(self):
        exc = self.rejected("individual quota reached; resets at 2026-12-03T18:20:00Z")
        self.assertEqual(exc.delay, 1800)

    def test_retry_info_delay(self):
        exc = self.rejected('RESOURCE_EXHAUSTED (code 429): {"error":{"details":[{"retryDelay":"42s"}]}}')
        self.assertEqual(exc.delay, 42)

    def test_reset_helper(self):
        self.assertEqual(agents.gemini_reset("quota will reset after 2s.", NOW), NOW + 2)
        self.assertEqual(agents.gemini_reset("reset after 5m", NOW), NOW + 300)
        self.assertIsNone(agents.gemini_reset("resets at 2026-12-03t17:00:00z", NOW))  # already past
        self.assertIsNone(agents.gemini_reset("no time here", NOW))

    def test_location_refusal_is_still_a_location_hold(self):
        exc = self.rejected("FAILED_PRECONDITION (code 400): User location is not supported for the API use.")
        self.assertIn("location", str(exc))
        self.assertIsNone(exc.delay)

    def test_successful_turn_mentioning_quota_is_not_a_limit(self):
        lines = agy_error_stream("x")[:1] + [json.dumps({"event": "result", "result": {
            "conversation_id": "c", "status": "SUCCESS", "response": "Fixed the RESOURCE_EXHAUSTED retry path."}})]
        agents.route_error(lines)


class FailedTurn(unittest.TestCase):
    """The CLI exits 1 after printing the limit: a rejection, not a continued turn."""

    def test_cli_exit_after_usage_limit_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir, work = Path(tmp, "run"), Path(tmp, "work")
            run_dir.mkdir()
            work.mkdir()
            script = "import sys\nfor line in %r: print(line)\nsys.exit(1)" % (claude_limit_stream(),)
            cfg = {"command": [sys.executable, "-c", script]}
            with patch.object(agents, "invocation", lambda kind, cfg, *a, **kw: cfg["command"]), \
                    self.assertRaises(Rejected) as caught:
                agents.run_agent("claude", cfg, "m", "rid", work, "x", lambda: None, lambda: None, run_dir=run_dir)
            self.assertTrue(caught.exception.account_limit)

    def test_agy_exit_3_after_quota_error_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir, work = Path(tmp, "run"), Path(tmp, "work")
            run_dir.mkdir()
            work.mkdir()
            stream = agy_error_stream("RESOURCE_EXHAUSTED (code 429): You have exhausted your quota on this model.")
            script = "import sys\nfor line in %r: print(line)\nsys.exit(3)" % (stream,)
            cfg = {"command": [sys.executable, "-c", script]}
            with patch.object(agents, "invocation", lambda kind, cfg, *a, **kw: cfg["command"]), \
                    self.assertRaises(Rejected) as caught:
                agents.run_agent("antigravity", cfg, "m", "rid", work, "x", lambda: None, lambda: None, run_dir=run_dir)
            self.assertTrue(caught.exception.account_limit)


class Scheduling(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.conf = dict(
            projects={"p": dict(repo="o/r", tracker="gitlab", enabled_profiles=["opus", "sonnet"],
                                default_profile="opus", max_turns=10)},
            profiles={"opus": dict(adapter="claude", model="opus", auth="max", fallbacks=["sonnet"]),
                      "sonnet": dict(adapter="claude", model="sonnet", auth="max-2")},
            auth_profiles={"max": {"profile": "/a"}, "max-2": {"profile": "/b"}},
            agents={"claude": {}},
        )
        self.e = Engine(self.conf, Path(tmp.name))
        self.addCleanup(lambda: self.e.state.db.close())
        self.db = self.e.state.db
        tracker = Mock()
        tracker.closed.return_value = False
        tracker.activity.return_value = False
        self.labels = []
        tracker.issues.side_effect = lambda: iter([dict(number=1, title="t", body="b", labels=self.labels, updated_at=1.0)])
        p = patch("halfwild.engine.Tracker", return_value=tracker)
        p.start()
        self.addCleanup(p.stop)

    def reserve(self):
        return self.e.state.reserve(2, self.e.discover())

    def model(self, rid):
        return self.db.execute("select model from runs where id=?", (rid,)).fetchone()[0]

    def reject(self, rid, until):
        self.e.state.finish(rid, "rejected", {"reason": "provider usage limit", "account_limit": True, "until": until})

    def test_new_issue_falls_back_without_using_a_turn(self):
        rid = self.reserve()
        self.assertEqual(self.model(rid), "opus")
        self.reject(rid, time.time() + 3600)
        job = self.db.execute("select phase,turns from jobs").fetchone()
        self.assertEqual((job["phase"], job["turns"]), ("waiting", 0))
        self.assertEqual(self.model(self.reserve()), "sonnet")

    def pin(self):
        rid = self.reserve()
        self.e.state.finish(rid, "continue", {"checkpoint": "resume here"})
        self.e.state.save_session("p", 1, "worker", "old", "conversation")
        self.e.state.save_session("p", 1, "consultant:1", "other", "advice")
        return self.db.execute("select json_extract(route,'$.auth_key') from job_routes").fetchone()[0]

    def hold(self, key, seconds=7200, reason="provider usage limit"):
        self.db.execute("insert or replace into route_holds values(?,?,?)",
                        (key, reason, time.time() + seconds if seconds else None))

    def test_long_login_hold_switches_once_on_admission_and_skips_shared_login(self):
        self.conf["profiles"]["opus"]["fallbacks"] = ["sonnet", "sol"]
        self.conf["profiles"]["sonnet"]["auth"] = "max"
        self.conf["profiles"]["sol"] = dict(adapter="codex", model="sol", auth="max-2")
        self.conf["projects"]["p"]["enabled_profiles"].append("sol")
        self.conf["agents"]["codex"] = {}
        self.labels.extend(["profile:opus", "halfwild:turns:5", "halfwild:runtime:1h"])
        self.pin()
        rid = self.reserve()
        self.e.state.claim(rid, 1, "test")
        self.e.state.start_clock(rid, 300)
        self.e.state.stop_clock(rid, 42)
        self.reject(rid, time.time() + 7200)
        self.assertIsNone(self.e.state.reserve(0, self.e.discover()))
        self.assertEqual(self.e.state.session("p", 1, "worker", "old"), "conversation")
        rid = self.reserve()
        self.assertEqual(self.model(rid), "sol")
        self.assertIsNone(self.e.state.session("p", 1, "worker", "old"))
        self.assertEqual(self.e.state.session("p", 1, "consultant:1", "other"), "advice")
        self.assertEqual(tuple(self.db.execute("select checkpoint,turns from jobs").fetchone()), ("resume here", 1))
        self.assertEqual(self.e.state.runtime("p", 1), 42)
        self.assertEqual(self.e.state.worker_turns("p", 1), 0)
        self.e.state.finish(rid, "continue", {"checkpoint": "next"})
        self.db.execute("delete from route_holds")
        self.assertEqual(self.model(self.reserve()), "sol")
        self.assertEqual(self.db.execute("select count(*) from events where event like "
                                         "'p#1 rerouted from opus to sol:%'").fetchone()[0], 1)

    def test_long_hold_from_another_issue_respects_wait_and_opt_out(self):
        self.hold(self.pin())
        self.db.execute("update jobs set phase='waiting',not_before=?", (time.time() + 100,))
        self.assertIsNone(self.reserve())
        self.assertIn("timed wait until", self.db.execute("select reason from jobs").fetchone()[0])
        self.db.execute("update jobs set not_before=null")
        self.labels.append("halfwild:blocked")
        self.assertIsNone(self.reserve())
        self.labels[:] = ["halfwild:fallback:off"]
        self.assertIsNone(self.reserve())
        self.labels.clear()
        self.assertEqual(self.model(self.reserve()), "sonnet")

    def test_fallback_held_after_discovery_does_not_cost_a_session(self):
        self.hold(self.pin())
        allowed = self.e.discover()
        self.assertEqual(allowed, {("p", 1)})
        key = self.db.execute("select json_extract(spec,'$.routing.auth_key') from jobs").fetchone()[0]
        self.hold(key)
        self.assertIsNone(self.e.state.reserve(1, allowed))
        self.assertIsNone(self.reserve())
        self.assertEqual(self.e.state.session("p", 1, "worker", "old"), "conversation")
        self.assertEqual(self.db.execute("select json_extract(route,'$.route') from job_routes").fetchone()[0], "opus")

    def test_running_worker_is_never_moved_and_an_uncertain_one_is_not_replayed(self):
        key = self.pin()
        rid = self.reserve()
        self.hold(key)
        self.assertIsNone(self.reserve())
        self.e.state.finish(rid, "uncertain", {"reason": "delivery unknown"})
        self.assertIsNone(self.reserve())
        self.assertEqual(self.e.state.session("p", 1, "worker", "old"), "conversation")

    def test_no_usable_subscription_preserves_session_and_pin(self):
        self.hold(self.pin())
        self.conf["projects"]["p"]["allow_api_fallback"] = True
        self.conf["auth_profiles"]["max-2"]["method"] = "api"
        self.assertIsNone(self.reserve())
        self.conf["auth_profiles"]["max-2"]["method"] = "subscription"
        self.conf["profiles"]["sonnet"]["auth"] = "max"
        self.assertIsNone(self.reserve())
        self.assertEqual(self.e.state.session("p", 1, "worker", "old"), "conversation")
        self.db.execute("delete from route_holds")
        self.assertEqual(self.model(self.reserve()), "opus")

    def test_only_confirmed_long_quota_holds_move_pinned_work(self):
        key = self.pin()
        self.hold(key, reason="model unavailable")
        self.assertIsNone(self.reserve())
        self.hold(key, seconds=None)
        self.assertIsNone(self.reserve())
        self.hold(key, seconds=300)
        self.assertIsNone(self.reserve())
        self.assertEqual(self.e.state.session("p", 1, "worker", "old"), "conversation")
        self.db.execute("delete from route_holds")
        route_key = self.db.execute("select json_extract(route,'$.key') from job_routes").fetchone()[0]
        self.hold(route_key)
        self.assertEqual(self.model(self.reserve()), "sonnet")

    def test_short_hold_waits_for_the_reset_and_keeps_its_turns(self):
        rid = self.reserve()
        spec = json.loads(self.db.execute("select spec from jobs").fetchone()["spec"])
        for _ in range(3):
            finish_reply(self.e.state, rid, {"spec": spec, "project": {"max_turns": 10}},
                         {"status": "continue", "checkpoint": "more"})
            rid = self.reserve()
        self.reject(rid, time.time() + 1800)
        self.assertEqual(self.db.execute("select turns from jobs").fetchone()[0], 3)
        self.assertIsNone(self.reserve())
        self.db.execute("update route_holds set until=?", (time.time() - 1,))
        rid = self.reserve()
        self.assertEqual(self.model(rid), "opus")
        self.assertEqual(self.db.execute("select turns from jobs").fetchone()[0], 3)


if __name__ == "__main__":
    unittest.main()
