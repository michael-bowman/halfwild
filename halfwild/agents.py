"""Launch agent CLIs on assignments and read back their scheduling status.

HalfWild does not inspect, restrict or publish the agent's work. The agent runs
in the operator's own environment and owns everything inside the job.
"""

import datetime
import fcntl
import json
import os
import re
import signal
import subprocess
import tempfile
import threading
import time
from collections import deque
from contextlib import ExitStack
from pathlib import Path

from .routes import USAGE_LIMIT, Rejected


class NotStarted(RuntimeError):
    """The CLI failed before accepting the turn, so no agent work happened."""


class InvalidReply(ValueError):
    """A completed agent turn ended without a usable status object."""


REPLY_KEYS = ("status", "depends_on", "consult", "advice")
STATUSES = ("done", "continue", "blocked")


def parse_reply(text):
    """Return the status object that ends the agent's final message.

    Agents write prose around it, so accept the last top-level JSON object that
    carries a recognised key.
    """
    text = text.strip()
    if text.startswith("```") and text.endswith("```"):
        text = text.split("\n", 1)[1].rsplit("```", 1)[0]
    try:
        value = json.loads(text)
        if isinstance(value, dict):
            return value
    except json.JSONDecodeError:
        pass
    decoder = json.JSONDecoder()
    found = None
    position = text.find("{")
    while position != -1:
        try:
            value, end = decoder.raw_decode(text, position)
        except json.JSONDecodeError:
            position = text.find("{", position + 1)
            continue
        if isinstance(value, dict) and any(k in value for k in REPLY_KEYS):
            found = value
        position = text.find("{", end)
    if found is None:
        raise InvalidReply("final message had no HalfWild status object")
    return found


REPO_PREFIX = "repo:"


def repo_instructions(value):
    """The repository-relative path of a `repo:` instructions setting, else None.

    Raises ValueError for a `repo:` value that is not a plain relative path.
    HalfWild never reads the file; the agent does, inside its own checkout."""
    if not value.startswith(REPO_PREFIX):
        return None
    path = value[len(REPO_PREFIX):]
    if not path.strip():
        raise ValueError("instructions: repo: needs a path relative to the repository root")
    if path.startswith("/"):
        raise ValueError("instructions: repo: path must be relative to the repository root, not absolute")
    if ".." in path.replace("\\", "/").split("/"):
        raise ValueError("instructions: repo: path must not contain '..' segments")
    return path


def instructions_line(value):
    path = repo_instructions(value)
    if path is None:
        return f"Before starting, read the project instructions: {value}"
    return f"Before starting, read the project instructions in your repository checkout: {path}"


