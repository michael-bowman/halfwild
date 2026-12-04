"""Read-only tracker access: HalfWild discovers issues and observes closure."""

import json
import os
import re
import subprocess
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
    reports resets as epoch seconds; GitLab uses 429 with RateLimit-Reset, and
    Gitea or Forgejo (when an operator enables API rate limiting) 429 alone.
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


KINDS = ("github", "gitlab", "gitea")
DEFAULT_HOSTS = {"github": "github.com", "gitlab": "gitlab.com"}


def host(project):
    """Tracker web host: github.com, gitlab.com, or an operator-set self-hosted name.

    Gitea (and Forgejo, which speaks the same API) has no default host."""
    if project.get("tracker") not in KINDS:
        raise ValueError("unknown tracker")
    value = project.get("host") or DEFAULT_HOSTS.get(project["tracker"])
    if not value:
        raise ValueError("tracker gitea needs host, such as codeberg.org or gitea.example.com")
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
        self.gitea = self.kind == "gitea"
        if self.kind not in KINDS:
            raise ValueError("unknown tracker")
        self.repo = project["repo"]
        if not re.fullmatch(r"[\w.-]+(?:/[\w.-]+)+", self.repo) or any(
            s in (".", "..") for s in self.repo.split("/")
        ):
            raise ValueError("expected owner/repository")
        self.token_command = project.get("token_command")
        self.token = token(project)
        self.host = host(project)
        self.git_user = "x-access-token" if self.gh else "oauth2"
        if self.gh:
            api = (
                "https://api.github.com"
                if self.host == "github.com"
                else f"https://{self.host}/api/v3"
            )
            self.base = api + "/repos/" + self.repo
        elif self.gitea:
            self.base = f"https://{self.host}/api/v1/repos/" + self.repo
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
        elif self.gitea:
            headers["Authorization"] = "token " + self.token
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
            if exc.code in (401, 403) and self.token_command and not getattr(self, "_refreshed", False):
                # A rotated or expired token: fetch a fresh one once and retry.
                TOKENS.pop(json.dumps(self.token_command), None)
                self.token = token({"token_command": self.token_command})
                self._refreshed = True
                return self.call(path, method, data)
            raise Failure(exc.code, 60) from None
        if len(raw) > 8 * 1024 * 1024:
            raise ValueError("oversize tracker response")
        return json.loads(raw) if raw else None

    def pages(self, path, **params):
        # Gitea caps pages at its MAX_RESPONSE_ITEMS (50 by default) and names the size `limit`.
        size = 50 if self.gitea else 100
        for page in range(1, 1001):
            params.update({"page": page, "limit" if self.gitea else "per_page": size})
            rows = self.call(path + "?" + urllib.parse.urlencode(params))
            yield from rows
            if len(rows) < size:
                return
        raise ValueError("tracker pagination limit")

    def issues(self):
        gl = not (self.gh or self.gitea)  # GitLab names fields and states differently
        extra = {"type": "issues"} if self.gitea else {}
        for i in self.pages(
            "/issues", state="opened" if gl else "open", labels=self.label, **extra
        ):
            if i.get("pull_request") is not None:  # GitHub and Gitea list pull requests as issues
                continue
            yield dict(
                number=i["iid" if gl else "number"],
                title=i["title"],
                body=i.get("description" if gl else "body") or "",
                labels=[v["name"] if isinstance(v, dict) else v for v in i["labels"]],
                updated_at=epoch(i.get("updated_at")),
            )

    def closed(self, n):
        return self.call("/issues/" + str(n))["state"] == "closed"

    def activity(self, n, since):
        """Whether issue ``n`` has a non-system comment created or edited after ``since``."""
        if self.gh or self.gitea:
            stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(since))
            query = {"since": stamp} if self.gitea else {"since": stamp, "per_page": 100}
            rows = self.call(f"/issues/{n}/comments?" + urllib.parse.urlencode(query))
        else:
            rows = self.call(f"/issues/{n}/notes?sort=desc&order_by=updated_at&per_page=50")
        return any(
            not row.get("system")
            and max(epoch(row.get("created_at")) or 0, epoch(row.get("updated_at")) or 0) > since
            for row in rows or []
        )


TOKENS = {}
TOKEN_TTL = 3600


def token(project):
    """Tracker token from ``token_command`` (cached) or the ``token_env`` variable."""
    command = project.get("token_command")
    if not command:
        return os.environ[project["token_env"]]
    if not (isinstance(command, list) and command and all(isinstance(x, str) for x in command)):
        raise ValueError("token_command must be a command as a list of strings")
    key = json.dumps(command)
    cached = TOKENS.get(key)
    if cached and cached[1] > time.monotonic():
        return cached[0]
    result = subprocess.run(command, capture_output=True, timeout=60)
    value = result.stdout.decode().strip()
    if result.returncode or not value:
        raise ValueError(f"token_command failed (exit {result.returncode})")
    TOKENS[key] = (value, time.monotonic() + TOKEN_TTL)
    return value


def epoch(value):
    if not value:
        return None
    from datetime import datetime

    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None
