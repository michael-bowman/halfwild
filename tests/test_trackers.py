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


class RateLimitTests(unittest.TestCase):
    def test_github_primary_limit_403_is_a_rate_limit_until_reset(self):
        from halfwild.tracker import rate_limit_delay

        headers = {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1090"}
        self.assertEqual(rate_limit_delay(403, headers, b"", now=1000), 90)

    def test_github_secondary_limit_uses_retry_after(self):
        from halfwild.tracker import rate_limit_delay

        body = b'{"message":"You have exceeded a secondary rate limit"}'
        self.assertEqual(rate_limit_delay(403, {"Retry-After": "45"}, body), 45)
        self.assertEqual(rate_limit_delay(403, {}, body), 60)

    def test_gitlab_429_uses_ratelimit_reset(self):
        from halfwild.tracker import rate_limit_delay

        self.assertEqual(rate_limit_delay(429, {"RateLimit-Reset": "1030"}, b"", now=1000), 30)

    def test_permission_denied_403_is_not_a_rate_limit(self):
        from halfwild.tracker import rate_limit_delay

        body = b'{"message":"Resource not accessible by integration"}'
        self.assertIsNone(rate_limit_delay(403, {"X-RateLimit-Remaining": "4999"}, body))
        self.assertIsNone(rate_limit_delay(404, {}, b""))

    @patch.dict("os.environ", {"TEST_TOKEN": "stand-in"})
    def test_call_maps_github_403_limit_to_failure_429(self):
        import io
        import urllib.error

        t = Tracker(dict(tracker="github", repo="owner/fixture", token_env="TEST_TOKEN"))
        error = urllib.error.HTTPError(
            "https://api.github.com", 403, "rate limited",
            {"X-RateLimit-Remaining": "0", "Retry-After": "7"}, io.BytesIO(b"{}"),
        )
        with patch.object(t.opener, "open", side_effect=error):
            with self.assertRaises(Failure) as caught:
                t.call("/issues")
        self.assertEqual((caught.exception.status, caught.exception.retry_after), (429, 7))
