"""Opt-in bounded retries for completed turns the dispatcher rejected."""

import shutil
import tempfile
import unittest
from pathlib import Path

from halfwild.engine import Engine, finish_reply

BAD_EDIT = {"edits": [{"path": "a.py", "before": "missing anchor", "after": "x"}]}


class RetryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.engine = Engine({}, self.root)
        self.s = self.engine.state
        self.spec = {"agent": "demo", "model": "offline", "priority": 1, "number": 4, "title": "t"}

    def tearDown(self):
        self.s.db.close()
        self.tmp.cleanup()

    def attempt(self, max_attempts, reply=BAD_EDIT):
        rid = self.s.reserve(1, {("p", 4)})
        self.assertIsNotNone(rid)
        run = self.root / "runs" / rid
        (run / "work").mkdir(parents=True)
        (run / "work" / "a.py").write_text("x = 1\n")
        project = {"editable": ["a.py"], "test": [], "max_attempts": max_attempts}
        finish_reply(self.s, rid, run, {"project": project, "spec": self.spec, "checkpoint": ""}, reply)
        return self.s.db.execute("select phase,reason,checkpoint from jobs").fetchone()

    def test_rejected_edits_retry_with_feedback_until_the_limit(self):
        self.s.observe("p", 4, self.spec, "")
        first = self.attempt(3)
        self.assertEqual(first["phase"], "queued")
        self.assertIn("Attempt 1 of 3", first["checkpoint"])
        self.assertIn("edit anchor must be unique", first["checkpoint"])
        self.assertEqual(self.attempt(3)["phase"], "queued")
        final = self.attempt(3)
        self.assertEqual(final["phase"], "failed")
        self.assertIn("proposed edits rejected", final["reason"])
        self.assertEqual(self.s.db.execute("select count(*) from runs").fetchone()[0], 3)
        self.assertIsNone(self.s.reserve(1, {("p", 4)}))

    def test_default_is_a_single_attempt(self):
        self.s.observe("p", 4, self.spec, "")
        self.assertEqual(self.attempt(1)["phase"], "failed")

    def test_reply_without_edits_is_retryable(self):
        self.s.observe("p", 4, self.spec, "")
        row = self.attempt(2, {"note": "I could not decide"})
        self.assertEqual(row["phase"], "queued")
        self.assertIn("no edits, dependency or consultation", row["checkpoint"])

    @unittest.skipUnless(shutil.which("bwrap"), "requires Linux bubblewrap")
    def test_failing_tests_feed_their_output_to_the_next_attempt(self):
        self.s.observe("p", 4, self.spec, "")
        rid = self.s.reserve(1, {("p", 4)})
        run = self.root / "runs" / rid
        (run / "work").mkdir(parents=True)
        (run / "work" / "a.py").write_text("x = 1\n")
        project = {
            "editable": ["a.py"],
            "test": ["python3", "-c", "print('expected 3, got 2'); raise SystemExit(1)"],
            "max_attempts": 2,
        }
        reply = {"edits": [{"path": "a.py", "before": "x = 1", "after": "x = 2"}]}
        finish_reply(self.s, rid, run, {"project": project, "spec": self.spec, "checkpoint": ""}, reply)
        row = self.s.db.execute("select phase,checkpoint from jobs").fetchone()
        self.assertEqual(row["phase"], "queued")
        self.assertIn("independent verification failed (exit 1)", row["checkpoint"])
        self.assertIn("expected 3, got 2", row["checkpoint"])

    def test_invalid_max_attempts_is_rejected(self):
        for bad in (0, 6, "2", True):
            with self.subTest(value=bad), self.assertRaises(ValueError):
                Engine({"projects": {"p": {"max_attempts": bad}}}, self.root)


if __name__ == "__main__":
    unittest.main()
