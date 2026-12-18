"""Issue labels through discovery, reservation, worker launch and recovery."""

import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from halfwild import limits
from halfwild.engine import Engine, finish_reply, worker
from halfwild.state import State


class Labels(unittest.TestCase):
    def test_invalid_controls(self):
        for value in ("turns:0", "turns:51", "warning", "warning:0m", "timeout:2.5h", "timeout:2h30m",
                      "runtime:31d", "runtime:600", "runtime:-1s", "fallback:maybe", "Timeout:5m"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                limits.parse(["halfwild:" + value])
        for key, a, b in (("turns", "1", "2"), ("fallback", "on", "off"), ("runtime", "1h", "1d")):
            with self.assertRaises(ValueError):
                limits.parse(["halfwild:" + key + ":" + v for v in (a, b)])
        with self.assertRaises(ValueError):
            limits.resolve({"warning": 30}, {}, {"timeout": 30})

    def test_default_and_partial(self):
        self.assertEqual(limits.parse(["halfwild::p", "halfwild:parallel", "other:timeout"]), {})
        policy = limits.resolve({}, {"max_turns": 10}, {"timeout": 3300})
        self.assertEqual(limits.allocation(policy, 100000), (3300, 300))
        self.assertEqual(policy["turn_scope"], "consecutive")
        self.assertTrue(policy["fallback"])
        self.assertIsNone(policy["runtime"])
        self.assertEqual(limits.allocation(dict(policy, runtime=1000), 990), (10, 1))


class Execution(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.labels = ["profile:deep", "halfwild:timeout:8h", "halfwild:runtime:24h",
                       "halfwild:warning:15m", "halfwild:turns:3", "halfwild:fallback:off"]
        self.conf = dict(
            projects={"p": dict(repo="o/r", tracker="gitlab", default_profile="deep", max_turns=10,
                                enabled_profiles=["deep", "quick"], consultants=["quick"])},
            profiles={"deep": dict(adapter="codex", model="big", auth="login", fallbacks=["quick"],
                                   reasoning="persistent", timeout=14400),
                      "quick": dict(adapter="codex", model="small", auth="login")},
            auth_profiles={"login": {"profile": str(self.root)}},
            agents={"codex": {"timeout": 3300}},
        )
        self.e = Engine(self.conf, self.root)
        self.addCleanup(lambda: self.e.state.db.close())
        tracker = Mock()
        tracker.issues.side_effect = lambda: iter([dict(number=1, title="t", body="b",
                                                       labels=list(self.labels), updated_at=1)])
        tracker.activity.return_value = False
        for name, kw in (("Tracker", dict(return_value=tracker)), ("gitops.prepare", {}), ("Engine.spawn", {})):
            p = patch("halfwild.engine." + name, **kw)
            p.start()
            self.addCleanup(p.stop)

    def row(self):
        return self.e.state.db.execute("select * from jobs").fetchone()

    def reserve(self):
        return self.e.state.reserve(2, self.e.discover())

    def start(self):
        self.rid = self.reserve()
        self.assertIsNotNone(self.rid)
        self.e.start(self.rid)
        self.data = json.loads((self.root / "runs" / self.rid / "assignment.json").read_text())
        self.assertTrue(self.e.state.claim(self.rid, 42, "id"))
        self.e.state.start_clock(self.rid, self.data["agent_config"]["timeout"])
        return self.data

    def finish(self, seconds, **kw):
        self.e.state.stop_clock(self.rid, seconds)
        finish_reply(self.e.state, self.rid, self.data, dict({"status": "continue"}, **kw))

    def status(self, *args):
        return subprocess.check_output([sys.executable, "-m", "halfwild", "--root", str(self.root),
                                        "--config", str(self.root / "missing"), "status", *args], text=True)

    def test_assignment_status_and_edit_on_next_turn(self):
        data = self.start()
        self.assertEqual(data["spec"]["reasoning"], "persistent")
        self.assertEqual(data["agent_config"]["timeout"], 28800)
        self.assertEqual(data["agent_config"]["warning"], 900)
        self.assertIn("turn 1 of 3", data["allowance"])
        self.assertEqual(self.conf["profiles"]["deep"]["timeout"], 14400)
        self.labels.remove("halfwild:timeout:8h")
        self.assertFalse(self.e.discover())
        status = json.loads(self.status())[0]
        self.assertEqual(status["turns_remaining"], 2)
        self.assertGreater(status["turn_remaining_seconds"], 28700)
        self.assertGreater(status["runtime_remaining_seconds"], 86300)
        self.assertIn("fallback=off", self.status("--table"))
        self.finish(200, checkpoint="x" * 8500 + "END")
        again = self.start()
        self.assertEqual(again["agent_config"]["timeout"], 14400)
        self.assertEqual(again["spec"]["routing"]["key"], data["spec"]["routing"]["key"])
        self.assertEqual(again["checkpoint"], "x" * 8500 + "END")

    def test_shortened_last_turn_across_restart(self):
        self.labels[self.labels.index("halfwild:runtime:24h")] = "halfwild:runtime:1h"
        self.start()
        self.e.state.start_clock(self.rid, 99)
        self.finish(3500)
        self.e.state.stop_clock(self.rid, 0)
        self.e.state.db.close()
        self.e.state = State(self.root)
        data = self.start()
        self.assertEqual(data["agent_config"]["timeout"], 100)
        self.assertEqual(data["agent_config"]["warning"], 10)
        self.finish(110, checkpoint="keep")
        self.assertEqual(self.e.state.runtime("p", 1), 3600)
        self.assertIsNone(self.reserve())
        self.assertIn("active runtime exhausted", self.row()["reason"])
        self.assertEqual(self.row()["checkpoint"], "keep")
        self.labels.remove("halfwild:runtime:1h")
        self.assertIsNotNone(self.reserve())

    def test_wait_and_operator_requeue_cannot_reset_explicit_cap(self):
        self.start()
        self.finish(10, not_before=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 3600)))
        self.assertIsNone(self.reserve())
        self.e.state.requeue("p", 1, "ready")
        for _ in range(2):
            self.start()
            self.finish(20)
        self.assertIsNone(self.reserve())
        self.assertIn("turn limit reached", self.row()["reason"])
        self.assertEqual(self.e.state.runtime("p", 1), 50)
        self.assertEqual(json.loads(self.status())[0]["turns_remaining"], 0)
        self.labels.remove("halfwild:turns:3")
        self.assertIsNotNone(self.reserve())

    def test_lost_run_conservatively_charged_once(self):
        self.start()
        self.e.state.finish(self.rid, "uncertain", {"reason": "lost"})
        self.e.state.finish(self.rid, "held", {"reason": "resolved"})
        self.assertEqual(self.e.state.runtime("p", 1), 28800)
        self.assertEqual(self.e.state.worker_turns("p", 1), 1)

    def test_rejected_launch_and_fallback_pin(self):
        self.start()
        self.e.state.stop_clock(self.rid, 5)
        self.e.state.finish(self.rid, "rejected", {"reason": "hold"})
        self.assertIsNone(self.reserve())
        self.assertEqual(self.e.state.worker_turns("p", 1), 0)
        self.assertEqual(self.e.state.runtime("p", 1), 5)
        self.labels.remove("halfwild:fallback:off")
        self.assertEqual(self.start()["spec"]["model"], "small")
        self.finish(2)
        self.labels.append("halfwild:fallback:off")
        self.assertIsNone(self.reserve())
        self.e.state.db.execute("delete from route_holds")
        self.assertEqual(self.start()["spec"]["model"], "big")

    def test_pinned_strict_route_honors_threshold(self):
        self.start()
        self.finish(1)
        with patch.object(self.e.usage, "low", return_value="limit"):
            self.assertIsNone(self.reserve())
            self.assertIn("limit", self.row()["reason"])
        self.assertIsNotNone(self.reserve())

    def test_conflicts_and_tracker_hold(self):
        for label in ("reasoning:high", "halfwild:warning:4h", "halfwild:turns:1",
                      "profile:quick", "halfwild:blocked"):
            self.labels.append(label)
            self.assertIsNone(self.reserve(), label)
            self.assertEqual(self.row()["phase"], "waiting")
            self.labels.pop()
        self.assertIsNotNone(self.reserve())

    def test_untagged_retains_consecutive_behavior(self):
        self.labels.clear()
        self.conf["projects"]["p"]["max_turns"] = 2
        self.start()
        self.finish(2)
        self.start()
        self.finish(2)
        self.assertEqual(self.row()["phase"], "held")
        self.e.state.requeue("p", 1, "new work")
        self.assertIsNotNone(self.reserve())

    def test_worker_clock_and_last_checkpoint_after_deadline(self):
        self.start()
        self.finish(1, checkpoint="first" * 1200)
        rid = self.reserve()
        self.e.start(rid)

        def run(*args, **kwargs):
            self.assertIn("Worker turn 2 of 3", args[5])
            args[7]()
            args[7]()
            return dict(interrupted=True, reply=dict(status="continue", checkpoint="deadline"))

        with patch("halfwild.engine.agents.run_agent", side_effect=run):
            worker(self.root, rid)
        self.assertEqual(self.row()["checkpoint"], "deadline\n" + "first" * 1200)
        self.assertEqual(self.e.state.worker_turns("p", 1), 2)
