from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from halfwild.engine import Engine, atomic


class RecoveryTests(unittest.TestCase):
    def test_controller_recovers_verified_original_after_worker_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            e = Engine({"demo": True, "projects": {"demo": {}}, "agents": {}}, tmp)
            s = e.state
            s.observe(
                "demo", 1, {"agent": "demo", "model": "offline", "priority": 1}, ""
            )
            rid = s.reserve(1, {("demo", 1)})
            self.assertTrue(s.claim(rid, 900000000, "previous-boot"))
            directory = Path(tmp) / "runs" / rid
            directory.mkdir(parents=True)
            atomic(directory / "verified.json", {"commit": "demo", "test": "pass"})
            with patch.object(
                e, "spawn", side_effect=AssertionError("duplicate worker")
            ):
                e.tick()
            self.assertEqual(
                s.db.execute("select phase from jobs").fetchone()[0], "review"
            )
            self.assertEqual(s.db.execute("select count(*) from runs").fetchone()[0], 1)

    def test_crash_before_verification_preserves_uncertain_ownership(self):
        with tempfile.TemporaryDirectory() as tmp:
            e = Engine({"demo": True, "projects": {"demo": {}}, "agents": {}}, tmp)
            s = e.state
            s.observe(
                "demo", 1, {"agent": "demo", "model": "offline", "priority": 1}, ""
            )
            rid = s.reserve(1, {("demo", 1)})
            s.claim(rid, 900000000, "previous-boot")
            with patch.object(
                e, "spawn", side_effect=AssertionError("duplicate worker")
            ):
                e.tick()
            self.assertEqual(
                s.db.execute("select phase from jobs").fetchone()[0], "uncertain"
            )
            self.assertIsNone(s.reserve(1, {("demo", 1)}))

    def test_repeated_closed_blocker_cannot_spin_up_more_paid_turns(self):
        from halfwild.engine import finish_reply

        with tempfile.TemporaryDirectory() as tmp:
            e = Engine({}, tmp)
            spec = {
                "agent": "demo",
                "model": "offline",
                "priority": 1,
                "number": 7,
                "closed_dependencies": [6],
            }
            s = e.state
            s.observe("p", 7, spec, "")
            rid = s.reserve(1, {("p", 7)})
            finish_reply(
                s,
                rid,
                Path(tmp),
                {"project": {}, "spec": spec, "checkpoint": "resume work"},
                {"depends_on": [6]},
            )
            self.assertEqual(
                s.db.execute("select phase from jobs").fetchone()[0], "failed"
            )
            self.assertIsNone(s.reserve(1, {("p", 7)}))
