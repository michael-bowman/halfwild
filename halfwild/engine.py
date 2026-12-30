import fcntl
import hashlib
import json
import math
import shlex
import shutil
import os
import stat
import subprocess
import sys
import time
from pathlib import Path

from . import agents, gitops, limits as execution, routes, usage, stages, snapshot
from .state import State, dependencies, iso, parse_wait
from .tracker import Failure, Tracker, identity

# Project settings from 0.3, when HalfWild edited, tested and merged itself.
REMOVED_SETTINGS = (
    "context",
    "editable",
    "test",
    "test_timeout",
    "max_attempts",
    "auto_merge",
    "min_approvals",
    "required_checks",
)


def tmp_root(root):
    return Path(root) / "tmp"


def issue_tmp(root, project, issue):
    """An issue's own temporary directory: <root>/tmp/<project>/<issue>."""
    name = str(project)
    if name in ("", ".", "..") or "/" in name or "\0" in name:
        raise ValueError(f"project name {name!r} cannot be used as a directory name")
    return tmp_root(root) / name / str(int(issue))


def plain_dir(path):
    """True for a real directory, False if absent; never follows a symlink."""
    try:
        mode = os.lstat(path).st_mode
    except FileNotFoundError:
        return False
    if not stat.S_ISDIR(mode):
        raise RuntimeError(f"{path} is not a plain directory")
    return True


def ensure_issue_tmp(root, project, issue):
    """Create the issue's temporary directory (mode 0700) and return it.

    It is kept between turns, so a resumed conversation still finds its files."""
    path = issue_tmp(root, project, issue)
    for d in (path.parent.parent, path.parent, path):
        if not plain_dir(d):
            try:
                d.mkdir(mode=0o700)
            except FileExistsError:
                pass
            plain_dir(d)
        os.chmod(d, 0o700)
    return path


def remove_issue_tmp(root, project, issue):
    """Delete an issue's temporary directory; True if it was removed.

    Only a path inside the tmp root is touched. A symlink is removed, never followed."""
    base = tmp_root(root)
    path = issue_tmp(root, project, issue)
    try:
        if not plain_dir(base) or not plain_dir(path.parent):
            return False
    except RuntimeError:
        return False
    if path.is_symlink():
        path.unlink()
        return True
    if not path.exists():
        return False
    if not plain_dir(path) or base.resolve() != path.resolve().parent.parent:
        return False
    # rmtree removes links inside the tree without following them. An error
    # propagates so the caller can log it; what is left is retried next tick.
    shutil.rmtree(path)
    return not os.path.lexists(path)


def tree_size(path):
    """Bytes allocated under path, counted with lstat so no symlink is followed."""
    total = 0
    try:
        total = os.lstat(path).st_blocks * 512
    except OSError:
        return 0
    for top, subdirs, files in os.walk(path):
        for name in files + subdirs:
            try:
                total += os.lstat(os.path.join(top, name)).st_blocks * 512
            except OSError:
                pass
    return total


