"""Per-issue temporary directories: TMPDIR for every turn, kept across turns, removed on close."""

import contextlib
import io
import json
import os
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from halfwild import agents
from halfwild.__main__ import check_tmp
from halfwild.engine import Engine, ensure_issue_tmp, issue_tmp, remove_issue_tmp, worker

# A fake agent CLI: records its temporary-directory variables, keeps a file in
# $TMPDIR, reports whether the previous turn's file was still there.
SCRIPT = """
import json, os, pathlib
tmp = pathlib.Path(os.environ["TMPDIR"])
seen = (tmp / "venv-marker").exists()
(tmp / "venv-marker").write_text("x")
pathlib.Path(os.environ["HALFWILD_RUN_DIR"], "env.json").write_text(json.dumps(
    {k: os.environ.get(k) for k in ("TMPDIR", "TMP", "TEMP")} | {"seen": seen}))
print(json.dumps({"type": "thread.started", "thread_id": "t"}))
print(json.dumps({"item": {"type": "agent_message", "text": '{"status":"continue","checkpoint":"c"}'}}))
"""


def plain(kind, cfg, model, rid, request_file, **kw):
    return cfg["command"]


class TmpDirTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "state"
        self.e = Engine(
            {"projects": {"p": {"repo": "o/r"}},
             "agents": {"codex": {"command": [sys.executable, "-c", SCRIPT]}}},
            self.root,
        )
        self.s = self.e.state
        self.addCleanup(self.s.db.close)
        self.spec = dict(agent="codex", number=7, model="m", priority=1, title="t", body="")
        self.s.observe("p", 7, self.spec, "")
        self.work = Path(tmp.name) / "work"
        self.work.mkdir()

    def turn(self):
        rid = self.s.reserve(1, {("p", 7)})
        self.assertIsNotNone(rid)
        path = self.root / "runs" / rid
        path.mkdir(parents=True)
        (path / "assignment.json").write_text(json.dumps(dict(
            project={}, spec=self.spec, repo="o/r", base="main", branch="halfwild/7",
            project_name="p", workspace=str(self.work),
            agent_config=self.e.conf["agents"]["codex"])))
        with patch.object(agents, "invocation", plain):
            worker(self.root, rid)
        return json.loads((path / "env.json").read_text())

    def phase(self):
        return self.s.db.execute("select phase from jobs where issue=7").fetchone()[0]

    def close_on_tracker(self):
        tracker = Mock()
        tracker.issues.return_value = []
        tracker.closed.return_value = True
        with patch("halfwild.engine.Tracker", return_value=tracker):
            self.e.discover()
        self.assertEqual(self.phase(), "done")

    def test_turn_gets_private_tmpdir_that_persists_across_turns(self):
        expected = str(self.root / "tmp" / "p" / "7")
        first = self.turn()
        self.assertEqual((first["TMPDIR"], first["TMP"], first["TEMP"]), (expected,) * 3)
        self.assertFalse(first["seen"])
        self.assertEqual(stat.S_IMODE(os.stat(expected).st_mode), 0o700)
        self.assertEqual(self.phase(), "queued")
        second = self.turn()
        self.assertEqual(second["TMPDIR"], expected)
        self.assertTrue(second["seen"])

    def test_removed_when_the_issue_is_closed(self):
        self.turn()
        tmp = issue_tmp(self.root, "p", 7)
        self.close_on_tracker()
        self.e.clean_workspaces()
        self.assertFalse(tmp.exists())
        self.assertTrue((self.root / "tmp" / "p").is_dir())

    def test_kept_while_held_waiting_or_queued(self):
        self.turn()
        tmp = issue_tmp(self.root, "p", 7)
        for phase in ("queued", "held", "waiting", "handed_off"):
            self.s.db.execute("update jobs set phase=?", (phase,))
            self.e.clean_workspaces()
            self.assertTrue((tmp / "venv-marker").exists(), phase)

    def test_kept_while_a_run_is_live(self):
        self.turn()
        tmp = issue_tmp(self.root, "p", 7)
        rid = self.s.reserve(1, {("p", 7)})
        self.s.db.execute("update jobs set phase='done',closed_at=? where issue=7", (time.time(),))
        self.e.clean_workspaces()
        self.assertTrue(tmp.exists())
        self.s.finish(rid, "failed", {"reason": "x"})
        self.s.db.execute("update jobs set phase='done' where issue=7")
        self.e.clean_workspaces()
        self.assertFalse(tmp.exists())

    def test_symlinks_are_never_followed(self):
        outside = self.root.parent / "outside"
        outside.mkdir()
        (outside / "keep").write_text("x")
        # The issue directory itself is a link: the link goes, the target stays.
        (self.root / "tmp" / "p").mkdir(parents=True)
        issue_tmp(self.root, "p", 7).symlink_to(outside)
        self.assertTrue(remove_issue_tmp(self.root, "p", 7))
        self.assertTrue((outside / "keep").exists())
        # A link inside the tree is removed, not descended into.
        tmp = ensure_issue_tmp(self.root, "p", 7)
        (tmp / "link").symlink_to(outside)
        self.assertTrue(remove_issue_tmp(self.root, "p", 7))
        self.assertTrue((outside / "keep").exists())
        # A linked project directory is neither used nor cleaned.
        (self.root / "tmp" / "p").rmdir()
        (self.root / "tmp" / "p").symlink_to(outside)
        (outside / "7").mkdir()
        self.assertFalse(remove_issue_tmp(self.root, "p", 7))
        self.assertTrue((outside / "7").exists())
        with self.assertRaises(RuntimeError):
            ensure_issue_tmp(self.root, "p", 7)

    def test_paths_stay_inside_the_tmp_root(self):
        for name in ("..", ".", "", "a/b", "../x"):
            with self.assertRaises(ValueError):
                issue_tmp(self.root, name, 1)
        with self.assertRaises(ValueError):
            issue_tmp(self.root, "p", "../1")

    def test_doctor_reports_size_and_orphans(self):
        self.turn()
        ensure_issue_tmp(self.root, "gone", 3)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            check_tmp(self.e.conf, self.s)
        self.assertIn("in 2 issue dir(s); 1 orphaned: gone#3", out.getvalue())

    def test_prompt_asks_for_tmpdir(self):
        text = agents.prompt(dict(number=1, title="t", description="d", repo="o/r", branch="b", base="main"))
        self.assertIn("$TMPDIR", text)
        self.assertIn("never in hard-coded /tmp paths", text)


if __name__ == "__main__":
    unittest.main()
