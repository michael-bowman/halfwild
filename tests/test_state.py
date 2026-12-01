import concurrent.futures
import tempfile
import unittest
from pathlib import Path

from halfwild.state import State, dependencies


class DispatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.s = State(self.root)
        self.allowed = set()

    def job(self, project, n=1):
        self.allowed.add((project, n))
        self.s.observe(project, n, dict(agent="demo", model="offline", priority=1), "")

    def test_concurrent_reservations_across_process_connections(self):
        for project in ("a", "b", "c"):
            self.job(project, 1)
            self.job(project, 2)

        def reserve(_):
            s = State(self.root)
            try:
                return s.reserve(2, self.allowed)
            finally:
                s.db.close()

        with concurrent.futures.ThreadPoolExecutor(5) as pool:
            runs = list(pool.map(reserve, range(12)))
        self.assertEqual(sum(bool(r) for r in runs), 2)
        self.assertEqual(
            self.s.db.execute("select count(distinct project) from runs").fetchone()[0],
            2,
        )

    def test_duplicate_event_and_lost_ack(self):
        self.job("p")
        self.job("p")
        r = self.s.reserve(1, self.allowed)
        self.assertTrue(self.s.claim(r, 1, "original"))
        reopened = State(self.root)
        self.assertFalse(reopened.claim(r, 2, "second"))
        self.assertIsNone(reopened.reserve(1, self.allowed))
        reopened.finish(r, "uncertain", {"reason": "lost provider acknowledgement"})
        self.job("p", 2)
        self.assertIsNone(self.s.reserve(1, self.allowed))

    def test_waiting_releases_slot_and_resumes_with_checkpoint(self):
        self.job("p")
        r = self.s.reserve(1, self.allowed)
        self.s.finish(
            r,
            "blocked",
            dict(depends_on=[3], reason="input needed", checkpoint="retain analysis"),
        )
        self.s.observe(
            "p", 1, dict(agent="demo", model="offline", priority=1), "dependency #3"
        )
        self.job("p", 2)
        other = self.s.reserve(1, self.allowed)
        self.s.finish(other, "done", {"reason": "handed off"})
        self.job("p", 1)
        new = self.s.reserve(1, self.allowed)
        self.assertNotEqual(r, new)
        self.assertEqual(
            self.s.db.execute(
                "select checkpoint from jobs where run=?", (new,)
            ).fetchone()[0],
            "retain analysis",
        )

    def test_continue_requeues_and_requeue_resets_turns(self):
        self.job("p")
        r = self.s.reserve(1, self.allowed)
        self.s.finish(r, "continue", {"reason": "more", "checkpoint": "step 2"})
        row = self.s.db.execute("select phase,turns,checkpoint from jobs").fetchone()
        self.assertEqual(tuple(row), ("queued", 1, "step 2"))
        r = self.s.reserve(1, self.allowed)
        self.s.finish(r, "held", {"reason": "agent blocked: needs a decision"})
        self.assertEqual(tuple(self.s.db.execute("select phase,turns from jobs").fetchone()), ("held", 0))
        self.assertIsNone(self.s.reserve(1, self.allowed))
        self.s.requeue("p", 1, "owner answered on the issue")
        self.assertEqual(self.s.db.execute("select phase from jobs").fetchone()[0], "waiting")
        with self.assertRaisesRegex(ValueError, "can be requeued"):
            self.s.requeue("p", 1, "twice")

    def test_dependencies(self):
        self.assertEqual(dependencies("Depends on: #2, #4"), [2, 4])
        with self.assertRaises(ValueError):
            dependencies("Depends on: #2 bad")
        self.assertEqual(
            dependencies('```halfwild-task\n{"version":1,"depends_on":[4]}\n```'), [4]
        )