def prompt(job):
    """Assignment text. The issue is the work; HalfWild adds only logistics."""
    report = job.get("report", "halfwild report")
    lines = [
        f"HalfWild assigned you issue #{job['number']} in {job['repo']}: {job['title']}",
        "",
        f"Your working directory is this issue's own clone of {job['repo']} on branch "
        f"{job['branch']} (based on {job['base']}). It persists between your turns, so "
        "uncommitted work is still here next time. Do whatever the issue asks, with your "
        "own tools and access. You own the work end to end, including commits, pushes, "
        "reviews, comments and closing the issue. HalfWild only schedules work: it does not "
        "inspect, test or publish anything you do. The issue counts as finished when it is "
        "closed on the tracker.",
        "",
        "Put temporary files in $TMPDIR, this issue's own temporary directory (kept between "
        "your turns, removed after the issue is closed), never in hard-coded /tmp paths.",
    ]
    if job.get("stage"):
        stage = job["stage"]
        lines += ["", f"Reserved stage: {stage}. Lane: {job.get('lane') or 'flexible'}."]
        if job.get("measurement"):
            lines.append("Timed measurement waits ignore routine comments and edits. Read the latest "
                         "scope and comments on resume. Holds still apply. Owner blocks still wake on replies.")
        if job.get("parallel"):
            lines += [
                "Use only isolated resources, your issue branch, saved evidence and private scratch. "
                "No merge, deployment, registry edit, migration or other shared change. "
                "For routine integration, finish review and branch CI, replace halfwild:parallel "
                "and halfwild:verify with halfwild:release and checkpoint with continue. "
                "For migration, infrastructure or recovery clear all stage labels for a fully "
                "exclusive turn. Relabeling never changes this turn's access."
            ]
            if stage == "verify":
                lines.append("Check the saved release and sample interval. Separate restarts and "
                             "warmup. Do not change live state.")
        else:
            if stage == "release":
                lines.append("Routine integration only. A confined offline calculation may run alongside. "
                             "If migration, infrastructure work or recovery is needed, remove the release "
                             "label and checkpoint for a fully exclusive turn before proceeding.")
            lines.append("Protect the current revision. Check review, exact-head CI and main CI, "
                         "coordinate compatible ready changes and verify immediate live health. "
                         "For follow-up on saved evidence replace the stage labels with "
                         "halfwild:parallel and halfwild:verify, add halfwild:measurement for "
                         "a timed sample, record the baseline, revision and next step, and checkpoint. "
                         "Do not occupy a slot waiting for samples or leave a live operation unresolved.")
    elif job.get("parallel"):
        lines += [
            "",
            "This is a parallel turn. Use only isolated resources, your issue branch and "
            "$TMPDIR. Avoid shared ports, containers and writable data. Do not merge, deploy, "
            "migrate or change shared infrastructure during this turn. If integration is needed, "
            "remove only the halfwild:parallel label, checkpoint and report continue. Wait for "
            "an exclusive turn to rebase, recheck CI and integrate. If you cannot remove the "
            "label, report the blocker.",
        ]
    if job.get("instructions"):
        lines += ["", instructions_line(job["instructions"])]
    if job.get("woken"):
        lines += ["", "You were woken because the issue has new comments or edits since your last turn. Read them first."]
    if job.get("allowance"):
        lines += ["", job["allowance"]]
    if job.get("deadline"):
        lines += [
            "",
            f"This turn ends at {job['deadline']}. If the file {job.get('stop_file', 'stop-requested')} "
            "appears, report a checkpoint and stop. Anything still running when the turn ends is "
            "stopped; start long-lived services outside this turn.",
        ]
    lines += [
        "",
        "Tell the scheduler where things stand with the report command, at any point during "
        "the turn (the last report wins):",
        f"  {report} --status done              your part is finished (issue closed, or a review is waiting on people)",
        f"  {report} --status continue --checkpoint \"...\"   you want another turn; the checkpoint is passed back to you",
        f"  {report} --status continue --not-before TIME --reason \"...\"   real time must pass first (a billing window, "
        "propagation, a scheduled event): resume at TIME (ISO-8601 UTC or +48h); do not use blocked or your own timers for this",
        f"  {report} --status blocked --reason \"...\"        you need the owner; explain on the issue yourself as well",
        f"  {report} --depends-on N --reason \"...\"          wait until tracker issue #N is closed, then resume",
    ]
    if job.get("ladder"):
        lines.append(
            f"  {report} --consult \"question\" --tried \"...\" --observed \"...\" [--follow-up]   ask a technical consultant"
        )
    lines.append(
        'If you cannot run it, end your final message with the same as JSON, e.g. {"status":"continue","checkpoint":"..."}.'
    )
    if job.get("checkpoint"):
        lines += ["", "Your checkpoint from the previous turn:", job["checkpoint"]]
    if job.get("closed_dependencies"):
        lines += ["", "These dependencies are now closed: " + ", ".join(f"#{n}" for n in job["closed_dependencies"])]
    if job.get("history"):
        lines += ["", "Consultations for this issue so far:", json.dumps(job["history"], ensure_ascii=False)]
    lines += ["", "Issue description:", job.get("description") or "(empty)"]
    return "\n".join(lines)


