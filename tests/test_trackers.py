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
                self.assertEqual(t.create_pr("fix", "main", 17, "Handle empty input"), "review")
                sent = req.call_args.args[2]
                self.assertEqual(sent["title"], "Fix #17: Handle empty input")
                self.assertTrue(sent["body" if t.gh else "description"].startswith("Closes #17\n"))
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


class GitMessages(unittest.TestCase):
    def test_subject_is_one_bounded_line(self):
        from halfwild.gitops import subject

        self.assertEqual(subject(3, ""), "Fix #3")
        self.assertEqual(subject(3, "  Handle\n empty   input "), "Fix #3: Handle empty input")
        self.assertLessEqual(len(subject(3, "x" * 300)), 100)

    def test_git_diagnostic_drops_hints_and_credentials(self):
        from halfwild.gitops import diagnostic

        err = b"remote: denied\nfatal: unable to access 'https://user:secret@example.com/r.git/'\nhint: try again\n"
        text = diagnostic(err)
        self.assertNotIn("secret", text)
        self.assertIn("unable to access", text)
        self.assertEqual(diagnostic(b""), "")


class SelfHostedTests(unittest.TestCase):
    @patch.dict("os.environ", {"TEST_TOKEN": "stand-in"})
    def test_api_bases_for_public_and_self_hosted_trackers(self):
        def base(**kw):
            return Tracker(dict(repo="team/app", token_env="TEST_TOKEN", **kw)).base

        self.assertEqual(base(tracker="github"), "https://api.github.com/repos/team/app")
        self.assertEqual(base(tracker="github", host="github.example.com"), "https://github.example.com/api/v3/repos/team/app")
        self.assertEqual(base(tracker="gitlab"), "https://gitlab.com/api/v4/projects/team%2Fapp")
        self.assertEqual(base(tracker="gitlab", host="gitlab.example.edu:8443"), "https://gitlab.example.edu:8443/api/v4/projects/team%2Fapp")

    @patch.dict("os.environ", {"TEST_TOKEN": "stand-in"})
    def test_review_urls_and_git_user_follow_the_host(self):
        t = Tracker(dict(tracker="gitlab", host="git.example.edu", repo="team/app", token_env="TEST_TOKEN"))
        self.assertEqual(t.git_user, "oauth2")
        with patch.object(t, "call", return_value={}):
            path, _ = t.review("https://git.example.edu/team/app/-/merge_requests/4")
        self.assertEqual(path, "/merge_requests/4")
        with self.assertRaises(ValueError):
            t.review("https://gitlab.com/team/app/-/merge_requests/4")

    def test_hosts_are_validated_and_default_identity_is_unchanged(self):
        from halfwild.tracker import identity

        for bad in ("https://gitlab.example.edu", "gitlab.example.edu/path", "user@host", ""):
            if bad:
                with self.subTest(host=bad), self.assertRaises(ValueError):
                    identity(dict(tracker="gitlab", host=bad))
        self.assertEqual(identity(dict(tracker="gitlab")), "gitlab")
        self.assertEqual(identity(dict(tracker="github", host="github.com")), "github")
        self.assertEqual(identity(dict(tracker="gitlab", host="Git.Example.edu")), "gitlab@git.example.edu")
        with self.assertRaises(ValueError):
            identity(dict(tracker="bitbucket"))

    def test_same_repository_name_on_two_hosts_is_two_projects(self):
        conf = dict(projects=dict(
            public=dict(tracker="gitlab", repo="team/app"),
            campus=dict(tracker="gitlab", host="git.example.edu", repo="team/app"),
        ))
        with TemporaryDirectory() as tmp:
            Engine(conf, tmp)
            conf["projects"]["campus"]["host"] = "gitlab.com"
            with self.assertRaises(ValueError):
                Engine(conf, tmp)


class DiscoveryErrorTests(unittest.TestCase):
    def test_persistent_discovery_error_is_recorded_once(self):
        conf = dict(projects=dict(app=dict(tracker="gitlab", repo="team/app", token_env="ABSENT_TOKEN")))
        with TemporaryDirectory() as tmp, patch.dict("os.environ", {}, clear=False):
            import os

            os.environ.pop("ABSENT_TOKEN", None)
            engine = Engine(conf, tmp)
            for _ in range(3):
                self.assertEqual(engine.discover(), set())
            rows = engine.state.db.execute("select event from events where event like 'app discovery%'").fetchall()
            self.assertEqual(len(rows), 1)
            self.assertIn("ABSENT_TOKEN", rows[0][0])
            os.environ["ABSENT_TOKEN"] = "stand-in"
            with patch.object(Tracker, "issues", return_value=iter([])):
                engine.discover()
            events = [r[0] for r in engine.state.db.execute("select event from events")]
            self.assertIn("app discovery recovered", events)
            os.environ.pop("ABSENT_TOKEN", None)
