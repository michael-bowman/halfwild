"""Operator policy and replay of accepted writes, without remote model credentials."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from halfwild.engine import Engine
from halfwild.tracker import Tracker


class MergePolicy(unittest.TestCase):
    def review(self):
        return dict(
            head=dict(sha="verified"),
            base=dict(ref="main"),
            state="open",
            draft=False,
            mergeable=True,
            mergeable_state="clean",
        )

    def test_github_gates(self):
        t = object.__new__(Tracker)
        t.gh = True
        review = self.review()

        def verify(p):
            t.check_merge("/pulls/1", review, "verified", "main", p)

        verify({})
        t.call = lambda path: (
            {"check_runs": []} if "check-runs" in path else {"statuses": []}
        )
        with self.assertRaisesRegex(ValueError, "missing passing"):
            verify(dict(required_checks=["test"]))
        t.pages = lambda *a: iter(
            [dict(state="APPROVED", commit_id="stale", user=dict(id=3))]
        )
        with self.assertRaisesRegex(ValueError, "approval"):
            verify(dict(min_approvals=1))
        review["head"]["sha"] = "changed"
        with self.assertRaisesRegex(ValueError, "changed"):
            verify({})
        review["head"]["sha"] = "verified"
        for state in ("blocked", "dirty", "unstable", "unknown", "behind"):
            review["mergeable_state"] = state
            with self.assertRaisesRegex(ValueError, "policy"):
                verify({})
        review["mergeable_state"] = "clean"
        t.call = lambda path: (
            {"check_runs": []}
            if "check-runs" in path
            else {"statuses": [{"context": "test", "state": "failure"}]}
        )
        with self.assertRaisesRegex(ValueError, "missing passing"):
            verify(dict(required_checks=["test"]))

    def test_gitlab_gates(self):
        t = object.__new__(Tracker)
        t.gh = False
        review = dict(
            sha="sha",
            target_branch="main",
            state="opened",
            draft=False,
            detailed_merge_status="mergeable",
        )

        def verify(p):
            t.check_merge("/merge_requests/2", review, "sha", "main", p)

        verify({})
        for status in (
            "checking",
            "conflict",
            "not_approved",
            "ci_must_pass",
            "draft_status",
        ):
            review["detailed_merge_status"] = status
            with self.assertRaisesRegex(ValueError, "policy"):
                verify({})
        review["detailed_merge_status"] = "mergeable"
        review["head_pipeline"] = {"sha": "stale", "status": "success"}
        with self.assertRaisesRegex(ValueError, "pipeline"):
            verify(dict(required_checks=["test"]))
        review["head_pipeline"] = {"sha": "sha", "id": 1, "status": "success"}
        t.pages = lambda *a: iter([dict(name="test", status="failed")])
        with self.assertRaisesRegex(ValueError, "missing passing"):
            verify(dict(required_checks=["test"]))
        t.call = lambda path: dict(approved_by=[])
        with self.assertRaisesRegex(ValueError, "approval"):
            verify(dict(min_approvals=1))
        review["sha"] = "changed"
        with self.assertRaisesRegex(ValueError, "changed"):
            verify({})

    def test_restart_after_merge_and_closure_responses_lost(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = dict(projects={"p": dict(repo="p", auto_merge=True)})
            engine = Engine(cfg, d)
            state = engine.state
            spec = dict(priority=1, agent="codex", model="example")
            state.observe("p", 1, spec, "")
            rid = state.reserve(1, {("p", 1)})
            state.finish(rid, "ready", {"commit": "verified"})
            root = Path(d) / "runs" / rid
            root.mkdir(parents=True)
            (root / "verified.json").write_text(json.dumps(dict(commit="verified")))
            state.db.execute("update jobs set phase='merging' where run=?", (rid,))
            state.db.execute(
                "insert into effects values(?,'review','confirmed','url')", (rid,)
            )

            def job():
                return engine.state.db.execute("select * from jobs").fetchone()

            remote = dict(merged=False, closed=False)
            t = Mock(gh=True)
            t.review.side_effect = lambda _: ("/pulls/1", self.review())
            t.merged_commit.side_effect = lambda _: (
                "merged" if remote["merged"] else None
            )
            t.selected.return_value = True

            def merge(*_):
                remote["merged"] = True
                raise ConnectionResetError()

            def close(*_):
                remote["closed"] = True
                raise ConnectionResetError()

            t.merge.side_effect = merge
            t.close_issue.side_effect = close
            t.closed.side_effect = lambda _: remote["closed"]
            with (
                patch("halfwild.engine.Tracker", return_value=t),
                patch("halfwild.engine.gitops.git") as git,
            ):
                with self.assertRaises(ConnectionResetError):
                    engine.merge(job())
                self.assertEqual(job()["phase"], "merging")
                state.db.close()
                engine = Engine(cfg, d)
                with self.assertRaises(ConnectionResetError):
                    engine.merge(job())
                engine.state.db.close()
                engine = Engine(cfg, d)
                engine.merge(job())
                self.assertEqual(job()["phase"], "done")
                self.assertEqual(t.merge.call_count, 1)
                self.assertEqual(t.close_issue.call_count, 1)
                self.assertTrue(any("--is-ancestor" in c.args for c in git.mock_calls))
            engine.state.db.close()
