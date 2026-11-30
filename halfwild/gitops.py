"""Operator-owned checkouts. No tracker secrets enter the verifier or agent sandbox."""

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path


def git(repo, *args, tracker=None):
    env = {
        "PATH": os.defpath,
        "HOME": str(Path.home()),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_AUTHOR_NAME": "HalfWild",
        "GIT_AUTHOR_EMAIL": "halfwild@localhost",
        "GIT_COMMITTER_NAME": "HalfWild",
        "GIT_COMMITTER_EMAIL": "halfwild@localhost",
    }
    opts = [
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "http.followRedirects=false",
        "-c",
        "protocol.file.allow=never",
        "-c",
        "credential.helper=",
    ]
    if tracker:
        import shlex

        env.update(HW_HOST=tracker.host, HW_TOKEN=tracker.token)
        helper = (
            "!"
            + shlex.quote(sys.executable)
            + " "
            + shlex.quote(str(Path(__file__).resolve()))
            + " credential"
        )
        opts += ["-c", "credential.helper=" + helper]
    cmd = ["git", *opts]
    if repo is not None:
        cmd += ["-C", str(repo)]
    p = subprocess.run([*cmd, *args], env=env, capture_output=True, timeout=120)
    if p.returncode:
        raise RuntimeError("git " + args[0] + " failed" + diagnostic(p.stderr))
    return p.stdout.decode().strip()


def diagnostic(stderr):
    """Last meaningful stderr line, with any URL credentials removed."""
    lines = [
        line.strip()
        for line in stderr.decode(errors="replace").splitlines()
        if line.strip() and not line.startswith("hint:")
    ]
    if not lines:
        return ""
    line = re.sub(r"(://)[^/@\s]+@", r"\1***@", lines[-1])
    return ": " + line[:200]


def subject(issue, title):
    """One-line summary for commits and reviews, e.g. 'Fix #17: Handle empty input'."""
    title = " ".join(str(title or "").split())
    text = f"Fix #{issue}" + (f": {title}" if title else "")
    return text if len(text) <= 100 else text[:97].rstrip() + "..."


def checkout(run, tracker, base):
    repo = run / "checkout"
    work = run / "work"
    git(
        None,
        "clone",
        "--single-branch",
        "--branch",
        base,
        "https://" + tracker.host + "/" + tracker.repo + ".git",
        str(repo),
        tracker=tracker,
    )
    materialize(repo, work)
    return git(repo, "rev-parse", "HEAD")


def materialize(repo, work):
    work.mkdir()
    for rel in git(repo, "-c", "core.quotepath=false", "ls-files", "-z").split("\0"):
        if not rel:
            continue
        source = repo / rel
        if source.is_symlink() or not source.is_file():
            raise ValueError("symlink or submodule requires operator review")
        dest = work / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, dest)


def commit(run, edits, issue, title=""):
    repo = run / "checkout"
    for path in edits:
        shutil.copyfile(run / "work" / path, repo / path)
    git(repo, "add", "--", *edits)
    git(repo, "commit", "-m", subject(issue, title))
    return git(repo, "rev-parse", "HEAD")


if __name__ == "__main__" and sys.argv[1:] == ["credential", "get"]:
    fields = dict(s.rstrip("\n").split("=", 1) for s in sys.stdin if "=" in s)
    if (
        fields.get("host") == os.environ["HW_HOST"]
        and fields.get("protocol") == "https"
    ):
        print(
            "username="
            + ("x-access-token" if os.environ["HW_HOST"] == "github.com" else "oauth2")
        )
        print("password=" + os.environ["HW_TOKEN"])
