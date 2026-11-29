import unittest
from unittest.mock import patch
from halfwild.tracker import Tracker, Failure
from halfwild.engine import Engine
from tempfile import TemporaryDirectory


class TrackerTests(unittest.TestCase):
    @patch.dict("os.environ", {"TEST_TOKEN": "stand-in"})
    def test_github_selection_skips_pull_requests_and_uses_open_state(self):
        t = Tracker(
            dict(tracker="github", repo="owner/fixture", token_env="TEST_TOKEN")
        )
        with patch.object(
            t,
            "call",
            side_effect=[
                [
                    {
                        "number": 1,
                        "title": "fix",
                        "labels": [{"name": "halfwild"}],
                        "body": "b",
                    },
                    {"number": 2, "pull_request": {}},
                ]
            ],
        ) as req:
            self.assertEqual([x["number"] for x in t.issues()], [1])
            self.assertIn("state=open&", req.call_args.args[0])

    @patch.dict("os.environ", {"TEST_TOKEN": "stand-in"})
    def test_gitlab_uses_iid_not_global_id(self):
        t = Tracker(
            dict(tracker="gitlab", repo="group/sub/fixture", token_env="TEST_TOKEN")
        )
        with patch.object(
            t,
            "call",
            return_value=[
                dict(id=190, iid=2, title="fix", labels=["halfwild"], description="b")
            ],
        ):
            self.assertEqual(next(t.issues())["number"], 2)
        self.assertIn("group%2Fsub%2Ffixture", t.base)

    @patch.dict("os.environ", {"TEST_TOKEN": "stand-in"})
    def test_pull_request_link_and_note_endpoints(self):
        for kind in ("github", "gitlab"):
            t = Tracker(
                dict(tracker=kind, repo="owner/fixture", token_env="TEST_TOKEN")
            )
            with patch.object(
                t, "call", return_value={"html_url": "review", "web_url": "review"}
            ) as req:
                self.assertEqual(t.create_pr("fix", "main", 17), "review")
                self.assertIn("Closes #17", req.call_args.args[2].values())
            self.assertEqual(
                t.notes(17), "/issues/17/" + ("comments" if t.gh else "notes")
            )

    def test_failed_tracker_read_cannot_be_used_as_absence(self):
        with TemporaryDirectory() as root:
            e = Engine({}, root)

            def failed():
                raise Failure(503)

            with self.assertRaises(Failure):
                e.effect("run", "review", failed, lambda: self.fail("unexpected write"))
            self.assertEqual(
                e.state.db.execute("select count(*) from effects").fetchone()[0], 0
            )

    def test_rate_limited_write_can_be_reconciled_then_retried(self):
        with TemporaryDirectory() as root:
            e = Engine({}, root)

            def limited():
                raise Failure(429, 60)

            with self.assertRaises(Failure):
                e.effect("run", "review", lambda: None, limited)
            self.assertEqual(
                e.effect("run", "review", lambda: None, lambda: "url"), "url"
            )

    def test_aliases_cannot_evade_per_repo_limit(self):
        with TemporaryDirectory() as root:
            p = {"repo": "org/repo", "tracker": "github"}
            with self.assertRaises(ValueError):
                Engine({"projects": {"a": p, "b": p}}, root)
