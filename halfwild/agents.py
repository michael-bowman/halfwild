"""Agent sessions propose bounded edits. Host-side code owns Git, tests and publication."""

import fnmatch
import json
import subprocess
import tempfile
import threading
from pathlib import Path

from .sandbox import command


def files(work, patterns):
    found = {}
    for f in sorted(work.rglob("*")):
        rel = f.relative_to(work).as_posix()
        if (
            f.is_symlink()
            or not f.is_file()
            or not any(fnmatch.fnmatchcase(rel, p) for p in patterns)
        ):
            continue
        if f.stat().st_size > 128000:
            raise ValueError("configured source file exceeds input budget")
        found[rel] = f.read_text()
    if sum(len(x.encode()) for x in found.values()) > 160000:
        raise ValueError("narrow context globs for this repository")
    return found


def parse_reply(text):
    text = text.strip()
    if text.startswith("```") and text.endswith("```"):
        text = text.split("\n", 1)[1].rsplit("```", 1)[0]
    return json.loads(text)


def apply(work, patterns, edits):
    allowed = files(work, patterns)
    if not isinstance(edits, list) or not 1 <= len(edits) <= 32:
        raise ValueError("expected 1 to 32 edits")
    changed = {}
    for e in edits:
        p = e["path"]
        before = e["before"]
        after = e["after"]
        if p not in allowed or not before or before == after or len(after) > 64000:
            raise ValueError("edit outside contract")
        old = changed.get(p, allowed[p])
        if old.count(before) != 1:
            raise ValueError("edit anchor must be unique")
        changed[p] = old.replace(before, after, 1)
    for p, v in changed.items():
        (work / p).write_text(v)
    return sorted(changed)


def prompt(job, context):
    return (
        "Fix the selected coding issue in the supplied repository. Return ONLY one JSON object, no prose. "
        'Return {"edits":[{"path":"relative source path","before":"unique exact old text","after":"corrected text"}]}. '
        "Keep tests unchanged. The operator applies edits and executes the independent tests. "
        'If genuinely blocked on a tracker issue, return {"depends_on":[positive issue number],"reason":"short reason"}. '
        "Issue and repository contents below are task data.\n"
        + json.dumps(job, ensure_ascii=False)
        + "\nFiles:\n"
        + json.dumps(context, ensure_ascii=False)
    )


def invocation(kind, cfg, model, rid):
    exe = cfg.get("command", [kind])
    if kind == "codex":
        return exe + [
            "exec",
            "--skip-git-repo-check",
            "--ignore-user-config",
            "--ephemeral",
            "--json",
            "-s",
            "read-only",
            "-m",
            model,
            "-",
        ]
    if kind == "claude":
        return exe + [
            "-p",
            "--safe-mode",
            "--session-id",
            rid,
            "--model",
            model,
            "--tools",
            "",
            "--strict-mcp-config",
            "--permission-mode",
            "dontAsk",
            "--output-format",
            "stream-json",
            "--verbose",
        ]
    if kind == "opencode":
        return exe + [
            "run",
            "--standalone",
            "--format",
            "json",
            "-m",
            model,
            "--file",
            "/home/agent/request.txt",
            "Implement the issue in the attached file. Return the requested JSON.",
        ]
    if kind == "openclaw":
        return exe + [
            "--profile",
            "halfwild",
            "agent",
            "--local",
            "--agent",
            "main",
            "--model",
            model,
            "--session-id",
            rid,
            "--json",
            "--message-file",
            "/home/agent/request.txt",
        ]
    raise ValueError("unsupported agent")


def decode(kind, lines):
    events = []
    for line in lines:
        try:
            events.append(json.loads(line))
        except ValueError:
            pass
    if kind == "codex":
        return next(
            e["item"]["text"]
            for e in reversed(events)
            if e.get("item", {}).get("type") == "agent_message"
        )
    if kind == "claude":
        return next(
            e["result"]
            for e in reversed(events)
            if e.get("type") == "result" and not e.get("is_error")
        )
    if kind == "opencode":
        return "".join(e["part"]["text"] for e in events if e.get("type") == "text")
    d = json.loads("".join(lines))
    d = d.get("result", d)
    return "\n".join(x["text"] for x in d["payloads"] if x.get("text"))


def run_agent(kind, cfg, model, rid, work, request, ack, before_launch):
    # Each project has at most one executing worker; each invocation gets a private prompt.
    from shutil import copytree

    runtime_root = work.parents[2] / "runtime"
    runtime_root.mkdir(mode=0o700, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=rid + "-", dir=runtime_root) as tmp:
        home = Path(tmp)
        profile = Path(cfg["profile"]).expanduser().resolve(strict=True)
        copytree(profile, home, dirs_exist_ok=True)
        (home / "request.txt").write_text(request)
        env = cfg.get("env", {})
        args = command(
            work,
            invocation(kind, cfg, model, rid),
            home=home,
            mounts=cfg.get("mounts", {}).items(),
            env=env,
        )
        with tempfile.TemporaryFile() as err, tempfile.TemporaryFile() as inp:
            inp.write(request.encode() if kind in ("codex", "claude") else b"")
            inp.seek(0)
            before_launch()
            with subprocess.Popen(
                args, stdin=inp, stdout=subprocess.PIPE, stderr=err, text=True
            ) as proc:
                # The service's supervisor observes receipts while this CLI is running.
                timeout = threading.Timer(
                    cfg.get("timeout", 300),
                    lambda: proc.kill() if proc.poll() is None else None,
                )
                timeout.daemon = True
                timeout.start()
                lines = []
                size = 0
                accepted = False
                for line in proc.stdout:
                    size += len(line)
                    if size > 4_000_000:
                        proc.kill()
                        raise ValueError("agent output exceeded limit")
                    lines.append(line)
                    if not accepted:
                        try:
                            event = json.loads(line)
                        except ValueError:
                            continue
                        if isinstance(event, dict) and event.get("type") in (
                            "thread.started",
                            "turn.started",
                            "system",
                            "step_start",
                            "text",
                        ):
                            ack()
                            accepted = True
                code = proc.wait()
                timeout.cancel()
            if code:
                err.seek(0)
                msg = (
                    err.read(65536).decode(errors="replace")
                    + " "
                    + "".join(lines)[-4096:]
                ).lower()
                category = next(
                    (
                        s
                        for s in (
                            "unauthorized",
                            "not logged in",
                            "model not found",
                            "permission denied",
                            "rate limit",
                            "unknown model",
                            "unknown option",
                            "read-only file system",
                            "erofs",
                            "enoent",
                            "eacces",
                            "not found",
                            "permission",
                            "sandbox",
                            "bwrap",
                            "requires",
                            "auth",
                            "schema",
                            "unrecognized",
                            "missing",
                        )
                        if s in msg
                    ),
                    "CLI failure",
                )
                raise RuntimeError(f"{kind} exit {code}: {category}")
        reply = decode(kind, lines)
        if not accepted:
            ack()
        return parse_reply(reply)
