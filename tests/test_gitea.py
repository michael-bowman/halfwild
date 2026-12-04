"""Gitea / Forgejo tracker against a fake HTTP server speaking the /api/v1 shapes."""

import io
import json
import tempfile
import unittest
import urllib.error
import urllib.parse
from unittest.mock import patch

from halfwild.engine import Engine
from halfwild.tracker import Failure, Tracker, identity

PROJECT = dict(tracker="gitea", host="git.example.org", repo="team/app", token_env="TEST_TOKEN", label="halfwild::app")


class Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeGitea:
    """Answers the few endpoints HalfWild reads, recording every request."""

    def __init__(self):
        self.issues = {}  # number -> dict(title, body, labels, state, pull)
        self.comments = {}  # number -> [created_at]
        self.requests = []

    def add(self, n, labels=(), body="", state="open", pull=False):
        self.issues[n] = dict(title=f"issue {n}", body=body, labels=list(labels), state=state, pull=pull)

    def row(self, n):
        i = self.issues[n]
        return dict(
            id=1000 + n, number=n, title=i["title"], body=i["body"], state=i["state"],
            labels=[dict(id=k, name=name) for k, name in enumerate(i["labels"])],
            updated_at="2026-12-04T10:00:00Z",
            pull_request={"merged": False} if i["pull"] else None,
        )

    def open(self, req, timeout=None):
        self.requests.append(req)
        url = urllib.parse.urlsplit(req.full_url)
        query = dict(urllib.parse.parse_qsl(url.query))
        prefix = "/api/v1/repos/team/app"
        assert url.scheme == "https" and url.netloc == "git.example.org" and url.path.startswith(prefix), req.full_url
        path = url.path[len(prefix):]
        if path == "/issues":
            wanted = set(query["labels"].split(","))
            rows = [
                self.row(n) for n in sorted(self.issues)
                if self.issues[n]["state"] == query["state"]
                and wanted <= set(self.issues[n]["labels"])
                and not (query.get("type") == "issues" and self.issues[n]["pull"])
            ]
            size, page = int(query["limit"]), int(query["page"])
            body = rows[(page - 1) * size: page * size]
        elif path.endswith("/comments"):
            n = int(path.split("/")[2])
            body = [
                dict(id=k, body="note", created_at=stamp, updated_at=stamp)
                for k, stamp in enumerate(self.comments.get(n, []))
                if stamp > query.get("since", "")
            ]
        elif path.startswith("/issues/"):
            body = self.row(int(path.split("/")[2]))
        else:
            body = dict(full_name="team/app")
        return Response(json.dumps(body).encode())


