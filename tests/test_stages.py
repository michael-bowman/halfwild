"""Staged scheduling on the real dispatcher, fake tracker and offline data."""
import hashlib
import json
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from halfwild import agents, snapshot, stages
from halfwild.engine import Engine, finish_reply, worker

P = "halfwild:parallel"
R = "halfwild:release"
M = "halfwild:measurement"
S = "halfwild:snapshot:compare"
C = "halfwild:lane:coverage"
G = "halfwild:lane:reports"


class StageTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.p = dict(repo="a/b", tracker="gitlab", max_workers=3,
                      default_profile="x", enabled_profiles=["x"], staged_dispatch=True)
        self.conf = dict(projects={"p": self.p}, profiles={"x": dict(adapter="codex", model="x", auth="a")},
                         auth_profiles={"a": {"profile": "/nonexistent"}}, agents={"codex": {}})
        self.e = Engine(self.conf, self.root)
        self.s = self.e.state
        self.addCleanup(self.s.db.close)
        self.issues = {}
        self.tracker = Mock()
        self.tracker.issues.side_effect = lambda: (
            dict(number=i, title="test", body="", labels=labels) for i, labels in self.issues.items()
        )
        self.tracker.closed.return_value = False
        t = patch("halfwild.engine.Tracker", return_value=self.tracker)
        t.start()
        self.addCleanup(t.stop)
        self.tracker.activity.return_value = True
        self.script = self.root / "job.py"
        self.src = self.root / "input"
        self.src.write_bytes(b"private fixture")
        self.recipe("print('{}')")

    def recipe(self, source):
        self.script.write_text(source)
        self.p["snapshots"] = {"compare": dict(issue=4, script=str(self.script), input=str(self.src),
            script_sha256=hashlib.sha256(self.script.read_bytes()).hexdigest(),
            input_sha256=hashlib.sha256(self.src.read_bytes()).hexdigest())}
        stages.configure(self.p)
        return self.p["snapshots"]["compare"]

    def take(self, expected, cap=3, slots=6):
        rid = self.s.reserve(slots, self.e.discover(), 1, {"p": cap})
        if expected is None:
            self.assertIsNone(rid)
        else:
            self.assertIsNotNone(rid)
            self.assertEqual(self.s.db.execute("select issue from runs where id=?", (rid,)).fetchone()[0], expected)
        return rid

    def finish(self, rid, reply=None):
        row = self.s.db.execute("select issue,spec from jobs where run=?", (rid,)).fetchone()
        finish_reply(self.s, rid, dict(spec=json.loads(row["spec"]), project_name="p"), reply or {"status":"done"})
        if not reply:
            del self.issues[row["issue"]]

    def test_missing_lane_priority_spare_and_age(self):
        self.issues = {1:[P,C], 2:[P,C], 3:[P,G], 4:[P,"priority:5"]}
        self.take(1)
        self.take(3)
        self.take(2)
        self.take(None)
        self.s.db.execute("update jobs set spec=json_set(spec,'$.ready_since',1) where issue=4")
        self.issues[5] = [P, "priority:0"]
        self.finish(self.s.db.execute("select run from jobs where issue=1").fetchone()[0])
        self.take(4)

    def test_writer_drain_then_one_parallel_wave(self):
        self.issues = {1:[P]}
        rid = self.take(1)
        self.issues.update({2:[R],3:[P],4:[P],5:[P],6:[P],7:[R]})
        self.take(None)
        self.finish(rid)
        self.finish(self.take(2))
        a,b,c = [self.take(i) for i in (3,4,5)]
        self.finish(a)
        self.take(None)
        self.finish(b)
        self.finish(c)
        self.take(7)

    def test_urgent_drains_even_frozen(self):
        self.issues = {1:[R],4:[P,S],9:["halfwild:urgent"]}
        self.take(9)
        self.take(None)

    def test_exclusive_and_release_are_distinct(self):
        self.issues = {1:[],2:[R],4:[P,S]}
        a = self.take(1)
        self.take(None)
        self.finish(a)
        self.take(4)
        self.take(2)
        self.take(None)

    def test_release_can_only_overlap_pinned_snapshot(self):
        self.issues = {1:[R],2:[P],3:[P,"halfwild:verify"],4:[P,S]}
        a = self.take(1)
        self.issues[1] = [P]  # reservation never changes
        self.take(None,slots=1)
        self.take(None,cap=1)
        self.take(4)
        self.take(None)
        self.s.finish(a,"uncertain",{"reason":"lost"})
        self.take(None)

    def test_legacy_turn_or_uncertainty_blocks_snapshot(self):
        self.p["staged_dispatch"] = False
        self.issues = {1:[]}
        rid = self.take(1)
        self.p["staged_dispatch"] = True
        self.issues.update({2:[P],4:[P,S]})
        self.take(None)
        self.s.finish(rid,"uncertain",{"reason":"lost"})
        self.take(None)

    def test_release_cannot_run_with_prepare(self):
        self.issues = {3:[P, "halfwild:verify"]}
        self.take(3)
        self.issues[1] = [R]
        self.take(None)

    def test_measurement_skips_activity_even_after_restart(self):
        self.issues = {1:[P,M]}
        self.finish(self.take(1),dict(status="continue",not_before="+2h",checkpoint="evidence"))
        other = Engine(self.conf, self.root)
        try:
            self.assertEqual(other.discover(),set())
            self.tracker.activity.assert_not_called()
            self.s.db.execute("update jobs set not_before=1")
            self.issues[1].append("halfwild:blocked")
            self.take(None)
            self.issues[1].pop()
            self.take(1)
        finally:
            other.state.db.close()

    def test_owner_requeue_and_conversation_wait(self):
        self.issues = {1:[P,M]}
        self.finish(self.take(1),dict(status="continue",not_before="+2h"))
        self.take(None)
        self.s.requeue("p",1,"owner decision")
        self.finish(self.take(1),dict(status="blocked",reason="decision"))
        self.take(1)

    def test_normal_timed_wait_still_wakes(self):
        self.issues = {1:[P]}
        self.finish(self.take(1),dict(status="continue",not_before="+2h"))
        self.take(1)

    def test_wrong_issue_ambiguous_and_unknown_labels(self):
        self.issues = {1:[P,S],2:[P,R],3:[C,G],4:[P,"halfwild:snapshot:unknown"],
                       5:["halfwild:verify"],6:[R,"halfwild:urgent"]}
        self.take(None)
        self.assertEqual(self.s.db.execute("select count(*) from jobs where phase='waiting'").fetchone()[0],6)

    def test_dependency_and_hold_block_snapshot(self):
        self.issues = {4:[P,S,"halfwild:blocked"]}
        self.take(None)
        self.issues[4].pop()
        self.s.db.execute("update jobs set waits='[18]'")
        self.take(None)

    def test_no_cli_on_failed_snapshot_or_changed_input(self):
        self.issues = {4:[P,S]}
        self.src.write_bytes(b"changed")
        self.run_frozen(self.take(4))
        self.assertEqual(self.s.db.execute("select phase from jobs").fetchone()[0],"held")
        self.assertFalse(self.s.db.execute("select receipt from dispatches").fetchone()[0])

    def run_frozen(self,rid):
        with patch.object(self.e,"spawn"), patch("halfwild.engine.gitops.prepare") as git, \
                patch("halfwild.agents.run_agent") as cli:
            self.e.start(rid)
            with patch("halfwild.engine.State", return_value=self.s):
                worker(self.root, rid)
            git.assert_not_called()
            cli.assert_not_called()

    def test_snapshot_then_resume_with_checkpoint(self):
        self.issues = {4:[P,S]}
        rid = self.take(4)
        with patch("halfwild.snapshot.execute",return_value="result.json"):
            self.run_frozen(rid)
        self.assertIsNone(self.s.db.execute("select * from job_routes").fetchone())
        self.assertEqual(self.s.worker_turns("p",4),1)
        self.assertEqual(self.s.db.execute("select receipt from dispatches").fetchone()[0],"compare")
        self.take(4)
        raw, ck = self.s.db.execute("select spec,checkpoint from jobs").fetchone()
        self.assertIn("result.json",ck)
        self.assertEqual(json.loads(raw)["stage"],"prepare")

    def test_prompt_follows_stage(self):
        msg = agents.prompt(dict(number=1,repo="r",branch="b",base="m",title="t",
                                 stage="verify",parallel=True,measurement=True))
        self.assertIn("halfwild:release",msg)
        self.assertIn("ignore routine comments",msg)

    @unittest.skipUnless(shutil.which("bwrap") and Path("/usr/lib64").exists(), "Linux bubblewrap")
    def test_real_isolation(self):
        try:
            subprocess.run(snapshot.PREFIX+["--","/usr/bin/python3","-ISB","-c","pass"],
                           check=True,capture_output=True)
        except subprocess.CalledProcessError:
            self.skipTest("host disallows user namespaces")
        task = self.recipe("""import sys, os, socket, json
assert not set(os.environ) - {'PWD','LC_CTYPE'}
assert not any(os.path.exists('/'+d) for d in ('proc','home','tmp','run','etc','root','sys'))
try: open('/test','w')
except OSError: pass
else: raise AssertionError()
assert not any(n != 'lo' for _,n in socket.if_nameindex())
assert sys.stdin.read()=='private fixture'
print(json.dumps({'isolated':True}))
""")
        self.assertEqual(json.loads(snapshot.execute(task,self.root,20).read_text()),{"isolated":True})

    def test_ready_time_survives_discovery_resets_after_turn(self):
        self.issues = {1:[P,C]}
        def stamp():
            self.e.discover()
            return self.s.db.execute("select json_extract(spec,'$.ready_since') from jobs").fetchone()[0]
        old = stamp()
        self.assertEqual(old, stamp())
        self.finish(self.take(1),{"status":"continue"})
        self.assertIsNone(self.s.reserve(3,{("p",1)}))
        self.assertGreater(stamp(),old)

    def test_urgent_cannot_overlap_snapshot(self):
        self.issues = {4:[P,S]}
        rid = self.take(4)
        self.issues[1] = ["halfwild:urgent"]
        self.take(None)
        self.finish(rid)
        self.take(1)

    def test_snapshot_obeys_turn_budget_and_route_holds(self):
        self.issues = {4:[P,S,"halfwild:turns:1"]}
        with patch("halfwild.snapshot.execute",return_value="test"):
            self.run_frozen(self.take(4))
        self.take(None)
        self.assertEqual(self.s.worker_turns("p",4),1)

    def test_auth_hold_does_not_drain_readers(self):
        self.issues = {1:[R]}
        self.e.discover()
        key = self.s.db.execute("select json_extract(spec,'$.routing.key') from jobs").fetchone()[0]
        self.s.db.execute("insert into route_holds values(?,?,null)",(key,"blocked"))
        self.issues[4] = [P,S]
        self.take(4)
        self.take(None)