def consultant_prompt(job):
    report = job.get("report", "halfwild report")
    return "\n".join([
        f"A coding agent working on issue #{job['number']} in {job['repo']} ({job['title']}) "
        "asked for technical advice. Your working directory is that issue's clone, for reference.",
        "Answer the latest question in the history. Then record your advice with "
        f'{report} --advice "specific actionable advice", or end your final message with '
        '{"advice":"..."}.',
        "",
        "Consultation history (latest question last):",
        json.dumps(job.get("history", []), ensure_ascii=False),
        "",
        "Issue description:",
        job.get("description") or "(empty)",
    ])


BASE_REASONING = ("low", "medium", "high", "xhigh")
CODEX_REASONING = (*BASE_REASONING, "max", "ultra", "persistent")
REASONING = CODEX_REASONING
REASONING_SUPPORT = {
    "codex": CODEX_REASONING,
    "claude": BASE_REASONING,
    "opencode": BASE_REASONING,
    "antigravity": BASE_REASONING,
    "openclaw": ("low", "medium", "high"),
}
FAST_SUPPORT = ("codex",)


def check_settings(kind, reasoning=None, fast=False):
    """Refuse settings an adapter cannot honour rather than silently ignoring them."""
    if reasoning and reasoning not in REASONING_SUPPORT.get(kind, ()):
        raise ValueError(f"{kind} does not support reasoning level {reasoning!r}")
    if fast and kind not in FAST_SUPPORT:
        raise ValueError(f"{kind} has no fast mode")


def invocation(kind, cfg, model, rid, request_file, *, session=None, reasoning=None, fast=False):
    """Headless command line for one turn. ``args`` are the operator's own flags,
    for example the agent's permission settings; HalfWild adds none of its own."""
    check_settings(kind, reasoning, fast)
    exe = list(cfg.get("command", [kind]))
    extra = list(cfg.get("args", []))
    if kind == "codex":
        tuning = (["-c", f'model_reasoning_effort="{reasoning}"'] if reasoning else []) + (
            ["-c", 'service_tier="fast"'] if fast else []
        )
        if session:
            return exe + ["exec", "resume", "--json", "-m", model] + tuning + extra + [session, "-"]
        return exe + ["exec", "--json", "-m", model] + tuning + extra + ["-"]
    if kind == "claude":
        return exe + [
            "-p",
            *(["--resume", session] if session else ["--session-id", rid]),
            "--model",
            model,
            *(["--effort", reasoning] if reasoning else []),
            "--output-format",
            "stream-json",
            "--verbose",
        ] + extra
    if kind == "opencode":
        chosen = f"{model}#{reasoning}" if reasoning and "#" not in model else model
        return exe + ["run", "--standalone", "--format", "json", "-m", chosen] + (
            ["--session", session] if session else []
        ) + extra + [
            "--file",
            str(request_file),
            "Carry out the HalfWild assignment in the attached file.",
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
            session or rid,
            *(["--thinking", reasoning] if reasoning else []),
            "--json",
        ] + extra + ["--message-file", str(request_file)]
    if kind == "antigravity":
        # Antigravity CLI takes the prompt only as the -p argument; it does not
        # read stdin, and "-p -" sends a literal "-". The assignment stays in
        # request.txt (no argv size limit) and the prompt points the agent at it.
        return exe + [
            "--output-format",
            "stream-json",
            "--model",
            model,
            *(["--effort", reasoning] if reasoning else []),
            *(["--conversation", session] if session else []),
            "--disable-slash-commands",
        ] + extra + ["-p", f"Carry out the HalfWild assignment in {request_file}."]
    raise ValueError("unsupported agent")


