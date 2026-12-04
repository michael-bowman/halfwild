"""Workspace preparation. Tracker credentials are used for the clone and not stored in it."""

import os
import re
import subprocess
import sys
import time
from pathlib import Path


CA_SETTINGS = ("SSL_CERT_FILE", "SSL_CERT_DIR", "GIT_SSL_CAINFO", "GIT_SSL_CAPATH")


def git(repo, *args, tracker=None):
    env = {
        "PATH": os.defpath,
        "HOME": str(Path.home()),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_TERMINAL_PROMPT": "0",
    }
    # A self-hosted tracker with a private CA: honour the operator's trust settings,
    # as the tracker's own HTTPS client does.
    env.update({k: os.environ[k] for k in CA_SETTINGS if os.environ.get(k)})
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

        env.update(HW_HOST=tracker.host, HW_USER=tracker.git_user, HW_TOKEN=tracker.token)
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
    p = subprocess.run([*cmd, *args], env=env, capture_output=True, timeout=600)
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


def prepare(work, tracker, base, branch):
    """The issue's persistent clone: reused as-is, or created on the issue branch.

    A new clone continues the remote issue branch if it exists. An existing
    clone or git worktree, including one linked into place, is adopted as-is.
    A damaged workspace is set aside, never deleted.
    """
    work = Path(work)
    if (work / ".git").exists():
        # A clone, or an existing worktree the operator placed (or linked) here.
        try:
            git(work, "rev-parse", "--git-dir")
            return "reused"
        except RuntimeError:
            pass
    if work.is_symlink():
        raise RuntimeError(f"workspace link {work} does not lead to a usable repository")
    if work.exists():
        work.rename(work.with_name(f"{work.name}.damaged-{int(time.time())}"))
    work.parent.mkdir(parents=True, exist_ok=True)
    git(
        None,
        "clone",
        "--branch",
        base,
        "https://" + tracker.host + "/" + tracker.repo + ".git",
        str(work),
        tracker=tracker,
    )
    if git(work, "branch", "-r", "--list", "origin/" + branch):
        git(work, "checkout", "-q", "-B", branch, "origin/" + branch)
    else:
        git(work, "checkout", "-q", "-b", branch)
    return "cloned"


if __name__ == "__main__" and sys.argv[1:] == ["credential", "get"]:
    fields = dict(s.rstrip("\n").split("=", 1) for s in sys.stdin if "=" in s)
    if (
        fields.get("host") == os.environ["HW_HOST"]
        and fields.get("protocol") == "https"
    ):
        print("username=" + os.environ.get("HW_USER", "oauth2"))
        print("password=" + os.environ["HW_TOKEN"])
