"""Several concurrent workers per project (max_workers), capped by the global slots."""

import collections
import concurrent.futures
import contextlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from halfwild import agents
from halfwild.__main__ import check_workers, running_summary
from halfwild.engine import Engine, birth, issue_tmp
from halfwild.state import State

REPO = Path(__file__).resolve().parent.parent
DAY = 86400
LIVE = "('reserved','accepted','uncertain')"


class Fixture:
    """A tracker: open issues with bodies and labels; closed ones are in done."""

    def __init__(self):
        self.data = {}
        self.done = set()

    def issues(self):
        return [
            dict(number=n, title=f"issue {n}", body=body, labels=list(labels))
            for n, (body, labels) in sorted(self.data.items())
            if n not in self.done
        ]

    def closed(self, n):
        return n in self.done

    def activity(self, n, since):
        return False


def live(db, project=None):
    query = f"select project,count(*) from runs where role='worker' and state in {LIVE} group by project"
    counts = dict(db.execute(query).fetchall())
    return counts.get(project, 0) if project else counts


class ReserveTests(unittest.TestCase):
    """The admission check inside reserve()'s immediate transaction."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.s = State(self.root)
        self.addCleanup(self.s.db.close)
        self.allowed = set()

    def job(self, project, n, priority=3, **spec):
        spec.setdefault("parallel", True)
        self.allowed.add((project, n))
        self.s.observe(project, n, dict(agent="demo", model="offline", priority=priority, **spec), "")

    def reserve_all(self, slots, caps, state=None):
        runs = []
        while rid := (state or self.s).reserve(slots, self.allowed, 1, caps):
            runs.append(rid)
        return runs

    def test_concurrency_up_to_the_project_limit(self):
        for n in range(1, 6):
            self.job("a", n)
        runs = self.reserve_all(8, {"a": 3})
        self.assertEqual(len(runs), 3)
        self.assertEqual(live(self.s.db, "a"), 3)
        issues = [r[0] for r in self.s.db.execute("select issue from runs order by created")]
        self.assertEqual(issues, [1, 2, 3])
        # One finishes: exactly one more is admitted.
        self.s.finish(runs[0], "done", {"reason": "handed off"})
        self.assertEqual(len(self.reserve_all(8, {"a": 3})), 1)
        self.assertEqual(live(self.s.db, "a"), 3)

    def test_default_is_one_worker_per_project(self):
        for project in ("a", "b"):
            for n in (1, 2):
                self.job(project, n)
        self.assertEqual(len(self.reserve_all(8, None)), 2)
        self.assertEqual(live(self.s.db), {"a": 1, "b": 1})
        # A project missing from the mapping also gets the default.
        self.job("c", 1)
        self.job("c", 2)
        self.assertEqual(len(self.reserve_all(8, {"a": 3})), 2)
        self.assertEqual(live(self.s.db), {"a": 2, "b": 1, "c": 1})

    def test_global_slots_cap_the_total(self):
        for project in ("a", "b"):
            for n in range(1, 6):
                self.job(project, n)
        self.assertEqual(len(self.reserve_all(4, {"a": 3, "b": 3})), 4)
        self.assertEqual(live(self.s.db), {"a": 2, "b": 2})

    def test_uncertain_run_keeps_its_slot(self):
        for n in (1, 2, 3):
            self.job("a", n)
        first, second = self.reserve_all(8, {"a": 2})
        self.s.finish(first, "uncertain", {"reason": "worker vanished"})
        self.assertEqual(self.reserve_all(8, {"a": 2}), [])
        self.s.finish(second, "done", {"reason": "handed off"})
        self.assertEqual(self.reserve_all(8, {"a": 2}), [])

    def test_a_busy_project_does_not_starve_the_others(self):
        # Project a has many low-numbered, urgent issues; b and c have one each.
        for n in range(1, 10):
            self.job("a", n, priority=1)
        self.job("b", 50)
        self.job("c", 60, priority=5)
        runs = self.reserve_all(4, {"a": 3, "b": 3, "c": 3})
        self.assertEqual(live(self.s.db), {"a": 2, "b": 1, "c": 1})
        order = [tuple(r) for r in self.s.db.execute("select project,issue from runs order by created")]
        # Every project's first worker comes before any project's second.
        self.assertEqual(order[:3], [("a", 1), ("b", 50), ("c", 60)])
        self.assertEqual(order[3], ("a", 2))
        self.assertEqual(len(runs), 4)

    def test_priority_orders_projects_with_equal_running_counts(self):
        self.job("a", 1, priority=3)
        self.job("b", 9, priority=1)
        runs = self.reserve_all(1, {"a": 2, "b": 2})
        self.assertEqual(
            self.s.db.execute("select project from runs where id=?", (runs[0],)).fetchone()[0], "b"
        )

    def test_route_hold_waits_per_issue(self):
        held = dict(key="held-route", auth_key="held-login")
        free = dict(key="free-route", auth_key="free-login")
        self.job("a", 1, routing=held)
        self.job("a", 2, routing=free)
        self.job("a", 3, routing=free)
        self.s.db.execute("insert into route_holds values('held-login','usage limit',?)", (time.time() + 600,))
        self.reserve_all(8, {"a": 3})
        self.assertEqual(
            sorted(r[0] for r in self.s.db.execute("select issue from runs")), [2, 3]
        )
        self.assertEqual(self.s.db.execute("select phase from jobs where issue=1").fetchone()[0], "queued")

    def test_consultants_keep_their_own_slots(self):
        for n in (1, 2, 3):
            self.job("a", n)
        self.job("a", 4, role="consultant")
        self.job("a", 5, role="consultant")
        self.reserve_all(2, {"a": 2})
        roles = collections.Counter(r[0] for r in self.s.db.execute("select role from runs"))
        self.assertEqual(roles, {"worker": 2, "consultant": 1})

    def test_racing_reservations_never_exceed_either_limit(self):
        for project in ("a", "b", "c"):
            for n in range(1, 8):
                self.job(project, n)
        caps = {"a": 3, "b": 2, "c": 1}

        def reserve(_):
            s = State(self.root)
            try:
                got = []
                while rid := s.reserve(5, self.allowed, 1, caps):
                    got.append(rid)
                return got
            finally:
                s.db.close()

        with concurrent.futures.ThreadPoolExecutor(8) as pool:
            runs = [r for batch in pool.map(reserve, range(16)) for r in batch]
        self.assertEqual(len(runs), 5)
        counts = live(self.s.db)
        self.assertEqual(sum(counts.values()), 5)
        for project, cap in caps.items():
            self.assertLessEqual(counts.get(project, 0), cap)
        # No issue was reserved twice.
        self.assertEqual(
            self.s.db.execute("select count(distinct project||'#'||issue) from runs").fetchone()[0], 5
        )


class EngineTests(unittest.TestCase):
    """Ticks with a fake tracker: dependencies, pause, recovery, cleanup, restarts."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "state"
        self.trackers = {n: Fixture() for n in ("a", "b")}
        self.conf = dict(
            slots=4,
            projects={
                "a": dict(repo="a", agent="codex", max_workers=3),
                "b": dict(repo="b", agent="codex"),
            },
            agents=dict(codex=dict(model="m")),
        )
        mock = patch("halfwild.engine.Tracker", side_effect=lambda p: self.trackers[p["repo"]])
        mock.start()
        self.addCleanup(mock.stop)
        self.engine()

    def engine(self):
        if getattr(self, "e", None):
            self.e.state.db.close()
        self.e = Engine(self.conf, self.root)
        self.db = self.e.state.db
        self.started = []
        self.e.start = self.started.append
        self.addCleanup(self.e.state.db.close)

    def issue(self, project, n, body="", labels=()):
        self.trackers[project].data[n] = (body, [*labels, "halfwild:parallel"])

    def running(self, project):
        return sorted(
            r[0] for r in self.db.execute(
                f"select issue from runs where project=? and role='worker' and state in {LIVE}", (project,)
            )
        )

    def run_of(self, project, n):
        return self.db.execute("select run from jobs where project=? and issue=?", (project, n)).fetchone()[0]

    def close(self, project, n):
        rid = self.run_of(project, n)
        self.e.state.finish(rid, "done", {"reason": "handed off"})
        self.trackers[project].done.add(n)

    def test_tick_admits_up_to_max_workers_and_settings_apply_live(self):
        for n in range(1, 6):
            self.issue("a", n)
        self.issue("b", 1)
        self.issue("b", 2)
        self.e.tick()
        self.assertEqual(self.running("a"), [1, 2, 3])
        self.assertEqual(self.running("b"), [1])
        self.assertEqual(len(self.started), 4)
        # A lower limit lets running turns finish and admits nothing new.
        conf = json.loads(json.dumps(self.conf))
        conf["projects"]["a"]["max_workers"] = 1
        conf["slots"] = 8
        self.e.configure(conf)
        self.close("a", 1)
        self.e.tick()
        self.assertEqual(self.running("a"), [2, 3])
        self.assertEqual(self.running("b"), [1])

    def test_untagged_is_exclusive_and_label_changes_wait_for_next_turn(self):
        a = self.trackers["a"].data
        a[1] = ("", [])
        self.issue("a", 2)
        self.issue("a", 3)
        self.e.tick()
        self.assertEqual(self.running("a"), [1])
        self.issue("a", 1)  # cannot retroactively opt a running turn in
        self.e.tick()
        self.assertEqual(self.running("a"), [1])
        self.close("a", 1)
        self.e.tick()
        self.assertEqual(self.running("a"), [2, 3])
        a[2] = ("", [])
        self.e.state.finish(self.run_of("a", 2), "continue", {"checkpoint": "integrate"})
        self.issue("a", 4)
        self.e.tick()
        self.assertEqual(self.running("a"), [3])  # drain for exclusive issue 2
        self.close("a", 3)
        self.e.tick()
        self.assertEqual(self.running("a"), [2])
        self.close("a", 2)
        self.e.tick()
        self.assertEqual(self.running("a"), [4])

    def test_cap_alone_cannot_admit_concurrent_work(self):
        self.trackers["a"].data = {1: ("", []), 2: ("", ["parallel"])}
        self.e.tick()
        self.assertEqual(self.running("a"), [1])

    def test_dependencies_still_serialise(self):
        self.issue("a", 1)
        self.issue("a", 2, "Depends on: #1")
        self.issue("a", 3, "Depends on: #2")
        self.e.tick()
        self.assertEqual(self.running("a"), [1])
        self.e.tick()
        self.assertEqual(self.running("a"), [1])
        self.close("a", 1)
        self.e.tick()
        self.assertEqual(self.running("a"), [2])
        self.close("a", 2)
        self.e.tick()
        self.assertEqual(self.running("a"), [3])

    def test_timed_wait_and_hold_are_per_issue(self):
        for n in (1, 2, 3):
            self.issue("a", n)
        self.issue("a", 4, labels=["halfwild:blocked"])
        self.e.discover()
        self.e.state.wait("a", 1, time.time() + 3600, "billing window")
        self.e.tick()
        self.assertEqual(self.running("a"), [2, 3])
        self.assertEqual(self.db.execute("select phase from jobs where issue=4").fetchone()[0], "waiting")

    def test_pause_stops_new_admissions_for_the_whole_project(self):
        for n in range(1, 6):
            self.issue("a", n)
        self.issue("b", 1)
        self.e.tick()
        self.assertEqual(self.running("a"), [1, 2, 3])
        self.e.state.pause("a", "maintenance")
        self.close("a", 1)
        self.e.tick()
        # Running turns continue; no new turn starts for a.
        self.assertEqual(self.running("a"), [2, 3])
        self.issue("b", 2)
        self.close("b", 1)
        self.e.tick()
        self.assertEqual(self.running("b"), [2])
        self.e.state.resume("a")
        self.e.tick()
        self.assertEqual(self.running("a"), [2, 3, 4])

    def test_recovery_with_several_owners_and_a_restart(self):
        for n in range(1, 6):
            self.issue("a", n)
        self.e.tick()
        owners = {}
        sleepers = []
        for n in (1, 2, 3):
            rid = self.run_of("a", n)
            proc = subprocess.Popen(["sleep", "60"])
            sleepers.append(proc)
            self.addCleanup(proc.wait)
            self.addCleanup(proc.kill)
            self.assertTrue(self.e.state.claim(rid, proc.pid, birth(proc.pid)))
            owners[n] = rid
        # Worker 2 completed and saved its status before dying; the controller restarts.
        run2 = self.root / "runs" / owners[2]
        run2.mkdir(parents=True)
        (run2 / "assignment.json").write_text(json.dumps({"spec": {"number": 2, "title": "issue 2", "body": ""}, "project": {}}))
        (run2 / "reply.json").write_text(json.dumps({"status": "done"}))
        sleepers[1].kill()
        sleepers[1].wait()
        self.engine()
        with patch.object(self.e, "spawn", side_effect=AssertionError("duplicate worker")):
            self.e.tick()
        # Owners 1 and 3 are still accepted with their PIDs; 2's status was recorded once;
        # its slot went to issue 4, so the project is back at its limit.
        for n in (1, 3):
            row = self.db.execute("select state,pid from runs where id=?", (owners[n],)).fetchone()
            self.assertEqual(tuple(row), ("accepted", sleepers[n - 1].pid))
        self.assertEqual(self.db.execute("select phase from jobs where issue=2").fetchone()[0], "handed_off")
        self.assertEqual(self.running("a"), [1, 3, 4])
        # Worker 3 disappears without a status: uncertain, keeps its slot, no new turn.
        sleepers[2].kill()
        sleepers[2].wait()
        self.e.tick()
        self.assertEqual(self.db.execute("select phase from jobs where issue=3").fetchone()[0], "uncertain")
        self.assertEqual(self.running("a"), [1, 3, 4])

    def test_cleanup_of_one_issue_leaves_its_running_siblings_alone(self):
        for n in (1, 2):
            self.issue("a", n)
        self.e.tick()
        for n in (1, 2):
            tmp = issue_tmp(self.root, "a", n)
            tmp.mkdir(parents=True)
            (tmp / "f").write_text("x")
            work = self.e.workspace("a", n)
            work.mkdir(parents=True)
            (work / "f").write_text("x")
        self.close("a", 1)
        self.e.tick()
        self.db.execute("update jobs set closed_at=? where issue=1", (time.time() - 30 * DAY,))
        with contextlib.redirect_stderr(io.StringIO()):
            self.e.tick()
        self.assertFalse(issue_tmp(self.root, "a", 1).exists())
        self.assertFalse(self.e.workspace("a", 1).exists())
        self.assertTrue((issue_tmp(self.root, "a", 2) / "f").exists())
        self.assertTrue((self.e.workspace("a", 2) / "f").exists())
        self.assertTrue((self.root / "tmp" / "a").is_dir())

    def test_scheduler_backlog_with_restarts(self):
        caps = {"a": 3, "b": 2}
        self.conf["projects"]["b"]["max_workers"] = 2
        self.conf["slots"] = 4
        self.engine()
        for name in ("a", "b"):
            for n in range(1, 16):
                self.issue(name, n, "Depends on: #4" if n == 5 else "", [f"priority:{n % 3}"])
        completed = set()
        peak = collections.Counter()
        for tick in range(60):
            if tick in (3, 7):
                self.engine()
            self.e.tick()
            counts = live(self.db)
            self.assertLessEqual(sum(counts.values()), 4)
            for name, cap in caps.items():
                self.assertLessEqual(counts.get(name, 0), cap)
                peak[name] = max(peak[name], counts.get(name, 0))
            # Finish the oldest live run of each project per tick.
            for name in caps:
                row = self.db.execute(
                    f"select issue from runs where project=? and state in {LIVE} order by created limit 1", (name,)
                ).fetchone()
                if row:
                    if row[0] == 5:
                        self.assertIn((name, 4), completed)
                    self.close(name, row[0])
                    completed.add((name, row[0]))
            if len(completed) == 30:
                break
        self.assertEqual(len(completed), 30)
        self.assertEqual(dict(peak), {"a": 2, "b": 2})  # 4 slots, shared fairly

    def test_invalid_max_workers_is_rejected(self):
        for bad in (0, 4, 65, "2", True, 1.5):
            conf = json.loads(json.dumps(self.conf))
            conf["projects"]["a"]["max_workers"] = bad
            with self.assertRaises(ValueError, msg=bad):
                self.e.configure(conf)

    def test_status_summary_and_doctor(self):
        for n in range(1, 4):
            self.issue("a", n)
        self.e.tick()
        self.assertEqual(running_summary(self.conf, self.e.state), "Running: 3/4 slots; a 3/3, b 0/1")
        lines = []
        check_workers(self.conf, self.e.state, lambda ok, label, detail="": lines.append((ok, label, detail)))
        self.assertEqual(lines, [(True, "workers", "slots 4, consultant_slots 1; max_workers: a 3 (3 running), b 1")])
        bad = dict(self.conf, projects={"a": {"max_workers": 0}})
        lines.clear()
        check_workers(bad, self.e.state, lambda ok, label, detail="": lines.append((ok, label, detail)))
        self.assertFalse(lines[0][0])