def session_id(kind, lines, rid, resumed=None):
    """The agent's own conversation identity, for resuming on the next turn."""
    if kind in ("claude", "openclaw"):
        return resumed or rid
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if kind == "codex" and event.get("type") == "thread.started" and event.get("thread_id"):
            return event["thread_id"]
        if kind == "antigravity" and event.get("conversation_id"):
            return event["conversation_id"]
        if kind == "opencode":
            found = event.get("sessionID") or (event.get("part") or {}).get("sessionID")
            if found:
                return found
    return resumed


# Adapters that receive the request on stdin rather than as a file named in argv.
STDIN_ADAPTERS = ("codex", "claude")

# Native events that prove the CLI accepted the request.
ACK_EVENTS = {
    "type": ("thread.started", "turn.started", "system", "step_start", "text"),
    "event": ("init", "step_update"),
}


def acknowledged(event):
    return isinstance(event, dict) and any(
        event.get(field) in values for field, values in ACK_EVENTS.items()
    )


def decode(kind, lines):
    events = []
    for line in lines:
        try:
            events.append(json.loads(line))
        except ValueError:
            pass
    events = [e for e in events if isinstance(e, dict)]
    found = None
    if kind == "codex":
        found = next(
            (
                e["item"]["text"]
                for e in reversed(events)
                if (e.get("item") or {}).get("type") == "agent_message"
            ),
            None,
        )
    elif kind == "claude":
        found = next(
            (
                e["result"]
                for e in reversed(events)
                if e.get("type") == "result" and not e.get("is_error")
            ),
            None,
        )
    elif kind == "opencode":
        texts = [e["part"]["text"] for e in events if e.get("type") == "text"]
        found = "".join(texts) if texts else None
    elif kind == "antigravity":
        found = next(
            (
                e["result"].get("response")
                for e in reversed(events)
                if e.get("event") == "result"
                and isinstance(e.get("result"), dict)
                and e["result"].get("status") != "ERROR"
            ),
            None,
        )
    elif kind == "openclaw":
        try:
            d = json.loads("".join(lines))
            d = d.get("result", d)
            texts = [x["text"] for x in d["payloads"] if x.get("text")]
            found = "\n".join(texts) if texts else None
        except (ValueError, KeyError, TypeError, AttributeError):
            found = None
    else:
        raise ValueError("unsupported agent")
    if not isinstance(found, str) or not found.strip():
        raise InvalidReply("completed session returned no final response")
    return found


