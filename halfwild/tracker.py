"""Tracker reads are repeatable. Creation requests are never retried by this client."""

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

from . import __version__


class Failure(Exception):
    def __init__(self, status, retry_after=0):
        self.retry_after = retry_after
        self.status = status
        super().__init__(f"tracker HTTP {status}")


def rate_limit_delay(status, headers, body, now=None):
    """Return seconds to wait if this HTTP error is a rate limit, else None.

    GitHub signals primary and secondary limits with 403 as well as 429, and
    reports resets as epoch seconds; GitLab uses 429 with RateLimit-Reset.
    """
    now = time.time() if now is None else now
    retry_after = (headers.get("Retry-After") or "").strip()
    remaining = headers.get("X-RateLimit-Remaining") or headers.get("RateLimit-Remaining")
    reset = headers.get("X-RateLimit-Reset") or headers.get("RateLimit-Reset")
    limited = status == 429 or (
        status == 403
        and (remaining == "0" or retry_after or b"rate limit" in body.lower())
    )
    if not limited:
        return None
    if retry_after.isdigit():
        return int(retry_after)
    if reset and reset.strip().isdigit():
        return max(1, int(reset) - int(now))
    return 60


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


DEFAULT_HOSTS = {"github": "github.com", "gitlab": "gitlab.com"}


def host(project):
    """Tracker web host: github.com, gitlab.com, or an operator-set self-hosted name."""
    if project.get("tracker") not in DEFAULT_HOSTS:
        raise ValueError("unknown tracker")
    value = project.get("host") or DEFAULT_HOSTS[project["tracker"]]
    if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?(?::\d{1,5})?", value):
        raise ValueError("host must be a bare hostname such as gitlab.example.edu")
    return value.lower()


