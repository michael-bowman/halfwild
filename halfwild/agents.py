"""Launch agent CLIs on assignments and read back their scheduling status.

HalfWild does not inspect, restrict or publish the agent's work. The agent runs
in the operator's own environment and owns everything inside the job.
"""

import fcntl
import json
import os
import re
import subprocess
import tempfile
import threading
from contextlib import ExitStack
from pathlib import Path

from .routes import Rejected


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


def prompt(job):
    """Assignment text. The issue is the work; HalfWild adds only logistics."""
    lines = [
        f"HalfWild assigned you issue #{job['number']} in {job['repo']}: {job['title']}",
        "",
        f"Your working directory is a fresh clone of {job['repo']} on branch "
        f"{job['branch']} (based on {job['base']}, or continuing that branch if it "
        "already existed). Do whatever the issue asks, with your own tools and access. "
        "You own the work end to end, including commits, pushes, reviews, comments and "
        "closing the issue. HalfWild only schedules work: it does not inspect, test or "
        "publish anything you do. The issue counts as finished when it is closed on the tracker.",
        "",
        "End your final message with exactly one JSON object for the scheduler:",
        '  {"status":"done"}  your part is finished (the issue is closed, or a review is waiting on people)',
        '  {"status":"continue","checkpoint":"..."}  you want another turn; the checkpoint is passed back to you',
        '  {"status":"blocked","reason":"..."}  you need the owner; explain on the issue yourself as well',
        '  {"depends_on":[N],"reason":"..."}  wait until tracker issue #N is closed, then resume',
    ]
    if job.get("ladder"):
        lines.append(
            '  {"consult":{"question":"...","tried":"...","observed":"..."}}  ask a technical consultant'
        )
    if job.get("checkpoint"):
        lines += ["", "Your checkpoint from the previous turn:", job["checkpoint"]]
    if job.get("closed_dependencies"):
        lines += ["", "These dependencies are now closed: " + ", ".join(f"#{n}" for n in job["closed_dependencies"])]
    if job.get("history"):
        lines += ["", "Earlier consultations for this issue:", json.dumps(job["history"], ensure_ascii=False)]
    lines += ["", "Issue description:", job.get("description") or "(empty)"]
    return "\n".join(lines)


def consultant_prompt(job):
    return "\n".join([
        f"A coding agent working on issue #{job['number']} in {job['repo']} ({job['title']}) "
        "asked for technical advice. Your working directory is a clone of the repository for reference.",
        "Answer the latest question. End your final message with one JSON object: "
        '{"advice":"specific actionable advice"}.',
        "",
        "Consultation history (latest question last):",
        json.dumps(job.get("history", []), ensure_ascii=False),
        "",
        "Issue description:",
        job.get("description") or "(empty)",
    ])


def invocation(kind, cfg, model, rid, request_file):
    """Headless command line for one turn. ``args`` are the operator's own flags,
    for example the agent's permission settings; HalfWild adds none of its own."""
    exe = list(cfg.get("command", [kind]))
    extra = list(cfg.get("args", []))
    if kind == "codex":
        return exe + ["exec", "--json", "-m", model] + extra + ["-"]
    if kind == "claude":
        return exe + [
            "-p",
            "--session-id",
            rid,
            "--model",
            model,
            "--output-format",
            "stream-json",
            "--verbose",
        ] + extra
    if kind == "opencode":
        return exe + ["run", "--standalone", "--format", "json", "-m", model] + extra + [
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
            rid,
            "--json",
        ] + extra + ["--message-file", str(request_file)]
    if kind == "antigravity":
        # Antigravity CLI reads the prompt from stdin with "-p -".
        return exe + ["--output-format", "stream-json", "--model", model] + extra + ["-p", "-"]
    raise ValueError("unsupported agent")


# Adapters that receive the request on stdin rather than as an attached file.
STDIN_ADAPTERS = ("codex", "claude", "antigravity")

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
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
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
    if any(
        x in message
        for x in (
            "rate_limit_exceeded",
            "rate limit reached",
            "usage_limit_reached",
            "usage limit has been reached",
        )
    ):
        reset = re.search(r"(?:retry.after|retry in)[^0-9]{0,8}(\d+)", message)
        absolute = re.search(r"resets_at[^0-9]{0,8}(\d{10})", message)
        if absolute:
            import time

            delay = max(1, int(absolute[1]) - time.time())
        else:
            delay = max(1, int(reset[1])) if reset else 300
        raise Rejected(
            "provider usage limit",
            delay,
            account_limit="usage_limit" in message or "usage limit" in message,
        )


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
    return sorted(
        {
            v
            for v in candidates
            if isinstance(v, str) and re.fullmatch(r"[a-zA-Z0-9._:/-]{1,150}", v)
        }
    )


def environment(cfg):
    """The operator's environment, with the login profile as HOME if one is set."""
    env = dict(os.environ)
    if cfg.get("profile"):
        profile = Path(cfg["profile"]).expanduser()
        if not profile.is_dir():
            raise Rejected("configured login profile unavailable")
        env["HOME"] = str(profile.resolve())
    env.update({k: str(v) for k, v in cfg.get("env", {}).items()})
    return env


def run_agent(kind, cfg, model, rid, work, request, ack, before_launch):
    """Run one agent turn in ``work`` and return its parsed status object."""
    run = work.parent
    request_file = run / "request.txt"
    request_file.write_text(request, encoding="utf-8")
    with ExitStack() as stack:
        if cfg.get("exclusive_profile") is True and cfg.get("profile"):
            # Some CLIs rotate refresh tokens; one turn at a time per profile.
            lock_path = Path(cfg["profile"]).expanduser() / ".halfwild-session.lock"
            lock = stack.enter_context(lock_path.open("a"))
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Rejected("dedicated authentication profile busy", 5) from None
        env = environment(cfg)
        args = invocation(kind, cfg, model, rid, request_file)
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
            ) as proc:
                limit = cfg.get("timeout", 3600)
                expired = threading.Event()

                def expire():
                    if proc.poll() is None:
                        expired.set()
                        proc.kill()

                timeout = threading.Timer(limit, expire)
                timeout.daemon = True
                timeout.start()
                lines = []
                size = 0
                accepted = False
                with (run / "agent.log").open("w", encoding="utf-8") as log:
                    for line in proc.stdout:
                        log.write(line)
                        size += len(line)
                        if size <= 4_000_000:
                            lines.append(line)
                        if not accepted:
                            try:
                                event = json.loads(line)
                            except ValueError:
                                continue
                            if acknowledged(event):
                                ack()
                                accepted = True
                code = proc.wait()
                timeout.cancel()
            if expired.is_set():
                raise RuntimeError(f"{kind} exceeded the {limit}s agent timeout")
            route_error(lines)
            if code:
                err.seek(0)
                msg = (err.read(65536).decode(errors="replace") + " " + "".join(lines)[-4096:]).lower()
                category = next(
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
                raise RuntimeError(f"{kind} exit {code}: {category}")
        evidence = {
            "adapter": kind,
            "requested_model": model,
            "reported_models": observed_models(kind, lines),
        }
        (run / "native-route.json").write_text(json.dumps(evidence))
        reply = decode(kind, lines)
        if not accepted:
            ack()
        return parse_reply(reply)