def route_error(lines):
    """Only CLI error envelopes are fallback authority."""
    terminal = []
    # OpenClaw returns one pretty-printed terminal envelope rather than JSONL.
    try:
        envelope = json.loads("".join(lines))
    except ValueError:
        envelope = None
    if (
        isinstance(envelope, dict)
        and isinstance(envelope.get("error"), dict)
        and not envelope.get("result")
        and not envelope.get("payloads")
    ):
        terminal.append(envelope["error"])
    useful = False
    resets_at = None
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        # Claude Code also reports a rejected request in structured fields:
        # "api_error": "usage_limit_reached" with rate_limit_info.resetsAt, on
        # the assistant and result events and in a preceding rate_limit_event.
        if isinstance(event.get("api_error"), str):
            terminal.append(event["api_error"])
        params = event.get("api_error_params")
        info = event.get("rate_limit_info") if kind == "rate_limit_event" else (
            params.get("rate_limit_info") if isinstance(params, dict) else None
        )
        if (
            isinstance(info, dict)
            and info.get("status") == "rejected"
            and isinstance(info.get("resetsAt"), (int, float))
        ):
            resets_at = info["resetsAt"]
        if (
            kind in ("text", "content_block_delta")
            or (event.get("item") or {}).get("type") == "agent_message"
        ):
            useful = True
        if kind == "assistant" and not event.get("error"):
            useful = True
        if kind == "assistant" and event.get("error"):
            terminal.append(event["error"])
        if event.get("event") == "result" and isinstance(event.get("result"), dict):
            outcome = event["result"]
            if outcome.get("status") == "ERROR" or outcome.get("error"):
                terminal.append(outcome.get("error") or outcome.get("status"))
            elif outcome.get("response"):
                useful = True
        if kind in ("error", "turn.failed") or (
            kind == "result" and event.get("is_error")
        ):
            terminal.append(
                event.get("error") or event.get("message") or event.get("result")
            )
    if useful:
        return
    message = json.dumps(terminal).lower()
    if any(
        x in message
        for x in (
            "authentication_error",
            "authentication_failed",
            "invalid_grant",
            "oauth token has expired",
            "invalid authentication credentials",
            "invalid authentication token",
            "invalid bearer token",
            "failed to authenticate",
            "invalid api key",
            "not logged in",
        )
    ):
        raise Rejected(
            "authentication rejected; refresh the selected profile",
            None,
            account_limit=True,
        )
    if any(
        x in message
        for x in (
            "user location is not supported",
            "location is not eligible",
            "location_not_eligible",
        )
    ):
        raise Rejected(
            "provider rejected the account location; resolve with the provider",
            None,
            account_limit=True,
        )
    # Antigravity CLI ends a turn that hit a Google AI plan limit with a
    # result error such as "RESOURCE_EXHAUSTED (code 429): You have exhausted
    # your quota on this model." or Gemini's "You have exhausted your capacity
    # on this model. Your quota will reset after 18h31m7s." It retries short
    # rate limits itself, so a terminal quota error is a limit on the login.
    if any(
        x in message
        for x in (
            "resource_exhausted",
            "exhausted your quota",
            "exhausted your capacity",
            "individual quota reached",
        )
    ):
        resets_at = gemini_reset(message)
        raise Rejected(
            USAGE_LIMIT,
            max(1, resets_at - time.time()) if resets_at else 300,
            account_limit=True,
        )
    if any(
        x in message
        for x in (
            "model_not_found",
            "providermodelnotfounderror",
            "model has been deprecated",
            "model has been retired",
            "model not found",
            "unknown model",
            "model is not supported",
            "model is not available",
            "model does not exist",
            "model you specified",
            "model is unsupported",
            "does not support the model",
            "is not supported when using",
        )
    ):
        raise Rejected("model unavailable")
    if "agent harness runtime" in message and "is unavailable" in message:
        raise Rejected("adapter runtime unavailable")
    # Claude Code reports subscription limits as "Claude AI usage limit
    # reached|EPOCH" or "You've hit your (session|weekly|5-hour) limit · resets ...".
    claude_limit = "usage limit reached" in message or re.search(
        r"hit your (?:[\w-]+ )?limit", message
    )
    if claude_limit or any(
        x in message
        for x in (
            "rate_limit_exceeded",
            "rate limit reached",
            "usage_limit_reached",
            "usage limit has been reached",
        )
    ):
        reset = re.search(r"(?:retry.after|retry in)[^0-9]{0,8}(\d+)", message)
        absolute = re.search(r"(?:resets_at[^0-9]{0,8}|limit reached\|)(\d{10})", message)
        if resets_at is None and absolute:
            resets_at = int(absolute[1])
        if resets_at is None:
            resets_at = utc_clock_reset(message)
        if resets_at is not None:
            delay = max(1, resets_at - time.time())
        else:
            delay = max(1, int(reset[1])) if reset else 300
        raise Rejected(
            USAGE_LIMIT,
            delay,
            account_limit=bool(claude_limit) or "usage_limit" in message or "usage limit" in message,
        )