@patch.dict("os.environ", {"TEST_TOKEN": "stand-in"})
class GiteaTrackerTests(unittest.TestCase):
    def tracker(self, fake, **kw):
        t = Tracker(dict(PROJECT, **kw))
        t.opener = fake
        return t

    def test_api_base_header_and_git_user(self):
        fake = FakeGitea()
        t = self.tracker(fake)
        self.assertEqual(t.base, "https://git.example.org/api/v1/repos/team/app")
        t.call()
        req = fake.requests[0]
        self.assertEqual(req.get_header("Authorization"), "token stand-in")
        self.assertNotIn("stand-in", req.full_url)
        self.assertEqual((t.host, t.git_user), ("git.example.org", "oauth2"))
        forgejo = Tracker(dict(PROJECT, host="codeberg.org:443"))
        self.assertEqual(forgejo.base, "https://codeberg.org:443/api/v1/repos/team/app")

    def test_host_is_required_and_identity_includes_it(self):
        with self.assertRaises(ValueError) as caught:
            Tracker(dict(PROJECT, host=""))
        self.assertIn("needs host", str(caught.exception))
        with self.assertRaises(ValueError):
            identity(dict(tracker="gitea"))
        with self.assertRaises(ValueError):
            identity(dict(tracker="gitea", host="https://git.example.org"))
        self.assertEqual(identity(PROJECT), "gitea@git.example.org")
        self.assertEqual(identity(dict(PROJECT, host="Codeberg.org")), "gitea@codeberg.org")

    def test_issues_page_by_fifty_filter_labels_and_skip_pull_requests(self):
        fake = FakeGitea()
        for n in range(1, 53):
            fake.add(n, ["halfwild::app", "priority:2"] if n != 5 else ["other"], body=f"body {n}")
        fake.add(53, ["halfwild::app"], pull=True)
        fake.add(54, ["halfwild::app"], state="closed")
        rows = list(self.tracker(fake).issues())
        self.assertEqual([r["number"] for r in rows], [n for n in range(1, 53) if n != 5])
        self.assertEqual(rows[0]["body"], "body 1")
        self.assertEqual(rows[0]["labels"], ["halfwild::app", "priority:2"])
        self.assertIsNotNone(rows[0]["updated_at"])
        queries = [dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(r.full_url).query)) for r in fake.requests]
        self.assertEqual([q["page"] for q in queries], ["1", "2"])
        self.assertTrue(all(q["limit"] == "50" and q["state"] == "open" and q["type"] == "issues" for q in queries))
        self.assertTrue(all(q["labels"] == "halfwild::app" and "per_page" not in q for q in queries))

    def test_pull_request_rows_are_skipped_even_without_type_filter(self):
        fake = FakeGitea()
        fake.add(1, ["halfwild::app"])
        fake.add(2, ["halfwild::app"], pull=True)
        t = self.tracker(fake)
        with patch.object(t, "call", return_value=[fake.row(1), fake.row(2)]):
            self.assertEqual([r["number"] for r in t.issues()], [1])

    def test_closed_and_activity(self):
        fake = FakeGitea()
        fake.add(3, ["halfwild::app"])
        fake.add(4, ["halfwild::app"], state="closed")
        fake.comments[3] = ["2026-12-04T09:00:00Z", "2026-12-04T11:00:00Z"]
        t = self.tracker(fake)
        self.assertFalse(t.closed(3))
        self.assertTrue(t.closed(4))
        since = 1796378400  # 2026-12-04T10:00:00Z
        self.assertTrue(t.activity(3, since))
        self.assertIn("since=2026-12-04T10%3A00%3A00Z", fake.requests[-1].full_url)
        self.assertFalse(t.activity(3, since + 7200))
        self.assertFalse(t.activity(4, since))

    def test_rate_limit_and_redirect_handling(self):
        t = Tracker(PROJECT)
        limited = urllib.error.HTTPError(t.base, 429, "busy", {"Retry-After": "12"}, io.BytesIO(b""))
        with patch.object(t.opener, "open", side_effect=limited):
            with self.assertRaises(Failure) as caught:
                t.call("/issues")
        self.assertEqual((caught.exception.status, caught.exception.retry_after), (429, 12))
        moved = urllib.error.HTTPError(t.base, 301, "moved", {"Location": "https://elsewhere/"}, io.BytesIO(b""))
        with patch.object(t.opener, "open", side_effect=moved):
            with self.assertRaises(Failure) as caught:
                t.call()
        self.assertEqual(caught.exception.status, 301)

    def test_token_command_is_used_and_refreshed_on_401(self):
        from halfwild import tracker

        tracker.TOKENS.clear()
        conf = dict(PROJECT, token_command=["printf", "fresh"])
        conf.pop("token_env")
        t = Tracker(conf)
        tracker.TOKENS[json.dumps(conf["token_command"])] = ("stale", float("inf"))
        t.token = "stale"
        denied = urllib.error.HTTPError(t.base, 401, "denied", {}, io.BytesIO(b""))
        seen = []

        def opener(req, timeout=None):
            seen.append(req.get_header("Authorization"))
            if len(seen) == 1:
                raise denied
            return Response(b"{}")

        with patch.object(t.opener, "open", side_effect=opener):
            t.call()
        self.assertEqual(seen, ["token stale", "token fresh"])
        tracker.TOKENS.clear()


@patch.dict("os.environ", {"TEST_TOKEN": "stand-in"})
class GiteaSchedulingTests(unittest.TestCase):
    """Label hold, priority and Depends-on through the real Gitea client."""

    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.fake = FakeGitea()
        self.conf = dict(slots=1, projects=dict(app=dict(PROJECT, agent="claude")),
                         agents=dict(claude=dict(model="m", profile="/claude")))
        self.engine = Engine(self.conf, root.name)
        self.addCleanup(self.engine.state.db.close)
        real = Tracker

        def build(p):
            t = real(p)
            t.opener = self.fake
            return t

        mock = patch("halfwild.engine.Tracker", side_effect=build)
        mock.start()
        self.addCleanup(mock.stop)

    def next_issue(self):
        allowed = self.engine.discover()
        rid = self.engine.state.reserve(1, allowed)
        if not rid:
            return None
        row = self.engine.state.db.execute("select issue from runs where id=?", (rid,)).fetchone()
        self.engine.state.finish(rid, "done", {"reason": "handed off"})
        self.fake.issues[row["issue"]]["state"] = "closed"
        return row["issue"]

    def test_hold_priority_and_dependencies(self):
        self.fake.add(1, ["halfwild::app", "halfwild:blocked", "priority:1"])
        self.fake.add(2, ["halfwild::app", "priority:2"])
        self.fake.add(3, ["halfwild::app", "priority:1"], body="Depends on: #2")
        self.fake.add(4, ["halfwild::app"])
        self.fake.add(5, ["halfwild::app", "priority:4"], body="Depends on: #9")
        self.fake.add(9, ["other"])  # dependency outside the selection label
        order = []
        for _ in range(6):
            n = self.next_issue()
            if n is None:
                break
            order.append(n)
        # #1 is held, #3 waits for #2 despite its higher priority, #5 waits for open #9.
        self.assertEqual(order, [2, 3, 4])
        phases = dict(self.engine.state.db.execute("select issue,phase from jobs"))
        self.assertEqual((phases[1], phases[5]), ("waiting", "waiting"))
        self.fake.issues[9]["state"] = "closed"
        self.assertEqual(self.next_issue(), 5)
        self.fake.issues[1]["labels"].remove("halfwild:blocked")
        self.assertEqual(self.next_issue(), 1)


if __name__ == "__main__":
    unittest.main()
