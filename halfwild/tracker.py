"""Tracker reads are repeatable. Creation requests are never retried by this client."""

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request


class Failure(Exception):
    def __init__(self, status, retry_after=0):
        self.retry_after = retry_after
        self.status = status
        super().__init__(f"tracker HTTP {status}")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class Tracker:
    def __init__(self, project):
        self.kind = project["tracker"]
        self.gh = self.kind == "github"
        if self.kind not in ("github", "gitlab"):
            raise ValueError("unknown tracker")
        self.repo = project["repo"]
        if not re.fullmatch(r"[\w.-]+(?:/[\w.-]+)+", self.repo) or any(
            s in (".", "..") for s in self.repo.split("/")
        ):
            raise ValueError("expected owner/repository")
        self.token = os.environ[project["token_env"]]
        self.host = "github.com" if self.gh else "gitlab.com"
        self.base = (
            "https://api.github.com/repos/" + self.repo
            if self.gh
            else "https://gitlab.com/api/v4/projects/"
            + urllib.parse.quote(self.repo, safe="")
        )
        self.label = project.get("label", "halfwild")
        self.opener = urllib.request.build_opener(NoRedirect())

    def call(self, path="", method="GET", data=None):
        headers = {"User-Agent": "HalfWild/0.1", "Accept": "application/json"}
        if self.gh:
            headers["Authorization"] = "Bearer " + self.token
        else:
            headers["PRIVATE-TOKEN"] = self.token
        body = None
        if data is not None:
            body = json.dumps(data).encode()
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(
            self.base + path, data=body, headers=headers, method=method
        )
        try:
            with self.opener.open(req, timeout=25) as response:
                raw = response.read(8 * 1024 * 1024 + 1)
        except urllib.error.HTTPError as exc:
            delay = exc.headers.get("Retry-After", "")
            raise Failure(exc.code, int(delay) if delay.isdigit() else 60) from None
        if len(raw) > 8 * 1024 * 1024:
            raise ValueError("oversize tracker response")
        return json.loads(raw) if raw else None

    def pages(self, path, **params):
        for page in range(1, 1001):
            params.update(page=page, per_page=100)
            rows = self.call(path + "?" + urllib.parse.urlencode(params))
            yield from rows
            if len(rows) < 100:
                return
        raise ValueError("tracker pagination limit")

    def issues(self):
        for i in self.pages(
            "/issues", state="open" if self.gh else "opened", labels=self.label
        ):
            if self.gh and "pull_request" in i:
                continue
            yield dict(
                number=i["number" if self.gh else "iid"],
                title=i["title"],
                body=i.get("body" if self.gh else "description") or "",
                labels=[v["name"] if isinstance(v, dict) else v for v in i["labels"]],
            )

    def selected(self, n):
        issue = self.call("/issues/" + str(n))
        labels = [v["name"] if isinstance(v, dict) else v for v in issue["labels"]]
        return issue["state"] in ("open", "opened") and self.label in labels

    def closed(self, n):
        return self.call("/issues/" + str(n))["state"] == "closed"

    def pr(self, branch, base):
        if self.gh:
            rows = self.pages(
                "/pulls",
                state="all",
                head=self.repo.split("/")[0] + ":" + branch,
                base=base,
            )
        else:
            rows = self.pages(
                "/merge_requests", scope="all", source_branch=branch, target_branch=base
            )
        for r in rows:
            if self.gh:
                if (
                    r["head"]["repo"]
                    and r["head"]["repo"]["full_name"].lower() == self.repo.lower()
                ):
                    return r["html_url"]
            elif r["source_project_id"] == r["target_project_id"]:
                return r["web_url"]

    def create_pr(self, branch, base, issue):
        title = f"Fix #{issue}"
        if self.gh:
            return self.call(
                "/pulls",
                "POST",
                dict(title=title, head=branch, base=base, body=f"Closes #{issue}"),
            )["html_url"]
        return self.call(
            "/merge_requests",
            "POST",
            dict(
                title=title,
                source_branch=branch,
                target_branch=base,
                description=f"Closes #{issue}",
            ),
        )["web_url"]

    def notes(self, n):
        return f"/issues/{n}/" + ("comments" if self.gh else "notes")

    def note(self, n, marker):
        return next(
            (
                str(x["id"])
                for x in self.pages(self.notes(n))
                if x["body"].endswith(marker)
            ),
            None,
        )

    def create_note(self, n, marker, url):
        return str(
            self.call(
                self.notes(n),
                "POST",
                {"body": f"Fix verified and ready for review: {url}\n\n{marker}"},
            )["id"]
        )