def gemini_reset(message, now=None):
    """Epoch at which a Google AI quota error says the quota returns, or None.

    Reads "reset after 18h31m7s", a google.rpc RetryInfo "retryDelay": "34s"
    and an ISO-8601 UTC time after "reset" (as ``agy usage`` prints them).
    """
    now = time.time() if now is None else now
    after = re.search(r"reset(?:s)? after ((?:\d+h)?(?:\d+m)?(?:\d+(?:\.\d+)?s)?)", message)
    if after and after[1]:
        parts = re.findall(r"(\d+(?:\.\d+)?)([hms])", after[1])
        seconds = sum(float(n) * {"h": 3600, "m": 60, "s": 1}[u] for n, u in parts)
        return now + seconds
    delay = re.search(r'retrydelay\\?"?\s*:\s*\\?"(\d+(?:\.\d+)?)s', message)
    if delay:
        return now + float(delay[1])
    stamp = re.search(r"reset\w*[^0-9]{0,24}(\d{4}-\d{2}-\d{2}t\d{2}:\d{2}:\d{2})(?:\.\d+)?z", message)
    if stamp:
        moment = datetime.datetime.strptime(stamp[1], "%Y-%m-%dt%H:%M:%S")
        at = moment.replace(tzinfo=datetime.timezone.utc).timestamp()
        return at if at > now else None
    return None


def utc_clock_reset(message, now=None):
    """Epoch of "resets 6:20pm (utc)" in a lower-cased message, or None.

    Only a time stated in UTC is trusted; the next such time after now is used.
    """
    match = re.search(r"resets (\d{1,2})(?::(\d{2}))?\s*(am|pm)\s*\(utc\)", message)
    if not match:
        return None
    hour = int(match[1]) % 12 + (12 if match[3] == "pm" else 0)
    minute = int(match[2] or 0)
    if hour > 23 or minute > 59:
        return None
    now = time.time() if now is None else now
    day = now - now % 86400
    at = day + hour * 3600 + minute * 60
    return at if at > now else at + 86400


def observed_models(kind, lines):
    """Collect provider-reported model names from native envelopes when available."""
    candidates = []
    if kind == "openclaw":
        try:
            obj = json.loads("".join(lines))
            meta = obj.get("result", obj).get("meta", {}).get("agentMeta", {})
            candidates.append(meta.get("model"))
        except (ValueError, AttributeError):
            pass
    else:
        for line in lines:
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
            if (
                kind == "claude"
                and obj.get("type") == "system"
                and obj.get("subtype") == "init"
            ):
                candidates.append(obj.get("model"))
            elif kind == "claude" and obj.get("type") == "result":
                candidates.extend((obj.get("modelUsage") or {}).keys())
            elif kind == "codex" and obj.get("type") in (
                "thread.started",
                "turn.started",
            ):
                candidates.append(obj.get("model"))
            elif kind == "antigravity" and obj.get("event") == "init":
                candidates.append((obj.get("init") or {}).get("model"))
    return sorted(
        {
            v
            for v in candidates
            if isinstance(v, str) and re.fullmatch(r"[a-zA-Z0-9._:/-]{1,150}", v)
        }
    )


def environment(cfg, strip=(), extra=None):
    """The operator's environment, with the login profile as HOME if one is set."""
    env = dict(os.environ)
    for name in (*strip, *cfg.get("unset_env", ())):
        env.pop(name, None)
    if cfg.get("profile"):
        profile = Path(cfg["profile"]).expanduser()
        if not profile.is_dir():
            raise Rejected("configured login profile unavailable")
        env["HOME"] = str(profile.resolve())
    env.update({k: str(v) for k, v in cfg.get("env", {}).items()})
    env.update(extra or {})
    return env


# Process custody. The worker becomes a child subreaper, so anything the agent
# starts, even double-forked daemons, is reparented to the worker rather than
# PID 1 and can be found and stopped when the turn ends. Works in containers.
PR_SET_CHILD_SUBREAPER = 36


def become_subreaper():
    try:
        import ctypes

        libc = ctypes.CDLL(None, use_errno=True)
        return libc.prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) == 0
    except (OSError, AttributeError):
        return False


