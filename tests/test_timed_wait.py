"""Timed waits: an agent (or operator) parks an issue until a time without a hold."""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from halfwild.engine import Engine, finish_reply
from halfwild.state import MAX_WAIT, State, iso, parse_wait

ROOT = Path(__file__).resolve().parents[1]


class ParseWait(unittest.TestCase):
    def test_iso_and_relative_forms(self):
        now = 1_800_000_000.0
        self.assertEqual(parse_wait("+48h", now), now + 48 * 3600)
        self.assertEqual(parse_wait("+90m", now), now + 5400)
        self.assertEqual(parse_wait("+2d", now), now + 2 * 86400)
        self.assertEqual(parse_wait(iso(now + 3600), now), now + 3600)
        self.assertEqual(parse_wait(iso(now + 3600).replace("Z", "+00:00"), now), now + 3600)
        self.assertEqual(parse_wait(iso(now + 3600)[:-1], now), now + 3600)  # naive means UTC

    def test_past_far_future_and_garbage_are_rejected(self):
        now = time.time()
        for bad in (iso(now - 60), "+0h", f"+{MAX_WAIT // 86400 + 1}d", "tomorrow", ""):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                parse_wait(bad, now)


class ReportCommand(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env = dict(os.environ, HALFWILD_RUN_DIR=self.tmp.name, PYTHONPATH=str(ROOT))

    def report(self, *args):
        return subprocess.run([sys.executable, "-m", "halfwild", "report", *args],
                              env=self.env, capture_output=True, text=True)

    def test_not_before_is_recorded_as_absolute_utc(self):
        done = self.report("--not-before", "+2h", "--reason", "billing window")
        self.assertEqual(done.returncode, 0, done.stderr)
        status = json.loads((Path(self.tmp.name) / "status.json").read_text())
        self.assertEqual(status["status"], "continue")
        self.assertEqual(status["reason"], "billing window")
        self.assertAlmostEqual(parse_wait(status["not_before"]) - time.time(), 7200, delta=120)

    def test_not_before_rejects_other_statuses_and_bad_times(self):
        self.assertNotEqual(self.report("--status", "blocked", "--not-before", "+1h").returncode, 0)
        bad = self.report("--status", "continue", "--not-before", "+400d")
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("days ahead", bad.stderr)


class EngineTimedWait(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.conf = dict(
            projects={"p": dict(repo="o/r", tracker="gitlab", enabled_profiles=["astra"], default_profile="astra")},
            profiles={"astra": dict(adapter="codex", model="astra", auth="a")},
            auth_profiles={"a": {"profile": "/nonexistent"}},
            agents={"codex": {}},
            notify=["notify"],
        )
        self.e = Engine(self.conf, self.root)
        self.addCleanup(lambda: self.e.state.db.close())
        self.tracker = Mock()
        self.tracker.closed.return_value = False
        self.tracker.activity.return_value = False
        self.issues = [dict(number=1, title="t", body="b", labels=[], updated_at=100.0)]
        self.tracker.issues.side_effect = lambda: iter(self.issues)
        p = patch("halfwild.engine.Tracker", return_value=self.tracker)
        p.start()
        self.addCleanup(p.stop)

    def job(self):
        return self.e.state.db.execute("select * from jobs").fetchone()

    def wait_turn(self, until, turns_before=0):
        self.e.state.db.execute("update jobs set turns=?", (turns_before,)) if self.job() else None
        rid = self.e.state.reserve(2, self.e.discover())
        self.assertIsNotNone(rid)
        spec = json.loads(self.job()["spec"])
        finish_reply(self.e.state, rid, {"spec": spec, "project": {"max_turns": 2}},
                     {"status": "continue", "not_before": until, "reason": "two full billing days",
                      "checkpoint": "deployed; measure Dec 2-3"})
        return rid

    def test_wait_releases_the_slot_without_notifying_and_resumes_after_the_time(self):
        until = time.time() + 3600
        self.wait_turn(iso(until))
        job = self.job()
        self.assertEqual(job["phase"], "waiting")
        self.assertTrue(job["reason"].startswith(f"timed wait until {iso(until)}: two full billing days"))
        self.assertEqual(job["checkpoint"], "deployed; measure Dec 2-3")
        self.assertEqual(job["turns"], 0)  # a timed wait does not count toward max_turns
        sent = []
        with patch.object(self.e, "send", side_effect=lambda payload: sent.append(payload) or True):
            self.e.notify_pending()
        self.assertEqual(sent, [])
        self.assertEqual(self.e.discover(), set())  # still waiting; reason kept
        self.assertIn("timed wait until", self.job()["reason"])
        self.e.state.db.execute("update jobs set not_before=?", (time.time() - 1,))
        self.assertEqual(self.e.discover(), {("p", 1)})
        self.assertIsNone(self.job()["not_before"])

    def test_new_comment_wakes_early_but_the_hold_label_wins(self):
        self.wait_turn("+2h")
        self.issues[0]["updated_at"] = time.time() + 5
        self.tracker.activity.return_value = True
        self.issues[0]["labels"] = ["halfwild:blocked"]
        self.assertEqual(self.e.discover(), set())
        self.assertIsNotNone(self.job()["not_before"])
        self.issues[0]["labels"] = []
        self.assertEqual(self.e.discover(), {("p", 1)})
        self.assertIsNone(self.job()["not_before"])
        self.assertTrue(json.loads(self.job()["spec"])["woken"])

    def test_invalid_wait_time_holds_with_a_reason(self):
        self.wait_turn("next tuesday")
        self.assertEqual(self.job()["phase"], "held")
        self.assertIn("invalid wait time", self.job()["reason"])

    def test_operator_wait_and_requeue(self):
        self.wait_turn("+2h")
        self.e.state.requeue("p", 1, "go now")
        self.assertIsNone(self.job()["not_before"])
        self.assertEqual(self.e.discover(), {("p", 1)})
        rid = self.e.state.reserve(2, {("p", 1)})
        finish_reply(self.e.state, rid, {"spec": json.loads(self.job()["spec"]), "project": {}},
                     {"status": "blocked", "reason": "x"})
        until = time.time() + 7200
        self.e.state.wait("p", 1, until, "operator: wait for the window")
        job = self.job()
        self.assertEqual((job["phase"], job["not_before"]), ("waiting", until))
        self.assertIn("operator: wait for the window", job["reason"])
        self.assertEqual(self.e.discover(), set())
        with self.assertRaises(ValueError):
            self.e.state.db.execute("update jobs set phase='running'")
            self.e.state.wait("p", 1, until, "not while running")

    def test_wait_survives_a_controller_restart(self):
        self.wait_turn("+2h")
        self.e.state.db.close()
        again = Engine(self.conf, self.root)
        self.addCleanup(lambda: again.state.db.close())
        self.e = again
        self.assertEqual(self.e.discover(), set())
        self.assertIn("timed wait until", self.job()["reason"])


class Prompt(unittest.TestCase):
    def test_assignment_tells_agents_to_use_timed_waits(self):
        from halfwild import agents

        text = agents.prompt(dict(number=1, title="t", description="d", repo="o/r", branch="halfwild/1", base="main"))
        self.assertIn("--not-before", text)
        self.assertIn("do not use blocked or your own timers", text)


class Migration(unittest.TestCase):
    def test_v5_database_gains_not_before_with_a_backup(self):
        with tempfile.TemporaryDirectory() as d:
            State(d).db.close()
            db = sqlite3.connect(Path(d) / "halfwild.sqlite")
            db.execute("pragma user_version=5")
            db.commit()
            db.close()
            for old in Path(d).glob("halfwild.sqlite.bak-*"):
                old.unlink()
            s = State(d)
            self.addCleanup(s.db.close)
            self.assertIn("not_before", {r["name"] for r in s.db.execute("pragma table_info(jobs)")})
            self.assertEqual(len(list(Path(d).glob("halfwild.sqlite.bak-v5-*"))), 1)


if __name__ == "__main__":
    unittest.main()


class OperatorCommandsWhileRunning(unittest.TestCase):
    """requeue, wait and reroute work while a controller holds controller.lock."""

    def test_commands_do_not_need_the_controller_lock(self):
        import fcntl

        with tempfile.TemporaryDirectory() as d:
            s = State(d)
            s.db.execute("insert into jobs(project,issue,phase,reason,spec) values('p',1,'held','x','{}')")
            s.db.close()
            env = dict(os.environ, PYTHONPATH=str(ROOT))
            cli = [sys.executable, "-m", "halfwild", "--root", d]
            with open(Path(d) / "controller.lock", "a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)  # a running controller
                waited = subprocess.run(cli + ["wait", "p", "1", "--until", "+2h", "--reason", "window"],
                                        env=env, capture_output=True, text=True)
                self.assertEqual(waited.returncode, 0, waited.stderr)
                self.assertIn("waits until", waited.stdout)
                requeued = subprocess.run(cli + ["requeue", "p", "1", "--reason", "now"],
                                          env=env, capture_output=True, text=True)
                self.assertEqual(requeued.returncode, 0, requeued.stderr)
                again = subprocess.run(cli + ["requeue", "p", "1", "--reason", "twice"],
                                       env=env, capture_output=True, text=True)
                self.assertNotEqual(again.returncode, 0)
                self.assertIn("halfwild requeue:", again.stderr)
                self.assertNotIn("Traceback", again.stderr)
                bad = subprocess.run(cli + ["wait", "p", "1", "--until", "yesterday", "--reason", "x"],
                                     env=env, capture_output=True, text=True)
                self.assertIn("halfwild wait:", bad.stderr)