def identity(project):
    """Stable project identity; unchanged for the default public hosts."""
    name = project.get("tracker")
    chosen = host(project)
    return name if chosen == DEFAULT_HOSTS.get(name) else f"{name}@{chosen}"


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
        self.host = host(project)
        self.git_user = "x-access-token" if self.gh else "oauth2"
        if self.gh:
            api = (
                "https://api.github.com"
                if self.host == "github.com"
                else f"https://{self.host}/api/v3"
            )
            self.base = api + "/repos/" + self.repo
        else:
            self.base = (
                f"https://{self.host}/api/v4/projects/"
                + urllib.parse.quote(self.repo, safe="")
            )
        self.label = project.get("label", "halfwild")
        self.opener = urllib.request.build_opener(NoRedirect())

    def call(self, path="", method="GET", data=None):
        headers = {"User-Agent": "HalfWild/" + __version__, "Accept": "application/json"}
        if self.gh:
            headers["Authorization"] = "Bearer " + self.token
            headers["X-GitHub-Api-Version"] = "2022-11-28"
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
            try:
                body = exc.read(4096) or b""
            except OSError:
                body = b""
            delay = rate_limit_delay(exc.code, exc.headers, body)
            if delay is not None:
                raise Failure(429, delay) from None
            raise Failure(exc.code, 60) from None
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

    def create_pr(self, branch, base, issue, title=""):
        from .gitops import subject

        body = (
            f"Closes #{issue}\n\n"
            "Proposed by a HalfWild coding agent and independently verified with the "
            "project's test command before publication."
        )
        if self.gh:
            return self.call(
                "/pulls",
                "POST",
                dict(title=subject(issue, title), head=branch, base=base, body=body),
            )["html_url"]
        return self.call(
            "/merge_requests",
            "POST",
            dict(
                title=subject(issue, title),
                source_branch=branch,
                target_branch=base,
                description=body,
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

    def review(self, url):
        pattern = r"/pull/(\d+)" if self.gh else r"/-/merge_requests/(\d+)"
        match = re.fullmatch(
            re.escape(f"https://{self.host}/{self.repo}") + pattern, url
        )
        if not match:
            raise ValueError("unexpected review identity")
        path = ("/pulls/" if self.gh else "/merge_requests/") + match[1]
        return path, self.call(path)

    def merged_commit(self, review):
        if review.get("merged") or review.get("state") == "merged":
            return (
                review.get("merge_commit_sha")
                or review.get("squash_commit_sha")
                or (review.get("head", {}).get("sha") if self.gh else review.get("sha"))
            )
        return None

    def check_merge(self, path, review, head, base, project):
        """Check exact-head policy before the tracker's own atomic SHA guard."""
        required = set(project.get("required_checks", []))
        if self.gh:
            if review["head"]["sha"] != head or review["base"]["ref"] != base:
                raise ValueError("review head or target changed")
            if review["state"] != "open" or review.get("draft"):
                raise ValueError("review closed or draft")
            if (
                review.get("mergeable") is not True
                or review.get("mergeable_state") != "clean"
            ):
                raise ValueError(
                    "tracker merge policy: " + str(review.get("mergeable_state"))
                )
            if required:
                # Fail closed if separate status/check producers use the same name
                # with conflicting outcomes. Query the exact verified commit.
                observations = {}
                for page in range(1, 1001):
                    result = self.call(
                        f"/commits/{head}/status?per_page=100&page={page}"
                    )
                    states = result["statuses"]
                    for status in states:
                        observations.setdefault(status["context"], []).append(
                            status["state"] == "success"
                        )
                    if len(states) < 100:
                        break
                for page in range(1, 1001):
                    result = self.call(
                        f"/commits/{head}/check-runs?filter=latest&per_page=100&page={page}"
                    )
                    runs = result["check_runs"]
                    for check in runs:
                        observations.setdefault(check["name"], []).append(
                            check["head_sha"] == head
                            and check["conclusion"] == "success"
                        )
                    if len(runs) < 100:
                        break
                passing = {name for name, states in observations.items() if all(states)}
                if required - passing:
                    raise ValueError(
                        "missing passing checks: "
                        + ", ".join(sorted(required - passing))
                    )
            if project.get("min_approvals", 0):
                votes = {}
                for v in self.pages(path + "/reviews"):
                    if v["state"] in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
                        votes[v["user"]["id"]] = (v["state"], v["commit_id"])
                if (
                    sum(v == ("APPROVED", head) for v in votes.values())
                    < project["min_approvals"]
                ):
                    raise ValueError("waiting for approval on verified head")
        else:
            if review["sha"] != head or review["target_branch"] != base:
                raise ValueError("review head or target changed")
            if (
                review["state"] != "opened"
                or review.get("draft")
                or review.get("detailed_merge_status") != "mergeable"
            ):
                raise ValueError(
                    "tracker merge policy: " + str(review.get("detailed_merge_status"))
                )
            if required:
                pipeline = review.get("head_pipeline") or {}
                if pipeline.get("sha") != head or pipeline.get("status") != "success":
                    raise ValueError("waiting for successful verified-head pipeline")
                jobs = self.pages(f"/pipelines/{pipeline['id']}/jobs")
                passing = {j["name"] for j in jobs if j["status"] == "success"}
                if required - passing:
                    raise ValueError(
                        "missing passing checks: "
                        + ", ".join(sorted(required - passing))
                    )
            if project.get("min_approvals", 0):
                if self.call("/approvals").get("reset_approvals_on_push") is not True:
                    raise ValueError(
                        "exact-head approval requires the project to reset approvals on push"
                    )
                approvals = self.call(path + "/approvals")
                if len(approvals.get("approved_by", [])) < project["min_approvals"]:
                    raise ValueError("waiting for review approval")

    def merge(self, path, head):
        data = {"sha": head}
        if self.gh:
            data["merge_method"] = "merge"
        result = self.call(path + "/merge", "PUT", data)
        if self.gh:
            if not result.get("merged"):
                raise ValueError("tracker did not confirm merge")
            return result["sha"]
        if result.get("state") != "merged":
            raise ValueError("tracker has not confirmed merge")
        return result.get("merge_commit_sha") or result.get("squash_commit_sha") or head

    def close_issue(self, n):
        result = self.call(
            f"/issues/{n}",
            "PATCH" if self.gh else "PUT",
            {"state": "closed"} if self.gh else {"state_event": "close"},
        )
        if result["state"] != "closed":
            raise ValueError("issue closure not confirmed")
        return "closed"