def descendants(root_pid=None):
    """PIDs whose parent chain leads to ``root_pid`` (default: this process)."""
    root_pid = root_pid or os.getpid()
    parents = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            fields = (entry / "stat").read_text().rsplit(")", 1)[1].split()
        except (OSError, IndexError):
            continue
        if fields[0] != "Z":
            parents[int(entry.name)] = int(fields[1])
    found, frontier = set(), {root_pid}
    while frontier:
        frontier = {pid for pid, parent in parents.items() if parent in frontier} - found
        found |= frontier
    return sorted(found)


def reap():
    while True:
        try:
            pid, _ = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return
        if pid == 0:
            return


def stop_processes(pids, grace):
    """Wait up to ``grace`` seconds, then TERM, then KILL whatever remains."""
    deadline = time.monotonic() + grace
    while pids and time.monotonic() < deadline:
        reap()
        pids = [p for p in pids if p in descendants()]
        if pids:
            time.sleep(0.2)
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for pid in pids:
            try:
                os.kill(pid, sig)
            except ProcessLookupError:
                pass
        end = time.monotonic() + 5
        while pids and time.monotonic() < end:
            reap()
            pids = [p for p in pids if p in descendants()]
            if pids:
                time.sleep(0.1)
    reap()


def kill_tree(proc):
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    for pid in descendants():
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


class Turn(dict):
    """Outcome of one agent turn: reply, session, timed_out, survivors."""


def read_status(run_dir):
    path = Path(run_dir) / "status.json"
    if not path.exists():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def run_agent(
    kind,
    cfg,
    model,
    rid,
    work,
    request,
    ack,
    before_launch,
    *,
    run_dir=None,
    session=None,
    reasoning=None,
    fast=False,
    strip_env=(),
    extra_env=None,
):
    """Run one agent turn in ``work`` and return a Turn."""
    run_dir = Path(run_dir or work.parent)
    request_file = run_dir / "request.txt"
    request_file.write_text(request, encoding="utf-8")
    limit = cfg.get("timeout", 3600)
    warn_at = max(0, limit - cfg.get("warning", min(300, limit * 0.1)))
    with ExitStack() as stack:
        if cfg.get("exclusive_profile") is True and cfg.get("profile"):
            # Some CLIs rotate refresh tokens; one turn at a time per profile.
            lock_path = Path(cfg["profile"]).expanduser() / ".halfwild-session.lock"
            lock = stack.enter_context(lock_path.open("a"))
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Rejected("dedicated authentication profile busy", 5) from None
        env = environment(cfg, strip_env, extra_env)
        become_subreaper()
        attempt = session
        start = time.monotonic()
        while True:
            elapsed = time.monotonic() - start
            if elapsed >= limit:
                return Turn(session=session, timed_out=True, survivors=[], resumed=False,
                            reply={"status": "continue", "reason": "resume used remaining time"})
            outcome = launch(
                kind, cfg, model, rid, work, request, request_file, run_dir, env, attempt,
                reasoning, fast, limit - elapsed, max(0, warn_at - elapsed), ack, before_launch,
            )
            if attempt and not outcome["accepted"] and outcome["code"] and not outcome["timed_out"]:
                # The saved conversation could not be resumed; start fresh.
                attempt = None
                (run_dir / "resume-failed.txt").write_text(outcome["stderr"][-4000:], encoding="utf-8")
                continue
            break
    lines, code = outcome["lines"], outcome["code"]
    turn = Turn(
        session=session_id(kind, lines, rid, attempt),
        timed_out=outcome["timed_out"],
        survivors=outcome["survivors"],
        resumed=bool(attempt),
    )
    (run_dir / "native-route.json").write_text(
        json.dumps(
            {
                "adapter": kind,
                "requested_model": model,
                "reasoning": reasoning,
                "fast": fast,
                "resumed": bool(attempt),
                "reported_models": observed_models(kind, lines),
            }
        )
    )
    reported = read_status(run_dir)
    if outcome["timed_out"]:
        turn["interrupted"] = not reported
        turn["reply"] = reported or {
            "status": "continue",
            "checkpoint": f"The previous turn was stopped at its {limit}s deadline before reporting.",
        }
        return turn
    route_error(lines)
    if code:
        if not outcome["accepted"]:
            raise NotStarted(f"{kind} exit {code} before accepting the turn: {category(outcome)}")
        turn["interrupted"] = not reported
        turn["reply"] = reported or {
            "status": "continue",
            "checkpoint": f"The previous turn ended with {kind} exit {code} ({category(outcome)}).",
        }
        return turn
    if reported:
        turn["reply"] = reported
        return turn
    reply = decode(kind, lines)
    if not outcome["accepted"]:
        ack()
    turn["reply"] = parse_reply(reply)
    return turn