V6 = """
CREATE TABLE jobs(project TEXT, issue INTEGER, phase TEXT, reason TEXT,
  spec TEXT, waits TEXT DEFAULT '[]', run TEXT, checkpoint TEXT DEFAULT '',
  turns INTEGER NOT NULL DEFAULT 0, turn_ended REAL, seen TEXT, closed_at REAL, not_before REAL,
  PRIMARY KEY(project,issue));
CREATE TABLE runs(id TEXT PRIMARY KEY, project TEXT, issue INTEGER,
  agent TEXT, model TEXT, state TEXT, pid INTEGER, birth TEXT, created REAL, result TEXT,
  role TEXT NOT NULL DEFAULT 'worker');
CREATE UNIQUE INDEX project_slot on runs(project)
  where role='worker' and state in ('reserved','accepted','uncertain');
PRAGMA user_version=6;
"""

# What 0.12 and earlier run at every start.
OLD_INDEX = """create unique index if not exists project_slot on runs(project)
               where role='worker' and state in ('reserved','accepted','uncertain')"""


class MigrationTests(unittest.TestCase):
    def test_from_schema_6_with_a_live_run(self):
        with tempfile.TemporaryDirectory() as d:
            prev = sqlite3.connect(Path(d) / "halfwild.sqlite")
            prev.executescript(V6)
            spec = json.dumps({"agent": "codex", "model": "m", "priority": 3})
            prev.execute("insert into jobs(project,issue,phase,reason,spec,run) values('a',1,'running','',?,'live')", (spec,))
            for n in (2, 3, 4):
                prev.execute("insert into jobs(project,issue,phase,reason,spec) values('a',?,'queued','',?)", (n, spec))
            prev.execute("insert into runs values('live','a',1,'codex','m','accepted',4242,'boot/1',1.0,null,'worker')")
            prev.commit()
            with self.assertRaises(sqlite3.IntegrityError):  # the old rule, before migrating
                prev.execute("insert into runs values('x','a',2,'codex','m','reserved',null,null,2.0,null,'worker')")
            prev.close()

            s = State(d)
            self.assertEqual(s.db.execute("pragma user_version").fetchone()[0], 8)
            self.assertEqual(len(list(Path(d).glob("halfwild.sqlite.bak-v6-*"))), 1)
            index = {r["name"]: r["unique"] for r in s.db.execute("pragma index_list(runs)")}
            self.assertEqual(index.get("project_slot"), 0)
            row = s.db.execute("select state,pid,birth from runs where id='live'").fetchone()
            self.assertEqual(tuple(row), ("accepted", 4242, "boot/1"))
            allowed = {("a", n) for n in (2, 3, 4)}
            for _, n in allowed:
                s.observe("a", n, dict(json.loads(spec), parallel=True), "")
            # An older worker did not agree to run in parallel.
            self.assertIsNone(s.reserve(4, allowed, 1, {"a": 3}))
            s.finish("live", "done", {"reason": "handed off"})
            self.assertIsNotNone(s.reserve(4, allowed, 1, {"a": 3}))
            self.assertIsNotNone(s.reserve(4, allowed, 1, {"a": 3}))
            self.assertIsNotNone(s.reserve(4, allowed, 1, {"a": 3}))
            self.assertIsNone(s.reserve(4, allowed, 1, {"a": 3}))
            self.assertEqual(live(s.db, "a"), 3)

            # Downgrade: an older release's start-up statement is a no-op now.
            s.db.execute(OLD_INDEX)
            s.db.execute("pragma user_version=6")
            s.db.close()
            # Reopening (again at 8) is idempotent and keeps the live rows.
            s = State(d)
            self.assertEqual(s.db.execute("pragma user_version").fetchone()[0], 8)
            self.assertEqual(live(s.db, "a"), 3)
            s.db.close()

    def test_fresh_database(self):
        with tempfile.TemporaryDirectory() as d:
            s = State(d)
            index = {r["name"]: r["unique"] for r in s.db.execute("pragma index_list(runs)")}
            self.assertEqual(index.get("project_slot"), 0)
            self.assertEqual(list(Path(d).glob("halfwild.sqlite.bak-*")), [])
            s.db.close()


