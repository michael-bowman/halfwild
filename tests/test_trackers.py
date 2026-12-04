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


class ReadOnlyTracker(unittest.TestCase):
    def test_tracker_client_has_no_write_operations(self):
        for name in ("create_pr", "create_note", "merge", "close_issue", "check_merge"):
            self.assertFalse(hasattr(Tracker, name), name)


class Workspace(unittest.TestCase):
    def prepare(self, remote_branches):
        from halfwild import gitops

        calls = []

        def git(repo, *args, tracker=None):
            calls.append(args)
            if args[:2] == ("branch", "-r"):
                return remote_branches
            return "sha"

        t = type("T", (), dict(host="gitlab.com", repo="team/app"))()
        with patch.object(gitops, "git", git):
            gitops.prepare("/run/work", t, "main", "halfwild/7")
        return calls

    def test_new_issue_branches_from_base(self):
        calls = self.prepare("")
        self.assertEqual(calls[0][:3], ("clone", "--branch", "main"))
        self.assertEqual(calls[0][3], "https://gitlab.com/team/app.git")
        self.assertIn(("checkout", "-q", "-b", "halfwild/7"), calls)

    def test_existing_issue_branch_is_continued(self):
        calls = self.prepare("  origin/halfwild/7")
        self.assertIn(("checkout", "-q", "-B", "halfwild/7", "origin/halfwild/7"), calls)


class GitEnvironment(unittest.TestCase):
    def test_clone_keeps_ca_settings_but_not_other_variables(self):
        from halfwild import gitops

        seen = {}

        def run(cmd, env, **kw):
            seen.update(env)
            return type("P", (), dict(returncode=0, stdout=b"", stderr=b""))()

        extra = {"SSL_CERT_FILE": "/etc/private-ca.pem", "GIT_SSL_CAINFO": "/etc/git-ca.pem", "GITEA_TOKEN": "x"}
        with patch.dict("os.environ", extra), patch.object(gitops.subprocess, "run", run):
            gitops.git(None, "version")
        self.assertEqual((seen["SSL_CERT_FILE"], seen["GIT_SSL_CAINFO"]), ("/etc/private-ca.pem", "/etc/git-ca.pem"))
        self.assertNotIn("GITEA_TOKEN", seen)
        self.assertNotIn("SSL_CERT_DIR", seen)


class GitMessages(unittest.TestCase):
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
    def test_git_user_and_host_follow_the_tracker(self):
        t = Tracker(dict(tracker="gitlab", host="git.example.edu", repo="team/app", token_env="TEST_TOKEN"))
        self.assertEqual((t.git_user, t.host), ("oauth2", "git.example.edu"))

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