def human_size(n):
    for unit in ("B", "KiB", "MiB", "GiB"):
        if n < 1024 or unit == "GiB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def atomic(path, obj):
    temp = path.with_suffix(".new")
    with temp.open("w") as f:
        json.dump(obj, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(temp, path)


def birth(pid):
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        if fields[0] == "Z":
            return None
        return (
            Path("/proc/sys/kernel/random/boot_id").read_text().strip()
            + "/"
            + fields[19]
        )
    except (OSError, IndexError):
        return None


def seen_hash(spec):
    return hashlib.sha256((spec.get("title", "") + "\0" + spec.get("body", "")).encode()).hexdigest()[:16]


def session_role(spec):
    if spec.get("role") == "consultant":
        return f"consultant:{spec.get('round', 1)}"
    return "worker"


def worker(root, rid):
    s = State(root)
    path = s.root / "runs" / rid
    if not s.claim(rid, os.getpid(), birth(os.getpid())):
        return
    s.event(rid, "worker accepted")
    launched = False
    clock = None

    def before_launch():
        nonlocal launched, clock
        if clock is None and spec.get("role") != "consultant":
            clock = time.monotonic()
            s.start_clock(rid, limit)
        atomic(path / "agent-launch.json", {"at": time.time()})
        launched = True

    data = {}
    try:
        data = json.loads((path / "assignment.json").read_text())
        spec = data["spec"]
        if spec.get("stage") == "snapshot":
            limit = data["limit"]
            before_launch()
            try:
                dest = snapshot.execute(data["recipe"], path, limit)
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                s.stop_clock(rid, time.monotonic() - clock)
                s.finish(rid, "held", {"reason": "offline snapshot failed: " + type(exc).__name__,
                                       "seen": seen_hash(spec)})
                return
            s.stop_clock(rid, time.monotonic() - clock)
            reply = {"status": "continue", "checkpoint": (data.get("checkpoint") or "") +
                     f"\nFrozen analysis {spec['snapshot']} complete. Read the private result at {dest}."}
        elif data.get("demo"):
            atomic(path / "agent-accepted.json", {"at": time.time(), "kind": "demo"})
            time.sleep(2)
            reply = {"status": "done"}
        else:
            cfg = data["agent_config"]
            limit = cfg.get("timeout", 3600)
            deadline = iso(time.time() + limit)
            report = " ".join(shlex.quote(x) for x in (sys.executable, "-m", "halfwild", "report"))
            job = dict(
                number=spec["number"],
                title=spec.get("title", ""),
                description=spec.get("body", ""),
                repo=data["repo"],
                base=data["base"],
                branch=data["branch"],
                checkpoint=data.get("checkpoint", ""),
                closed_dependencies=spec.get("closed_dependencies", []),
                ladder=spec.get("ladder", []),
                history=spec.get("history", []),
                instructions=data.get("instructions"),
                woken=spec.get("woken", False),
                parallel=spec.get("parallel", False),
                stage=spec.get("stage"), lane=spec.get("lane"), measurement=spec.get("measurement"),
                deadline=deadline,
                allowance=data.get("allowance"),
                stop_file=str(path / "stop-requested"),
                report=report,
            )
            consultant = spec.get("role") == "consultant"
            request = agents.consultant_prompt(job) if consultant else agents.prompt(job)
            route = spec.get("routing", {}).get("key") or f"legacy:{spec['agent']}:{spec['model']}"
            role = session_role(spec)
            project, issue = data["project_name"], spec["number"]
            scratch = str(ensure_issue_tmp(s.root, project, issue))
            session = None if data.get("fresh") else s.session(project, issue, role, route)

            def ack():
                atomic(path / "agent-accepted.json", {"at": time.time(), "kind": spec["agent"]})

            try:
                turn = agents.run_agent(
                    spec["agent"],
                    cfg,
                    spec["model"],
                    rid,
                    Path(data["workspace"]),
                    request,
                    ack,
                    before_launch,
                    run_dir=path,
                    session=session,
                    reasoning=spec.get("reasoning"),
                    fast=spec.get("fast", False),
                    strip_env=data.get("strip_env", []),
                    extra_env={
                        "HALFWILD_RUN": rid,
                        "HALFWILD_RUN_DIR": str(path),
                        "HALFWILD_ROOT": str(s.root),
                        "HALFWILD_PROJECT": project,
                        "HALFWILD_ISSUE": str(issue),
                        "TMPDIR": scratch,
                        "TMP": scratch,
                        "TEMP": scratch,
                    },
                )
            finally:
                if clock is not None:
                    s.stop_clock(rid, time.monotonic() - clock)
            if turn.get("session"):
                s.save_session(project, issue, role, route, turn["session"])
            reply = turn["reply"]
            if turn.get("interrupted") and data.get("checkpoint"):
                # Retain the last real checkpoint if the worker died before reporting.
                reply["checkpoint"] += "\n" + data["checkpoint"]
        atomic(path / "reply.json", reply)
    except agents.InvalidReply as exc:
        consultant = data.get("spec", {}).get("role") == "consultant"
        s.finish(rid, "advice_missing" if consultant else "held", {"reason": str(exc), "seen": seen_hash(data.get("spec", {}))})
        return
    except routes.Rejected as exc:
        s.finish(
            rid,
            "rejected",
            {
                "reason": str(exc),
                "account_limit": exc.account_limit,
                "until": time.time() + exc.delay if exc.delay is not None else None,
            },
        )
        return
    except agents.NotStarted as exc:
        s.finish(rid, "failed", {"reason": str(exc)[:200]})
        return
    except Exception as exc:
        reason = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
        s.finish(
            rid,
            "uncertain" if launched else "failed",
            {
                "reason": ("Inspect original agent execution: " if launched else "Before agent launch: ")
                + reason[:150]
            },
        )
        return
    finish_reply(s, rid, data, reply)


def finish_reply(s, rid, data, reply):
    """Record the agent's scheduling status. The work itself is never inspected."""
    spec = data["spec"]
    consultant = spec.get("role") == "consultant"

    reply_checkpoint = str(reply.get("checkpoint") or "") if isinstance(reply, dict) else ""

    def fin(status, result):
        if not consultant:
            if status == "continue" and spec.get("stage") == "snapshot":
                result["snapshot_receipt"] = spec["snapshot"]
            if reply_checkpoint:
                result.setdefault("checkpoint", reply_checkpoint)
            result.setdefault("seen", seen_hash(spec))
        s.finish(rid, status, result)

    if not isinstance(reply, dict):
        fin("advice_missing" if consultant else "held", {"reason": "agent status must be an object"})
        return
    history = spec.get("history", [])
    if consultant:
        advice = reply.get("advice")
        if not isinstance(advice, str) or not 0 < len(advice.strip()) <= 12000:
            fin("advice_missing", {"reason": "consultant returned no usable advice"})
            return
        fin("advised", {"level": len(history), "advice": advice})
        return
    policy = spec.get("limits", {})
    if "consult" in reply:
        question = reply["consult"]
        ladder = spec.get("ladder", [])
        limits = data.get("project", {})
        if not ladder:
            fin("held", {"reason": "consultation is not configured for this project"})
            return
        if not isinstance(question, dict) or any(
            not isinstance(question.get(k), str) or not 0 < len(question[k].strip()) <= 4000
            for k in ("question", "tried", "observed")
        ):
            fin("held", {"reason": "consultation requires question, tried and observed"})
            return
        last = history[-1]["round"] if history else 0
        exchanges = sum(1 for h in history if h["round"] == last)
        if question.get("follow_up") is True and last and exchanges < limits.get("consultation_exchanges", 3):
            round_ = last
        else:
            round_ = last + 1
        if round_ > limits.get("max_consultations", 3):
            fin("held", {"reason": "consultation limit reached for this issue"})
            return
        fin(
            "consult",
            {
                "question": {k: question[k] for k in ("question", "tried", "observed")},
                "level": len(history) + 1,
                "round": round_,
                "ladder": ladder,
            },
        )
        return
    if "depends_on" in reply:
        deps = reply["depends_on"]
        if (
            not isinstance(deps, list)
            or not deps
            or not all(type(x) is int and x > 0 and x != spec["number"] for x in deps)
        ):
            fin("held", {"reason": "agent reported an invalid dependency"})
            return
        if set(deps).issubset(spec.get("closed_dependencies", [])):
            fin(
                "held",
                {
                    "reason": "agent waited again on dependencies already closed",
                    "checkpoint": reply_checkpoint or data.get("checkpoint", ""),
                },
            )
            return
        fin(
            "blocked",
            dict(
                depends_on=deps,
                reason="agent waiting on " + str(deps),
                checkpoint=reply_checkpoint or str(reply.get("reason", "")),
            ),
        )
        return
    status = reply.get("status")
    checkpoint = reply_checkpoint
    if status == "done":
        fin(
            "done",
            {"reason": "agent reported done; waiting for the tracker to close the issue", "checkpoint": checkpoint},
        )
    elif status == "continue" and reply.get("not_before") not in (None, ""):
        # A timed wait: real time has to pass (a billing window, propagation, a
        # scheduled event). The slot is released, nobody is notified, and the
        # issue resumes on its own once the time passes or on new issue activity.
        why = " ".join(str(reply.get("reason") or "agent waiting for a time").split())[:300]
        try:
            until = parse_wait(reply["not_before"], data.get("now"))
        except ValueError as exc:
            fin("held", {"reason": f"agent reported an invalid wait time: {exc}"[:300], "checkpoint": checkpoint})
            return
        fin("wait", {"reason": f"timed wait until {iso(until)}: {why}", "checkpoint": checkpoint,
                     "not_before": until})
    elif status == "continue":
        limit = policy.get("turns", data.get("project", {}).get("max_turns", 5))
        if policy.get("runtime") is not None:
            if s.runtime(data["project_name"], spec["number"]) >= policy["runtime"]:
                fin("held", {"reason": "active runtime exhausted. Raise or remove the runtime label"})
                return
        row = s.db.execute("select turns from jobs where run=?", (rid,)).fetchone()
        turns = (row[0] if row else 0) + 1
        if policy.get("turn_scope") == "issue":
            turns = s.worker_turns(data["project_name"], spec["number"])
        if turns >= limit and policy.get("turn_scope") == "issue":
            fin("held", {"reason": "turn limit reached. Raise or remove the turns label"})
        elif turns >= limit:
            fin(
                "held",
                {"reason": f"turn limit reached ({turns} consecutive turns); requeue to continue", "checkpoint": checkpoint},
            )
        else:
            fin("continue", {"reason": f"agent continuing (turn {turns + 1} of {limit})", "checkpoint": checkpoint})
    elif status == "blocked":
        reason = " ".join(str(reply.get("reason") or "agent needs the owner").split())
        fin("held", {"reason": "agent blocked: " + reason[:300], "checkpoint": checkpoint})
    else:
        fin("held", {"reason": f"agent reported unknown status {str(status)[:40]!r}"})


def priority(labels, default=3):
    """Issue priority from `priority:N` or GitLab scoped `priority::N` labels.

    Lower numbers run first. When several priority labels are present, in
    either form, the most urgent (lowest number) wins."""
    found = []
    for label in labels:
        for prefix in ("priority::", "priority:"):
            if label.startswith(prefix):
                value = label[len(prefix):]
                if value.isdigit():
                    found.append(int(value))
                break
    return min(found, default=default)


class Engine:
    def __init__(self, conf, root):
        self.state = State(root)
        self.root = self.state.root
        self.discovery_errors = {}
        self.usage = usage.Monitor(log=self.log)
        self.configure(conf)

    def configure(self, conf):
        projects = [
            (identity(p) if p.get("tracker") else None, p.get("repo", "").casefold())
            for p in conf.get("projects", {}).values()
        ]
        if len(projects) != len(set(projects)):
            raise ValueError("configure each tracker repository once")
        if not 1 <= conf.get("slots", 2) <= 64:
            raise ValueError("slots must be between 1 and 64")
        if not 1 <= conf.get("consultant_slots", 1) <= 64:
            raise ValueError("consultant_slots must be between 1 and 64")
        for name, p in conf.get("projects", {}).items():
            stages.configure(p)
            removed = [k for k in REMOVED_SETTINGS if k in p]
            if removed:
                raise ValueError(
                    f"project {name}: {', '.join(removed)} removed in 0.4; agents now own "
                    "editing, testing and publication (see CHANGELOG)"
                )
            if (
                type(p.get("consultant_attempts_per_route", 2)) is not int
                or p.get("consultant_attempts_per_route", 2) < 1
            ):
                raise ValueError(
                    "consultant_attempts_per_route must be a positive integer"
                )
            for option, low, high, default in (
                ("max_turns", 1, 50, 5),
                ("max_consultations", 1, 10, 3),
                ("consultation_exchanges", 1, 10, 3),
                ("workspace_retention_days", 0, 3650, 7),
                ("max_workers", 1, 3, 1),
            ):
                value = p.get(option, default)
                if type(value) is not int or not low <= value <= high:
                    raise ValueError(f"{option} must be between {low} and {high}")
            for option in ("hold_label", "instructions", "token_env"):
                if option in p and not (isinstance(p[option], str) and p[option]):
                    raise ValueError(option + " must be a non-empty string")
            if "instructions" in p:
                try:
                    agents.repo_instructions(p["instructions"])
                except ValueError as exc:
                    raise ValueError(f"project {name}: {exc}") from None
            if type(p.get("share_token", False)) is not bool:
                raise ValueError("share_token must be true or false")
            for option in ("enabled_profiles", "consultants"):
                value = p.get(option, [])
                if not isinstance(value, list) or not all(
                    isinstance(x, str) and x for x in value
                ):
                    raise ValueError(option + " must be a list of names")
        usage.validate(conf)
        for kind, table in (("profile", conf.get("profiles", {})), ("agent", conf.get("agents", {}))):
            for alias, entry in table.items():
                adapter = alias if kind == "agent" else entry.get("adapter")
                allowed = agents.REASONING_SUPPORT.get(adapter, agents.REASONING)
                if entry.get("reasoning") is not None and entry["reasoning"] not in allowed:
                    raise ValueError(f"{kind} {alias}: reasoning must be one of {', '.join(allowed)}")
                if "timeout" in entry:
                    timeout = entry["timeout"]
                    if (
                        isinstance(timeout, bool)
                        or not isinstance(timeout, (int, float))
                        or not math.isfinite(timeout)
                        or timeout <= 0
                    ):
                        raise ValueError(f"{kind} {alias}: timeout must be a positive number")
                if kind == "profile":
                    try:
                        routes.apply_overrides({}, entry)
                    except routes.Unavailable as exc:
                        raise ValueError(f"profile {alias}: {exc}") from None
        cleanup = conf.get("tmp_cleanup", True)
        if not (isinstance(cleanup, bool) or cleanup == "report"):
            raise ValueError('tmp_cleanup must be true, false or "report"')
        for where, table in [("", conf)] + [(f"project {n}: ", p) for n, p in conf.get("projects", {}).items()]:
            if "tmp_retention_hours" in table:
                hours = table["tmp_retention_hours"]
                if (
                    isinstance(hours, bool)
                    or not isinstance(hours, (int, float))
                    or not math.isfinite(hours)
                    or not 0 <= hours <= 87600
                ):
                    raise ValueError(where + "tmp_retention_hours must be between 0 and 87600")
        notify = conf.get("notify")
        if notify is not None and not (isinstance(notify, list) and notify and all(isinstance(x, str) for x in notify)):
            raise ValueError("notify must be a command as a list of strings")
        db = self.state.db
        db.execute("begin immediate")
        try:
            for name, p in conf.get("projects", {}).items():
                if not (p.get("tracker") and p.get("repo")):
                    continue
                repo = p["repo"].casefold()
                tracker = identity(p)
                found = db.execute(
                    "select name,tracker,repo from project_identity where name=? or (tracker=? and repo=?)",
                    (name, tracker, repo),
                ).fetchall()
                if found and any(tuple(row) != (name, tracker, repo) for row in found):
                    raise ValueError(
                        "project identity changed; use a separate name and state for another repository"
                    )
                db.execute(
                    "insert or ignore into project_identity values(?,?,?)",
                    (name, tracker, repo),
                )
            db.commit()
        except BaseException:
            db.rollback()
            raise
        self.conf = conf

    def defer(self, name, delay):
        self.state.db.execute(
            "insert or replace into backoff values(?,?)", (name, time.time() + delay)
        )

    def available(self, name):
        row = self.state.db.execute(
            "select until from backoff where project=?", (name,)
        ).fetchone()
        return not row or row[0] <= time.time()

    def discover(self):
        allowed = set()
        for name, p in self.conf["projects"].items():
            if not self.available(name):
                continue
            try:
                tracker = Tracker(p)
                seen = set()
                closure = {}
                for issue in tracker.issues():
                    n = issue["number"]
                    seen.add(n)
                    current = self.state.db.execute(
                        "select phase,turn_ended,seen,not_before,reason,spec from jobs where project=? and issue=?", (name, n)
                    ).fetchone()
                    labels = issue["labels"]
                    hold = p.get("hold_label", "halfwild:blocked")
                    woken = False
                    if current and current["phase"] in ("done", "cancelled"):
                        # Reopened or relabelled: new work for the same issue.
                        self.state.db.execute(
                            "update jobs set phase='waiting',reason='reopened',turns=0,closed_at=null where project=? and issue=?",
                            (name, n),
                        )
                    elif current and current["phase"] in ("held", "handed_off"):
                        changed_cap = False
                        if current["phase"] == "held" and (current["reason"] or "").startswith(
                            ("active runtime exhausted.", "turn limit reached.")
                        ):
                            old = json.loads(current["spec"]).get("labels", [])
                            changed_cap = any(label.startswith(("halfwild:turns:", "halfwild:runtime:"))
                                              for label in set(labels) ^ set(old))
                        if hold in labels or not (changed_cap or self.has_activity(tracker, issue, current)):
                            continue
                        woken = True
                        self.state.db.execute(
                            "update jobs set phase='waiting',reason='woken by new issue activity',turns=0 where project=? and issue=?",
                            (name, n),
                        )
                        self.state.event(None, f"{name}#{n} woken by new issue activity")
                    elif current and current["phase"] not in ("waiting", "queued"):
                        continue
                    timed = ""
                    if current and current["phase"] == "waiting" and current["not_before"]:
                        if current["not_before"] <= time.time():
                            self.state.db.execute(
                                "update jobs set not_before=null where project=? and issue=?", (name, n)
                            )
                            self.state.event(None, f"{name}#{n} timed wait ended")
                        elif (hold not in labels and not (p.get("staged_dispatch") and
                              "halfwild:measurement" in labels) and self.has_activity(tracker, issue, current)):
                            woken = True
                            self.state.db.execute(
                                "update jobs set not_before=null,turns=0 where project=? and issue=?", (name, n)
                            )
                            self.state.event(None, f"{name}#{n} woken early from a timed wait by new issue activity")
                        else:
                            timed = current["reason"] or ""
                            if not timed.startswith("timed wait until"):
                                timed = f"timed wait until {iso(current['not_before'])}"
                    if not woken and current and json.loads(current["spec"] or "{}").get("woken"):
                        woken = True  # still waiting to run the wake turn
                    reason = ""
                    spec = dict(
                        issue,
                        agent="",
                        model="",
                        woken=woken,
                        priority=priority(labels),
                        parallel="halfwild:parallel" in labels and p.get("max_workers", 1) > 1,
                    )
                    row = self.state.db.execute(
                        "select waits from jobs where project=? and issue=?", (name, n)
                    ).fetchone()
                    history = self.state.db.execute(
                        "select * from consultations where project=? and issue=? order by level",
                        (name, n),
                    ).fetchall()
                    spec["history"] = [
                        {
                            "question": json.loads(h["question"]),
                            "advice": h["advice"],
                            "round": h["round"] or h["level"],
                        }
                        for h in history
                    ]
                    if history:
                        spec["round"] = history[-1]["round"] or history[-1]["level"]
                    ladder = p.get("consultants", [])
                    choices = [
                        label[11:]
                        for label in labels
                        if label.startswith("consultant:")
                    ]
                    if history:
                        ladder = json.loads(history[-1]["ladder"])
                    elif choices:
                        if len(choices) != 1 or choices[0] not in ladder:
                            reason = "unconfigured or ambiguous consultant selection"
                        else:
                            ladder = ladder[ladder.index(choices[0]) :]
                    spec["ladder"] = ladder
                    spec["consultant_attempts"] = p.get(
                        "consultant_attempts_per_route", 2
                    )
                    pending = bool(history and history[-1]["advice"] is None)
                    spec["role"] = "consultant" if pending else "worker"
                    pin = self.state.db.execute(
                        "select route from job_routes where project=? and issue=?",
                        (name, n),
                    ).fetchone()
                    try:
                        overrides = execution.parse(labels)
                        if p.get("staged_dispatch") and not pending:
                            stages.classify(self.state.db, name, p, spec, current)
                        if spec.get("stage") == "snapshot":
                            # Pure offline computation consumes a turn but no route or session.
                            spec.update(agent="snapshot", model="offline")
                            config = {"timeout": 180}
                        else:
                            resume = bool(pin and not pending and not timed and hold not in labels)
                            if resume and self.label_reroute(name, n, p, labels, json.loads(pin[0])):
                                pin = None
                            route = routes.select(
                                self.conf,
                                p,
                                labels,
                                self.state.db,
                                exhausted={
                                    x[0]
                                    for x in self.state.db.execute(
                                        "select route_key from consultation_misses where project=? and issue=? and level=? and attempts>=?",
                                        (
                                            name,
                                            n,
                                            len(history),
                                            spec["consultant_attempts"],
                                        ),
                                    )
                                }
                                if pending
                                else set(),
                                consultant=ladder[min(spec.get("round", 1), len(ladder)) - 1]
                                if pending
                                else None,
                                pinned=json.loads(pin[0]) if pin and not pending else None,
                                resume=resume,
                                usage=self.usage,
                            )
                            if handoff := route.pop("handoff", None):
                                previous, why = handoff
                                spec["handoff"] = f"{name}#{n} rerouted from {previous} to {route['route']}: {why}"
                            spec["route_note"] = route.pop("note", "")
                            spec.update(
                                agent=route["agent"], model=route["model"], routing=route
                            )
                            spec["reasoning"], spec["fast"] = self.tuning(route, labels)
                            agents.check_settings(route["agent"], spec["reasoning"], spec["fast"])
                            if not pending:
                                if route.get("reasoning") == "persistent" and spec["reasoning"] != "persistent":
                                    raise ValueError("persistent profile conflicts with reasoning label")
                                config = routes.definition(self.conf, route["route"], route.get("legacy", False))[1]
                        if not pending:
                            spec["limits"] = execution.resolve(overrides, p, config)
                            runtime = spec["limits"]["runtime"]
                            if runtime is not None and self.state.runtime(name, n) >= runtime:
                                reason = "active runtime exhausted. Raise or remove the runtime label"
                            elif ("turns" in overrides and self.state.worker_turns(name, n) >= overrides["turns"]):
                                reason = "turn limit reached. Raise or remove the turns label"
                    except (routes.Unavailable, KeyError, IndexError, ValueError) as exc:
                        reason = str(exc)
                    if hold in labels:
                        reason = "tracker hold"
                    elif timed and (not reason or reason.startswith("waiting for route:")):
                        reason = timed
                    if not reason:
                        try:
                            deps = dependencies(issue["body"])
                        except ValueError:
                            reason = "invalid dependency declaration"
                            deps = []
                        spec["closed_dependencies"] = []
                        for dep in sorted(
                            set(deps + (json.loads(row[0]) if row else []))
                        ):
                            try:
                                if dep not in closure:
                                    closure[dep] = tracker.closed(dep)
                                closed = closure[dep]
                            except Failure as exc:
                                if exc.status != 404:
                                    raise
                                reason = f"dependency #{dep} is missing or inaccessible"
                                break
                            if not closed:
                                reason = f"dependency #{dep} is open"
                                break
                            spec["closed_dependencies"].append(dep)
                    self.state.observe(name, n, spec, reason)
                    if not reason:
                        allowed.add((name, n))
                for j in self.state.db.execute(
                    """select issue,phase,reason from jobs where project=?
                       and phase in ('queued','waiting','running','handed_off','held','cancelled')""",
                    (name,),
                ).fetchall():
                    if j["issue"] in seen or j["reason"] == "closed or selection label removed":
                        continue
                    if j["phase"] == "cancelled":
                        # Usually the agent closed its own issue during the turn.
                        try:
                            done = tracker.closed(j["issue"])
                        except Failure:
                            continue
                        self.state.db.execute(
                            """update jobs set phase=case when ? then 'done' else phase end,
                               reason=case when ? then 'closed on the tracker' else 'closed or selection label removed' end,
                               closed_at=case when ? then ? else closed_at end
                               where project=? and issue=? and phase='cancelled'""",
                            (done, done, done, time.time(), name, j["issue"]),
                        )
                        continue
                    if j["phase"] == "running":
                        phase, why = "draining", "closed or selection label removed"
                    else:
                        try:
                            done = tracker.closed(j["issue"])
                        except Failure:
                            done = False
                        phase, why = ("done", "closed on the tracker") if done else (
                            "waiting",
                            "closed or selection label removed",
                        )
                    self.state.db.execute(
                        """update jobs set phase=?,reason=?,closed_at=case when ?='done' then ? else closed_at end
                           where project=? and issue=? and phase=?""",
                        (phase, why, phase, time.time(), name, j["issue"], j["phase"]),
                    )
            except Exception as exc:
                if isinstance(exc, Failure) and exc.status == 429:
                    self.defer(name, max(exc.retry_after, 5))
                allowed = {k for k in allowed if k[0] != name}
                detail = (str(exc) or type(exc).__name__)[:120]
                if isinstance(exc, KeyError):
                    detail = "missing setting or environment variable " + detail
                # Record a persistent error once, not on every tick.
                if self.discovery_errors.get(name) != detail:
                    self.state.event(None, name + " discovery: " + detail)
                    self.discovery_errors[name] = detail
            else:
                if self.discovery_errors.pop(name, None):
                    self.state.event(None, name + " discovery recovered")
        return allowed

    def has_activity(self, tracker, issue, current):
        """New human activity on a held or handed-off issue since its last turn."""
        ended = current["turn_ended"]
        if ended is None:
            return False
        if current["seen"] and current["seen"] != seen_hash(issue):
            return True
        updated = issue.get("updated_at")
        if updated is not None and updated <= ended:
            return False
        return tracker.activity(issue["number"], ended)

    def label_reroute(self, name, n, project, labels, pinned):
        """An idle issue whose profile label now names another route is rerouted."""
        strict = "halfwild:fallback:off" in labels
        if not strict and not any(v.startswith(("profile:", "agent:")) for v in labels):
            return False
        try:
            wanted = routes.select(self.conf, project, labels, self.state.db)
        except (routes.Unavailable, KeyError, IndexError):
            if strict:
                raise
            return False
        if wanted["primary"] == pinned.get("primary"):
            if not strict or pinned.get("route") == wanted["primary"]:
                return False
        reasoning, fast = self.tuning(wanted, labels)
        agents.check_settings(wanted["agent"], reasoning, fast)
        if wanted.get("reasoning") == "persistent" and reasoning != "persistent":
            raise ValueError("persistent profile conflicts with reasoning label")
        config = routes.definition(self.conf, wanted["route"], wanted.get("legacy", False))[1]
        execution.resolve(execution.parse(labels), project, config)
        self.state.db.execute("delete from job_routes where project=? and issue=?", (name, n))
        self.state.forget_session(name, n, "worker")
        self.state.event(None, f"{name}#{n} rerouted by label to {wanted['primary']}")
        return True

    def tuning(self, route, labels):
        reasoning = route.get("reasoning")
        fast = bool(route.get("fast", False))
        for label in labels:
            if label.startswith("reasoning:"):
                reasoning = label.split(":", 1)[1]
            elif label in ("fast:on", "fast:off"):
                fast = label == "fast:on"
        return reasoning, fast

    def spawn(self, rid):
        # Workers and their agents run in the operator's own environment.
        env = dict(os.environ)
        # The same open file description spans fork/exec and the worker's first
        # database write. A replacement controller cannot start a second process
        # in the interval before the worker's conditional claim.
        with (self.root / "runs" / rid / "launch.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            if not self.state.db.execute(
                "select 1 from runs where id=? and state='reserved'", (rid,)
            ).fetchone():
                return
            subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "halfwild",
                    "--root",
                    str(self.root),
                    "worker",
                    rid,
                ],
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                pass_fds=(lock.fileno(),),
            )

    def workspace(self, project, issue):
        return self.root / "workspaces" / project / str(issue)

    def start(self, rid):
        row = self.state.db.execute("select * from jobs where run=?", (rid,)).fetchone()
        spec = json.loads(row["spec"])
        if spec.get("handoff"):
            print(spec["handoff"], file=sys.stderr, flush=True)
        p = self.conf["projects"][row["project"]]
        path = self.root / "runs" / rid
        base = p.get("base", "main")
        branch = f"halfwild/{row['issue']}"
        work = self.workspace(row["project"], row["issue"])
        try:
            path.mkdir(parents=True)
            demo = self.conf.get("demo", False)
            if spec.get("stage") == "snapshot":
                recipe = p["snapshots"][spec["snapshot"]]
                if recipe["issue"] != row["issue"] or not p.get("staged_dispatch"):
                    raise ValueError("snapshot reservation no longer valid")
                seconds, _ = execution.allocation(spec["limits"], self.state.runtime(row["project"], row["issue"]))
                if seconds <= 0:
                    raise ValueError("snapshot runtime exhausted")
                atomic(path / "assignment.json", dict(spec=spec, recipe=recipe, limit=min(180, seconds),
                       project_name=row["project"], checkpoint=row["checkpoint"]))
                self.spawn(rid)
                return
            if demo:
                work.mkdir(parents=True, exist_ok=True)
            else:
                gitops.prepare(work, Tracker(p), base, branch)
            cfg = routes.definition(
                self.conf, spec.get("routing", {}).get("route", spec["agent"]),
                legacy=spec.get("routing", {}).get("legacy", False),
            )[1].copy()
            policy = spec.get("limits")
            allowance = ""
            if policy:
                used = self.state.runtime(row["project"], row["issue"])
                cfg["timeout"], cfg["warning"] = execution.allocation(policy, used)
                turns = (self.state.worker_turns(row["project"], row["issue"])
                         if policy["turn_scope"] == "issue" else row["turns"])
                allowance = (f"Worker turn {turns + 1} of {policy['turns']} ({policy['turn_scope']}). "
                             f"Checkpoint warning {execution.duration(cfg['warning'])} before the deadline.")
                if policy["runtime"] is not None:
                    allowance += f" Active worker time remaining across turns: {execution.duration(policy['runtime'] - used)}."
                if cfg["timeout"] <= 0:
                    self.state.finish(rid, "held", {"reason": "active runtime exhausted"})
                    return
            atomic(
                path / "assignment.json",
                dict(
                    spec=spec,
                    project={
                        k: p[k]
                        for k in ("max_turns", "max_consultations", "consultation_exchanges")
                        if k in p
                    },
                    project_name=row["project"],
                    repo=p.get("repo", ""),
                    base=base,
                    branch=branch,
                    workspace=str(work),
                    instructions=p.get("instructions"),
                    strip_env=[] if p.get("share_token") else [p["token_env"]] if p.get("token_env") else [],
                    agent_config=cfg,
                    allowance=allowance,
                    demo=demo,
                    checkpoint=row["checkpoint"],
                ),
            )
            self.spawn(rid)
        except Exception as exc:
            self.state.finish(rid, "failed", {"reason": "preparation: " + str(exc)[:150]})

    def recover(self, r):
        path = self.root / "runs" / r["id"]
        if r["state"] == "reserved" and time.time() - r["created"] > 5:
            if (path / "assignment.json").exists():
                self.spawn(r["id"])
            else:
                self.state.finish(r["id"], "failed", {"reason": "interrupted before assignment was prepared"})
        elif r["state"] == "accepted" and birth(r["pid"]) != r["birth"]:
            if (path / "reply.json").exists():
                # The turn completed; record its status. Never repeat the turn.
                finish_reply(
                    self.state,
                    r["id"],
                    json.loads((path / "assignment.json").read_text()),
                    json.loads((path / "reply.json").read_text()),
                )
            else:
                self.state.finish(
                    r["id"],
                    "uncertain",
                    {"reason": "original worker exited before reporting a status"},
                )

    def tick(self):
        db = self.state.db
        for r in db.execute("select * from runs where state in ('reserved','accepted','uncertain')").fetchall():
            try:
                self.recover(r)
            except (OSError, ValueError, KeyError, RuntimeError) as exc:
                self.state.finish(
                    r["id"],
                    "uncertain",
                    {"reason": f"Inspect retained original run files: {type(exc).__name__}"},
                )
        allowed = self.discover() if not self.conf.get("demo") else {("demo", 1)}
        paused = self.state.paused()
        allowed = {k for k in allowed if k[0] not in paused}
        self.notify_pending()
        self.clean_workspaces()
        while rid := self.state.reserve(
            self.conf.get("slots", 2), allowed, self.conf.get("consultant_slots", 1), self.max_workers()
        ):
            self.start(rid)

    def max_workers(self):
        """Each project's cap on concurrent worker turns (max_workers, default 1)."""
        return {name: p.get("max_workers", 1) for name, p in self.conf.get("projects", {}).items()}

    NOTIFY_PHASES = ("held", "uncertain", "failed", "cancelled-uncertain")

    def notify_pending(self):
        """Tell a person once about each new state that needs them."""
        if not (self.conf.get("notify") or self.conf.get("notify_url")):
            return
        db = self.state.db
        events = []
        marks = ",".join("?" * len(self.NOTIFY_PHASES))
        for j in db.execute(
            f"select project,issue,phase,reason,run,spec from jobs where phase in ({marks})",
            self.NOTIFY_PHASES,
        ):
            key = f"job:{j['project']}#{j['issue']}:{j['phase']}:{j['run']}:{j['reason']}"
            spec = json.loads(j["spec"] or "{}")
            events.append((key, dict(event=j["phase"], project=j["project"], issue=j["issue"],
                                     title=spec.get("title", ""), reason=j["reason"], run=j["run"])))
        for h in db.execute("select key,reason,until from route_holds where until is null or until>?", (time.time(),)):
            key = f"route:{h['key']}:{h['reason']}:{h['until']}"
            events.append((key, dict(event="route_hold", route=h["key"][:16], reason=h["reason"], until=h["until"])))
        for key, payload in events:
            digest = hashlib.sha256(key.encode()).hexdigest()
            if db.execute("select 1 from notified where key=?", (digest,)).fetchone():
                continue
            if self.send(payload):
                db.execute("insert or replace into notified values(?,?)", (digest, time.time()))

    def send(self, payload):
        body = json.dumps(payload).encode()
        try:
            if self.conf.get("notify"):
                subprocess.run(self.conf["notify"], input=body, timeout=30, check=True,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if self.conf.get("notify_url"):
                import urllib.request

                req = urllib.request.Request(self.conf["notify_url"], data=body,
                                             headers={"Content-Type": "application/json"}, method="POST")
                urllib.request.urlopen(req, timeout=20).close()
            return True
        except Exception as exc:
            message = f"notification failed: {type(exc).__name__}"
            if self.discovery_errors.get("notify") != message:
                self.state.event(None, message)
                self.discovery_errors["notify"] = message
            return False

    def log(self, message):
        """Record an event and print it to the service log."""
        self.state.event(None, message)
        print(message, file=sys.stderr, flush=True)

    def clean_workspaces(self):
        """Remove a finished issue's temporary directory after tmp_retention_hours and its
        clone after the project's retention period. Nothing is removed while a run for the
        issue is live, and only issues the tracker reports closed (phase done) qualify."""
        now = time.time()
        mode = self.conf.get("tmp_cleanup", True)
        for j in self.state.db.execute(
            "select project,issue,closed_at from jobs where phase='done' and closed_at is not null"
        ).fetchall():
            if self.state.db.execute(
                """select 1 from runs where project=? and issue=?
                   and state in ('reserved','accepted','uncertain')""",
                (j["project"], j["issue"]),
            ).fetchone():
                continue
            p = self.conf.get("projects", {}).get(j["project"], {})
            if mode is not False:
                self.clean_tmp(j, p, now, mode)
            if now - j["closed_at"] < p.get("workspace_retention_days", 7) * 86400:
                continue
            work = self.workspace(j["project"], j["issue"])
            if work.exists():
                shutil.rmtree(work, ignore_errors=True)
                self.state.forget_session(j["project"], j["issue"])
                self.state.event(None, f"{j['project']}#{j['issue']} workspace removed")
        if mode is True:
            self.prune_tmp_projects()

    def clean_tmp(self, j, p, now, mode):
        """Delete one closed issue's temporary directory once its grace period has passed."""
        hours = p.get("tmp_retention_hours", self.conf.get("tmp_retention_hours", 24))
        if now - j["closed_at"] < hours * 3600:
            return
        name = f"{j['project']}#{j['issue']}"
        key = "tmp:" + name
        try:
            path = issue_tmp(self.root, j["project"], j["issue"])
            if not os.path.lexists(path):
                return
            size = tree_size(path)
            if mode == "report":
                message = f"{name} temporary directory would be removed: {path} ({human_size(size)})"
                if self.discovery_errors.get(key) != message:
                    self.log(message)
                    self.discovery_errors[key] = message
            elif remove_issue_tmp(self.root, j["project"], j["issue"]):
                self.log(f"{name} temporary directory removed: {path} ({human_size(size)} freed)")
                self.discovery_errors.pop(key, None)
            else:
                message = f"{name} temporary directory kept: {path} is not a plain directory inside {tmp_root(self.root)}"
                if self.discovery_errors.get(key) != message:
                    self.log(message)
                    self.discovery_errors[key] = message
        except (OSError, ValueError, RuntimeError) as exc:
            message = f"{name} temporary directory kept: {type(exc).__name__}: {str(exc)[:120]}"
            if self.discovery_errors.get(key) != message:
                self.log(message)
                self.discovery_errors[key] = message

    def prune_tmp_projects(self):
        """Remove empty tmp/PROJECT directories of projects with no unfinished issue."""
        base = tmp_root(self.root)
        try:
            if not plain_dir(base):
                return
            entries = list(base.iterdir())
        except (OSError, RuntimeError):
            return
        open_projects = {
            r["project"] for r in self.state.db.execute("select distinct project from jobs where phase!='done'")
        }
        for d in entries:
            try:
                if d.name in open_projects or d.is_symlink() or not d.is_dir() or any(d.iterdir()):
                    continue
                d.rmdir()
                self.log(f"empty temporary directory removed: {d}")
            except OSError:
                # Not empty after all (a new issue started), or not ours to remove.
                pass