# Runs one real worker process with a fake agent CLI (see test_tmpdir.py).
LAUNCH = """
import sys
from unittest.mock import patch
from halfwild import agents
from halfwild.engine import worker
with patch.object(agents, "invocation", lambda kind, cfg, *a, **k: cfg["command"]):
    worker(sys.argv[1], sys.argv[2])
"""

AGENT = """
import json, os, pathlib, time
tmp = pathlib.Path(os.environ["TMPDIR"])
(tmp / "mine").write_text(os.environ["HALFWILD_ISSUE"])
time.sleep(1.0)  # overlap with the sibling worker
pathlib.Path(os.environ["HALFWILD_RUN_DIR"], "seen.json").write_text(json.dumps({
    "tmp": str(tmp), "cwd": os.getcwd(), "issue": os.environ["HALFWILD_ISSUE"],
    "files": sorted(p.name for p in tmp.iterdir()), "mine": (tmp / "mine").read_text()}))
print(json.dumps({"type": "thread.started", "thread_id": "t" + os.environ["HALFWILD_ISSUE"]}))
print(json.dumps({"item": {"type": "agent_message", "text": '{"status":"done"}'}}))
"""


class ConcurrentWorkerProcesses(unittest.TestCase):
    def test_two_workers_of_one_project_have_separate_clone_branch_tmp_and_run(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d) / "state"
            conf = dict(
                slots=4,
                projects={"a": dict(repo="o/r", agent="codex", max_workers=2)},
                agents=dict(codex=dict(model="m", command=[sys.executable, "-c", AGENT])),
            )
            tracker = Fixture()
            tracker.data = {n: ("", ["halfwild:parallel"]) for n in (1, 2)}

            def prepare(work, tracker, base, branch):
                Path(work).mkdir(parents=True)
                (Path(work) / "BRANCH").write_text(branch)

            spawned = []
            with patch("halfwild.engine.Tracker", return_value=tracker), \
                    patch("halfwild.engine.gitops.prepare", prepare), \
                    patch.object(Engine, "spawn", lambda self, rid: spawned.append(rid)):
                e = Engine(conf, root)
                self.addCleanup(e.state.db.close)
                e.tick()
            self.assertEqual(len(spawned), 2)
            env = dict(os.environ, PYTHONPATH=str(REPO))
            procs = [
                subprocess.Popen([sys.executable, "-c", LAUNCH, str(root), rid], env=env)
                for rid in spawned
            ]
            for p in procs:
                self.assertEqual(p.wait(timeout=60), 0)
            seen = {}
            for rid in spawned:
                assignment = json.loads((root / "runs" / rid / "assignment.json").read_text())
                info = json.loads((root / "runs" / rid / "seen.json").read_text())
                seen[info["issue"]] = (info, assignment, rid)
            self.assertEqual(set(seen), {"1", "2"})
            for n, (info, assignment, rid) in seen.items():
                self.assertEqual(info["tmp"], str(root / "tmp" / "a" / n))
                self.assertEqual(info["files"], ["mine"])
                self.assertEqual(info["mine"], n)
                self.assertEqual(info["cwd"], str(root / "workspaces" / "a" / n))
                self.assertEqual(assignment["branch"], f"halfwild/{n}")
                self.assertEqual((Path(info["cwd"]) / "BRANCH").read_text(), f"halfwild/{n}")
                self.assertIn("Do not merge, deploy", (root / "runs" / rid / "request.txt").read_text())
            phases = dict(e.state.db.execute("select issue,phase from jobs"))
            self.assertEqual(phases, {1: "handed_off", 2: "handed_off"})
            sessions = dict(e.state.db.execute("select issue,session from agent_sessions"))
            self.assertEqual(sessions, {1: "t1", 2: "t2"})


if __name__ == "__main__":
    unittest.main()