def category(outcome):
    msg = (outcome["stderr"] + " " + "".join(outcome["lines"])[-4096:]).lower()
    return next(
        (
            s
            for s in (
                "unauthorized",
                "not logged in",
                "model not found",
                "rate limit",
                "unknown model",
                "unknown option",
                "permission denied",
                "not found",
                "auth",
                "unrecognized",
                "missing",
            )
            if s in msg
        ),
        "CLI failure",
    )


def launch(kind, cfg, model, rid, work, request, request_file, run_dir, env, session,
           reasoning, fast, limit, warn_at, ack, before_launch):
    args = invocation(kind, cfg, model, rid, request_file, session=session, reasoning=reasoning, fast=fast)
    stop_file = run_dir / "stop-requested"
    with tempfile.TemporaryFile() as err, tempfile.TemporaryFile() as inp:
        inp.write(request.encode() if kind in STDIN_ADAPTERS else b"")
        inp.seek(0)
        before_launch()
        with subprocess.Popen(
            args,
            cwd=work,
            env=env,
            stdin=inp,
            stdout=subprocess.PIPE,
            stderr=err,
            text=True,
            start_new_session=True,
        ) as proc:
            expired = threading.Event()

            def warn():
                if proc.poll() is None:
                    stop_file.write_text(json.dumps({"at": time.time(), "deadline_seconds": limit}))

            def expire():
                if proc.poll() is None:
                    expired.set()
                    kill_tree(proc)

            timers = [threading.Timer(warn_at, warn), threading.Timer(limit, expire)]
            for t in timers:
                t.daemon = True
                t.start()
            lines = []
            state = {"accepted": False}
            log = (run_dir / "agent.log").open("a", encoding="utf-8")

            def read():
                # Keep initial session metadata and the final report on long runs.
                head_size = tail_size = 0
                tail = deque()
                for line in proc.stdout:
                    log.write(line)
                    if not tail and head_size + len(line) <= 2_000_000:
                        lines.append(line)
                        head_size += len(line)
                    else:
                        tail.append(line)
                        tail_size += len(line)
                        while tail_size > 2_000_000 and len(tail) > 1:
                            tail_size -= len(tail.popleft())
                    if not state["accepted"]:
                        try:
                            event = json.loads(line)
                        except ValueError:
                            continue
                        if acknowledged(event):
                            ack()
                            state["accepted"] = True
                lines.extend(tail)

            reader = threading.Thread(target=read, daemon=True)
            reader.start()
            code = proc.wait()
            for t in timers:
                t.cancel()
            # A background process can keep the output pipe open after the CLI exits.
            reader.join(2)
            survivors = descendants()
            if survivors:
                log.write(json.dumps({"halfwild": "stopping processes left running", "pids": survivors}) + "\n")
                log.flush()
                stop_processes(survivors, cfg.get("grace", 10))
            reader.join(10)
            log.close()
            accepted = state["accepted"]
        err.seek(0)
        stderr = err.read(65536).decode(errors="replace")
    return dict(lines=lines, code=code, accepted=accepted, timed_out=expired.is_set(),
                survivors=survivors, stderr=stderr)
