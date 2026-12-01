import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from halfwild.engine import Engine, worker
from halfwild.tracker import Failure


class ReliabilityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.e = Engine(
            {"projects": {"p": {"repo": "owner/repo"}}, "agents": {"codex": {}}},
            self.root,
        )
        self.s = self.e.state
        self.addCleanup(self.s.db.close)
        self.spec = dict(
            agent="codex",
            number=1,
            model="fixture",
            priority=1,
            title="fixture",
            body="",
        )
        self.s.observe("p", 1, self.spec, "")
        self.rid = self.s.reserve(1, {("p", 1)})
        self.path = self.root / "runs" / self.rid
        self.path.mkdir(parents=True)

    def row(self):
        return self.s.db.execute(
            "select phase,reason from jobs where issue=1"
        ).fetchone()

    def test_spawn_inherits_exclusion_before_worker_ack(self):
        hold = []

        def launch(*args, pass_fds, **kwargs):
            hold.append(os.dup(pass_fds[0]))

        try:
            with patch("halfwild.engine.subprocess.Popen", side_effect=launch):
                self.e.spawn(self.rid)
                Engine(self.e.conf, self.root).spawn(self.rid)
                self.assertEqual(len(hold), 1)
        finally:
            for fd in hold:
                os.close(fd)

    def test_delayed_recovery_scan_cannot_respawn_finished_original(self):
        self.s.finish(self.rid, "failed", {"reason": "done"})
        with patch("halfwild.engine.subprocess.Popen") as process:
            self.e.spawn(self.rid)
        process.assert_not_called()

    def test_deselected_active_worker_drains_and_retains_original(self):
        tracker = Mock()
        tracker.issues.return_value = []
        with patch("halfwild.engine.Tracker", return_value=tracker):
            self.e.discover()
        self.assertEqual(self.row()[0], "draining")
        self.s.observe("p", 2, self.spec, "")
        self.assertIsNone(self.s.reserve(1, {("p", 2)}))
        self.s.finish(self.rid, "done", {"reason": "original", "checkpoint": "saved"})
        self.assertEqual(self.row()[0], "cancelled")
        self.assertIsNotNone(self.s.reserve(1, {("p", 2)}))
        self.assertIn(
            "original",
            self.s.db.execute(
                "select result from runs where id=?", (self.rid,)
            ).fetchone()[0],
        )

    def test_missing_login_profile_releases_slot_before_launch(self):
        (self.path / "work").mkdir()
        (self.path / "assignment.json").write_text(
            json.dumps(
                dict(
                    project={},
                    spec=self.spec,
                    repo="owner/repo",
                    base="main",
                    branch="halfwild/1",
                    project_name="p",
                    workspace=str(self.path / "work"),
                    agent_config={"profile": str(self.path / "absent")},
                )
            )
        )
        worker(self.root, self.rid)
        self.assertEqual(tuple(self.row()), ("waiting", "configured login profile unavailable"))
        self.s.observe("p", 2, self.spec, "")
        self.assertIsNotNone(self.s.reserve(1, {("p", 2)}))

    def test_tracker_closure_completes_handed_off_work_and_reopening_requeues(self):
        self.s.finish(self.rid, "done", {"reason": "agent reported done"})
        self.e.conf["agents"]["codex"] = {"model": "fixture"}
        tracker = Mock()
        tracker.activity.return_value = False
        tracker.issues.return_value = [dict(number=1, title="fixture", body="", labels=[])]
        with patch("halfwild.engine.Tracker", return_value=tracker):
            self.assertEqual(self.e.discover(), set())
            self.assertEqual(self.row()[0], "handed_off")
            tracker.issues.return_value = []
            tracker.closed.return_value = True
            self.e.discover()
            self.assertEqual(tuple(self.row()), ("done", "closed on the tracker"))
            tracker.issues.return_value = [dict(number=1, title="fixture", body="", labels=[])]
            self.assertEqual(self.e.discover(), {("p", 1)})
            self.assertEqual(self.row()[0], "queued")

    def test_label_removed_from_held_work_is_not_marked_done(self):
        self.s.finish(self.rid, "held", {"reason": "agent blocked: owner decision"})
        tracker = Mock()
        tracker.issues.return_value = []
        tracker.closed.return_value = False
        with patch("halfwild.engine.Tracker", return_value=tracker):
            self.e.discover()
            self.e.discover()
        self.assertEqual(tuple(self.row()), ("waiting", "closed or selection label removed"))
        self.assertEqual(tracker.closed.call_count, 1)

    def test_unreadable_dependency_blocks_only_its_dependent(self):
        tracker = Mock()
        tracker.issues.return_value = [
            dict(number=n, title="fixture", body=body, labels=[])
            for n, body in [(2, "Depends on: #404"), (3, "")]
        ]
        tracker.closed.side_effect = Failure(404)
        self.e.conf["agents"]["codex"] = {"model": "fixture"}
        with patch("halfwild.engine.Tracker", return_value=tracker):
            self.assertEqual(self.e.discover(), {("p", 3)})
        self.assertIn(
            "#404",
            self.s.db.execute("select reason from jobs where issue=2").fetchone()[0],
        )

    def test_bad_saved_status_holds_its_original_without_stopping_ticks(self):
        self.s.claim(self.rid, 99999999, "old-boot")
        (self.path / "assignment.json").write_text("{}")
        (self.path / "reply.json").write_text("{")
        with patch.object(self.e, "discover", return_value=set()) as discovery:
            self.e.tick()
        self.assertEqual(self.row()[0], "uncertain")
        discovery.assert_called_once()

    def test_non_object_dependency_contract_is_an_isolated_issue_error(self):
        from halfwild.state import dependencies

        with self.assertRaises(ValueError):
            dependencies("""```halfwild-task
[]
```""")

    def test_saved_status_is_recorded_after_worker_exit_and_never_rerun(self):
        (self.path / "assignment.json").write_text(json.dumps(dict(spec=self.spec, project={"max_turns": 5})))
        (self.path / "reply.json").write_text('{"status":"continue","checkpoint":"tests pass; open review next"}')
        self.s.claim(self.rid, 99999999, "old-boot")
        with patch.object(self.e, "spawn", side_effect=AssertionError("duplicate worker")):
            self.e.recover(self.s.db.execute("select * from runs").fetchone())
        self.assertEqual(self.row()[0], "queued")
        self.assertEqual(
            self.s.db.execute("select checkpoint from jobs where issue=1").fetchone()[0],
            "tests pass; open review next",
        )

    def test_turn_limit_holds_an_agent_that_keeps_continuing(self):
        from halfwild.engine import finish_reply

        data = dict(spec=self.spec, project={"max_turns": 2})
        finish_reply(self.s, self.rid, data, {"status": "continue", "checkpoint": "1"})
        self.assertEqual(self.row()[0], "queued")
        second = self.s.reserve(1, {("p", 1)})
        finish_reply(self.s, second, data, {"status": "continue", "checkpoint": "2"})
        self.assertEqual(self.row()[0], "held")
        self.assertIn("turn limit reached", self.row()[1])

    def test_one_slot_overlap_cancel_hold_unblock(self):
        from halfwild.engine import finish_reply

        # 2 belongs to an open external dependency. 1 is already executing.
        self.e.conf["agents"]["codex"] = {"model": "small"}
        tracker = Mock()
        issues = [
            dict(number=n, title="fixture", body="Depends on: #99" if n == 2 else "", labels=[])
            for n in (2, 3, 4)
        ]
        tracker.issues.side_effect = lambda: iter(issues)
        tracker.closed.return_value = False
        tracker.activity.return_value = False

        def report(rid, n, reply):
            finish_reply(self.s, rid, dict(spec=dict(self.spec, number=n), project={}), reply)

        with patch("halfwild.engine.Tracker", return_value=tracker):
            allowed = self.e.discover()
            self.assertEqual(allowed, {("p", 3), ("p", 4)})
            self.assertIsNone(self.s.reserve(1, allowed))
            report(self.rid, 1, {"status": "done"})
            self.assertEqual(self.row()[0], "cancelled")
            held = self.s.reserve(1, allowed)
            report(held, 3, {"status": "blocked", "reason": "needs production access"})
            independent = self.s.reserve(1, allowed)
            report(independent, 4, {"status": "done"})
            tracker.closed.return_value = True
            self.assertIsNotNone(self.s.reserve(1, self.e.discover()))
            jobs = dict(self.s.db.execute("select issue,phase from jobs"))
            self.assertEqual(jobs, {1: "done", 2: "running", 3: "held", 4: "handed_off"})  # the fixture reports every issue closed
            self.assertIn("needs production access", self.s.db.execute("select reason from jobs where issue=3").fetchone()[0])

    def test_original_worker_disappears_before_reply_and_operator_recovers(self):
        import subprocess
        import sys
        import time

        (self.path / "work").mkdir()
        (self.path / "assignment.json").write_text(
            json.dumps(
                {
                    "project": {},
                    "spec": self.spec,
                    "repo": "owner/repo",
                    "base": "main",
                    "branch": "halfwild/1",
                    "project_name": "p",
                    "workspace": str(self.path / "work"),
                    "agent_config": {},
                }
            )
        )
        script = """import signal,sys
from unittest.mock import patch
from halfwild.engine import worker
def interrupted(kind, cfg, model, rid, work, request, ack, before_launch, **kw):
    before_launch()
    ack()
    signal.pause()
with patch('halfwild.engine.agents.run_agent', interrupted):
    worker(sys.argv[1],sys.argv[2])
"""
        proc = subprocess.Popen(
            [sys.executable, "-c", script, str(self.root), self.rid],
            start_new_session=True,
        )
        try:
            deadline = time.monotonic() + 10
            while not (self.path / "agent-accepted.json").exists():
                if time.monotonic() > deadline or proc.poll() is not None:
                    self.fail("fixture worker failed to record acceptance")
                time.sleep(0.02)
            replacement = Engine(self.e.conf, self.root)
            self.addCleanup(replacement.state.db.close)
            with patch.object(replacement, "discover", return_value=set()):
                replacement.tick()
                self.assertEqual(self.row()[0], "running")
                proc.kill()
                proc.wait(timeout=5)
                replacement.tick()
                self.assertEqual(self.row()[0], "uncertain")
                self.s.observe("p", 2, self.spec, "")
                self.assertIsNone(self.s.reserve(1, {("p", 2)}))
                ctl = [sys.executable, "-m", "halfwild", "--root", str(self.root)]
                explanation = subprocess.check_output(
                    [*ctl, "explain", "p", "1"], text=True
                )
                for term in ("worker exited", self.rid, "resolve", str(self.path)):
                    self.assertIn(term, explanation)
                subprocess.run(
                    [
                        *ctl,
                        "resolve",
                        self.rid,
                        "agent",
                        "--confirmed-absent",
                        "fixture process reaped and no reply or remote effects",
                    ],
                    check=True,
                )
                self.assertEqual(self.row()[0], "queued")
                self.assertIsNotNone(self.s.reserve(1, {("p", 2)}))
                self.assertTrue((self.path / "agent-accepted.json").exists())
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
