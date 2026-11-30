import fcntl
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from . import agents, gitops, routes
from .sandbox import verify
from .state import State, dependencies
from .tracker import Failure, Tracker, identity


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


def worker(root, rid):
    s = State(root)
    path = s.root / "runs" / rid
    if not s.claim(rid, os.getpid(), birth(os.getpid())):
        return
    s.event(rid, "worker accepted")
    launched = False

    def before_launch():
        nonlocal launched
        atomic(path / "agent-launch.json", {"at": time.time()})
        launched = True

    try:
        data = json.loads((path / "assignment.json").read_text())
        p = data["project"]
        spec = data["spec"]
        if data.get("demo"):
            atomic(path / "agent-accepted.json", {"at": time.time(), "kind": "demo"})
            time.sleep(2)
            reply = {
                "edits": [
                    {"path": "value.py", "before": "return 0", "after": "return 1"}
                ]
            }
        else:
            context = agents.files(path / "work", p["context"])
            req = agents.prompt(
                {
                    "title": spec["title"],
                    "description": spec["body"],
                    "checkpoint": data.get("checkpoint", ""),
                    "editable": p["editable"],
                    "closed_dependencies": spec.get("closed_dependencies", []),
                },
                context,
            )

            if spec.get("closed_dependencies"):
                req += (
                    "\nDispatcher resume: tracker confirmed CLOSED dependencies "
                    + str(spec["closed_dependencies"])
                    + ". The earlier wait is satisfied. Implement the fix now and return edits."
                )

            if spec.get("role") == "consultant":
                req = (
                    "Advise the original coding worker on its latest technical question. Return only "
                    'JSON {"advice":"specific actionable technical advice"}. You have no publication permissions.\n'
                    + json.dumps(
                        {
                            "issue": spec["title"],
                            "history": spec["history"],
                            "files": context,
                        }
                    )
                )
            elif spec.get("ladder"):
                req += (
                    '\nIf blocked on a technical question, return {"consult":{"question":"focused question",'
                    '"tried":"specific attempt","observed":"observed result"}}. '
                    "Previous consultations for this issue: "
                    + json.dumps(spec.get("history", []))
                )

            def ack():
                atomic(
                    path / "agent-accepted.json",
                    {"at": time.time(), "kind": spec["agent"]},
                )

            reply = agents.run_agent(
                spec["agent"],
                data["agent_config"],
                spec["model"],
                rid,
                path / "work",
                req,
                ack,
                before_launch,
            )
        atomic(path / "reply.json", reply)
    except agents.InvalidReply as exc:
        retry_or_fail(s, rid, data, str(exc))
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
    except Exception as exc:
        reason = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
        s.finish(
            rid,
            "uncertain" if launched else "failed",
            {
                "reason": (
                    "Inspect original agent execution: "
                    if launched
                    else "Before agent launch: "
                )
                + reason[:150]
            },
        )
        return
    finish_reply(s, rid, path, data, reply)


class Unverified(ValueError):
    """The proposed change was applied but failed the project's own tests."""


def retry_or_fail(s, rid, data, reason, log=None):
    """Requeue a definitively rejected worker turn if the project allows retries.

    Only completed turns with unusable output reach here, never uncertain ones,
    so a retry cannot duplicate an accepted change. The next attempt sees why
    the previous one was rejected through its checkpoint.
    """
    spec = data["spec"]
    limit = data.get("project", {}).get("max_attempts", 1)
    if spec.get("role") != "consultant" and limit > 1:
        prior = s.db.execute(
            """select count(*) from runs r join runs me on me.id=?
               where r.project=me.project and r.issue=me.issue
               and r.role='worker' and r.state='retry'""",
            (rid,),
        ).fetchone()[0]
        if prior + 1 < limit:
            note = f"Attempt {prior + 1} of {limit} was rejected by the dispatcher: {reason}"
            if log is not None and log.exists():
                note += "\nTest output (tail):\n" + log.read_text(errors="replace")[-2000:]
            s.finish(
                rid,
                "retry",
                {
                    "reason": f"retrying after attempt {prior + 1}: {reason}"[:200],
                    "checkpoint": note[:4000],
                },
            )
            return
    s.finish(rid, "advice_missing" if spec.get("role") == "consultant" else "failed", {"reason": reason})


def finish_reply(s, rid, path, data, reply):
    p = data["project"]
    spec = data["spec"]
    if not isinstance(reply, dict):
        s.finish(
            rid,
            "advice_missing" if spec.get("role") == "consultant" else "failed",
            {"reason": "agent response must be an object"},
        )
        return
    history = spec.get("history", [])
    if spec.get("role") == "consultant":
        advice = reply.get("advice")
        if not isinstance(advice, str) or not 0 < len(advice.strip()) <= 12000:
            s.finish(
                rid,
                "advice_missing",
                {"reason": "consultant returned no usable advice"},
            )
            return
        s.finish(rid, "advised", {"level": len(history), "advice": advice})
        return
    if "consult" in reply:
        question = reply["consult"]
        ladder = spec.get("ladder", [])
        if len(history) >= len(ladder):
            s.finish(
                rid,
                "failed",
                {
                    "reason": "consultation ladder exhausted or disabled; inspect retained evidence"
                },
            )
            return
        if not isinstance(question, dict) or any(
            not isinstance(question.get(k), str)
            or not 0 < len(question[k].strip()) <= 4000
            for k in ("question", "tried", "observed")
        ):
            s.finish(
                rid,
                "failed",
                {"reason": "consultation requires question, attempt and observation"},
            )
            return
        s.finish(
            rid,
            "consult",
            {
                "question": {k: question[k] for k in ("question", "tried", "observed")},
                "level": len(history) + 1,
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
            s.finish(rid, "failed", {"reason": "invalid blocker"})
            return
        if set(deps).issubset(spec.get("closed_dependencies", [])):
            s.finish(
                rid,
                "failed",
                {
                    "reason": "Agent requested only dependencies already confirmed closed; inspect checkpoint before retry",
                    "checkpoint": data.get("checkpoint", ""),
                },
            )
            return
        s.finish(
            rid,
            "blocked",
            dict(
                depends_on=deps,
                reason="agent waiting on " + str(deps),
                checkpoint=str(reply.get("reason", ""))[:1000],
            ),
        )
        return
    if "edits" not in reply:
        retry_or_fail(s, rid, data, "reply had no edits, dependency or consultation")
        return
    try:
        edits = agents.apply(path / "work", p["editable"], reply["edits"])
        if data.get("demo"):
            assert (path / "work/value.py").read_text() == "def value(): return 1\n"
            sha = "demo"
        else:
            code = verify(
                path / "work",
                p["test"],
                timeout=p.get("test_timeout", 180),
                log=path / "verify.log",
            )
            if code:
                raise Unverified(
                    f"independent verification failed (exit {code}); see verify.log"
                )
            sha = gitops.commit(path, edits, spec["number"], spec.get("title", ""))
        atomic(path / "verified.json", {"commit": sha, "test": "pass"})
        s.finish(
            rid,
            "ready",
            {"commit": sha, "checkpoint": "Verified fix awaiting publication"},
        )
    except (Unverified, TimeoutError) as exc:
        retry_or_fail(s, rid, data, str(exc)[:160], path / "verify.log")
    except ValueError as exc:
        # Edit contract violations: the completed turn proposed unusable edits.
        retry_or_fail(s, rid, data, "proposed edits rejected: " + str(exc)[:120])
    except Exception as exc:
        s.finish(rid, "failed", {"reason": type(exc).__name__ + ": " + str(exc)[:120]})


class Engine:
    def __init__(self, conf, root):
        self.state = State(root)
        self.root = self.state.root
        self.discovery_errors = {}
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
        for p in conf.get("projects", {}).values():
            if type(p.get("auto_merge", False)) is not bool:
                raise ValueError("auto_merge must be an operator-configured boolean")
            if (
                type(p.get("min_approvals", 0)) is not int
                or p.get("min_approvals", 0) < 0
            ):
                raise ValueError("min_approvals must be a nonnegative integer")
            if (
                type(p.get("consultant_attempts_per_route", 2)) is not int
                or p.get("consultant_attempts_per_route", 2) < 1
            ):
                raise ValueError(
                    "consultant_attempts_per_route must be a positive integer"
                )
            attempts = p.get("max_attempts", 1)
            if type(attempts) is not int or not 1 <= attempts <= 5:
                raise ValueError("max_attempts must be between 1 and 5")
            test_timeout = p.get("test_timeout", 180)
            if type(test_timeout) is not int or not 1 <= test_timeout <= 3600:
                raise ValueError("test_timeout must be between 1 and 3600 seconds")
            for option in ("enabled_profiles", "consultants", "required_checks"):
                value = p.get(option, [])
                if not isinstance(value, list) or not all(
                    isinstance(x, str) and x for x in value
                ):
                    raise ValueError(option + " must be a list of names")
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
                        "select phase from jobs where project=? and issue=?", (name, n)
                    ).fetchone()
                    if current and current["phase"] not in ("waiting", "queued"):
                        continue
                    labels = issue["labels"]
                    reason = ""
                    spec = dict(
                        issue,
                        agent="",
                        model="",
                        priority=min(
                            (
                                int(x[9:])
                                for x in labels
                                if x.startswith("priority:") and x[9:].isdigit()
                            ),
                            default=3,
                        ),
                    )
                    row = self.state.db.execute(
                        "select waits from jobs where project=? and issue=?", (name, n)
                    ).fetchone()
                    history = self.state.db.execute(
                        "select * from consultations where project=? and issue=? order by level",
                        (name, n),
                    ).fetchall()
                    spec["history"] = [
                        {"question": json.loads(h["question"]), "advice": h["advice"]}
                        for h in history
                    ]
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
                            consultant=ladder[history[-1]["level"] - 1]
                            if pending
                            else None,
                            pinned=json.loads(pin[0]) if pin and not pending else None,
                        )
                        spec.update(
                            agent=route["agent"], model=route["model"], routing=route
                        )
                    except (routes.Unavailable, KeyError, IndexError) as exc:
                        reason = str(exc)
                    if "halfwild:blocked" in labels:
                        reason = "tracker hold"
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
                            if closed and p.get("auto_merge") is True:
                                predecessor = self.state.db.execute(
                                    "select phase from jobs where project=? and issue=?",
                                    (name, dep),
                                ).fetchone()
                                if predecessor and predecessor[0] in (
                                    "publishing",
                                    "merging",
                                ):
                                    reason = f"dependency #{dep} awaiting target verification"
                                    break
                            if not closed:
                                reason = f"dependency #{dep} is open"
                                break
                            spec["closed_dependencies"].append(dep)
                    self.state.observe(name, n, spec, reason)
                    if not reason:
                        allowed.add((name, n))
                for j in self.state.db.execute(
                    "select issue from jobs where project=? and phase in ('queued','waiting','running')",
                    (name,),
                ).fetchall():
                    if j[0] not in seen:
                        self.state.db.execute(
                            """update jobs set phase=case phase when 'running' then 'draining' else 'waiting' end,
                            reason='closed or selection label removed' where project=? and issue=?
                            and phase in ('queued','waiting','running')""",
                            (name, j[0]),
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

    def spawn(self, rid):
        env = {
            k: os.environ[k]
            for k in ("PATH", "HOME", "LANG", "PYTHONPATH")
            if k in os.environ
        }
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

    def start(self, rid):
        row = self.state.db.execute("select * from jobs where run=?", (rid,)).fetchone()
        spec = json.loads(row["spec"])
        p = self.conf["projects"][row["project"]]
        path = self.root / "runs" / rid
        try:
            path.mkdir(parents=True)
            demo = self.conf.get("demo", False)
            if demo:
                (path / "work").mkdir()
                (path / "work/value.py").write_text("def value(): return 0\n")
            else:
                base_sha = gitops.checkout(path, Tracker(p), p.get("base", "main"))
            atomic(
                path / "assignment.json",
                dict(
                    spec=spec,
                    project={k: p[k] for k in ("context", "editable", "test")}
                    | {k: p[k] for k in ("test_timeout", "max_attempts") if k in p},
                    agent_config=routes.definition(
                        self.conf,
                        spec.get("routing", {}).get("route", spec["agent"]),
                        legacy=spec.get("routing", {}).get("legacy", False),
                    )[1],
                    demo=demo,
                    base_sha=None if demo else base_sha,
                    checkpoint=row["checkpoint"],
                ),
            )
            self.spawn(rid)
        except Exception as exc:
            self.state.finish(
                rid, "failed", {"reason": "preparation: " + str(exc)[:150]}
            )

    def effect(self, rid, kind, lookup, create):
        db = self.state.db
        prior = db.execute(
            "select state,receipt from effects where run=? and kind=?", (rid, kind)
        ).fetchone()
        if prior and prior[0] == "confirmed":
            return prior[1]
        found = lookup()
        if found is None:
            if prior and prior[0] != "retry":
                raise ValueError(
                    "uncertain " + kind + "; reconcile original tracker action"
                )
            db.execute(
                "insert or replace into effects values(?,?,'intent',null)", (rid, kind)
            )
            try:
                found = create()
            except Failure as exc:
                if exc.status == 429 or (
                    kind == "merge" and exc.status in (405, 409, 422)
                ):
                    db.execute(
                        "update effects set state='retry' where run=? and kind=?",
                        (rid, kind),
                    )
                raise
        db.execute(
            "insert or replace into effects values(?,?,'confirmed',?)",
            (rid, kind, found),
        )
        return found

    def publish(self, j):
        rid = j["run"]
        p = self.conf["projects"][j["project"]]
        if self.conf.get("demo"):
            url = "demo://review/1"
        else:
            t = Tracker(p)
            base = p.get("base", "main")
            if not t.selected(j["issue"]):
                self.state.db.execute(
                    "update jobs set phase='cancelled',reason='closed or selection label removed; original run retained' where run=?",
                    (rid,),
                )
                return
            branch = "halfwild/" + str(j["issue"]) + "-" + rid[:8]
            repo = self.root / "runs" / rid / "checkout"
            head = gitops.git(repo, "rev-parse", "HEAD")
            receipt = json.loads((repo.parent / "verified.json").read_text())
            if head != receipt["commit"]:
                raise ValueError(
                    "checkout head differs from independently verified commit"
                )
            ref = "refs/heads/" + branch

            def lookup_branch():
                remote = gitops.git(repo, "ls-remote", "origin", ref, tracker=t)
                if not remote:
                    return None
                if remote.split()[0] != head:
                    raise ValueError("branch points to different commit")
                return head

            def push_branch():
                gitops.git(repo, "push", "origin", f"HEAD:{ref}", tracker=t)
                return head

            self.effect(rid, "branch", lookup_branch, push_branch)
            url = self.effect(
                rid,
                "review",
                lambda: t.pr(branch, base),
                lambda: t.create_pr(
                    branch, base, j["issue"], json.loads(j["spec"]).get("title", "")
                ),
            )
            marker = "<!-- halfwild:" + rid + " -->"
            self.effect(
                rid,
                "note",
                lambda: t.note(j["issue"], marker),
                lambda: t.create_note(j["issue"], marker, url),
            )
        self.state.db.execute(
            "update jobs set phase='review',reason=? where run=?", (url, rid)
        )
        self.state.event(rid, "review published")
        if p.get("auto_merge") is True:
            self.state.db.execute("update jobs set phase='merging' where run=?", (rid,))

    def merge(self, job):
        project = self.conf["projects"][job["project"]]
        rid = job["run"]
        if project.get("auto_merge") is not True:
            raise ValueError("auto-merge disabled by project operator")
        t = Tracker(project)
        url = self.state.db.execute(
            "select receipt from effects where run=? and kind='review'", (rid,)
        ).fetchone()[0]
        path, review = t.review(url)
        run_dir = self.root / "runs" / rid
        head = json.loads((run_dir / "verified.json").read_text())["commit"]
        base = project.get("base", "main")
        current_head = review["head"]["sha"] if t.gh else review["sha"]
        target = review["base"]["ref"] if t.gh else review["target_branch"]
        if current_head != head or target != base:
            raise ValueError("review head or target differs from verified assignment")

        def submit():
            if not t.selected(job["issue"]):
                raise ValueError("issue closed or selection label removed")
            return t.merge(path, head)

        # Validate before writing intent; waiting for checks is not an attempted merge.
        already = t.merged_commit(review)
        if not already:
            t.check_merge(path, review, head, base, project)
            if not t.selected(job["issue"]):
                raise ValueError("issue closed or selection label removed")
        merged = self.effect(rid, "merge", lambda: already, submit)
        repo = run_dir / "checkout"
        gitops.git(repo, "fetch", "-q", "origin", f"refs/heads/{base}", tracker=t)
        gitops.git(repo, "merge-base", "--is-ancestor", merged, "FETCH_HEAD")
        self.effect(
            rid,
            "closure",
            lambda: "closed" if t.closed(job["issue"]) else None,
            lambda: t.close_issue(job["issue"]),
        )
        self.state.db.execute(
            "update jobs set phase='done',reason=? where run=?", (url, rid)
        )
        self.state.event(rid, "merge reached target; issue closed")

    def recover(self, r):
        path = self.root / "runs" / r["id"]
        if r["state"] == "reserved" and time.time() - r["created"] > 5:
            if (path / "assignment.json").exists():
                self.spawn(r["id"])
            else:
                self.state.finish(
                    r["id"],
                    "failed",
                    {"reason": "interrupted before assignment was prepared"},
                )
        elif r["state"] == "accepted" and birth(r["pid"]) != r["birth"]:
            if (path / "verified.json").exists():
                receipt = json.loads((path / "verified.json").read_text())
                if (
                    not isinstance(receipt, dict)
                    or receipt.get("test") != "pass"
                    or not receipt.get("commit")
                ):
                    raise ValueError("incomplete verification receipt")
                self.state.finish(r["id"], "ready", receipt)
            elif (path / "reply.json").exists():
                # Rebuild the work area from the original base before reapplying
                # a saved response. Never ask the model to repeat its turn.
                assignment = json.loads((path / "assignment.json").read_text())
                base = assignment.get("base_sha")
                repo = path / "checkout"
                if (
                    base
                    and gitops.git(repo, "rev-parse", "HEAD") == base
                    and not gitops.git(repo, "status", "--porcelain")
                ):
                    # Retain work that was in flight when the original process exited.
                    work = path / "work"
                    if work.exists():
                        work.rename(path / f"work.interrupted-{time.time_ns()}")
                    gitops.materialize(repo, path / "work")
                    finish_reply(
                        self.state,
                        r["id"],
                        path,
                        assignment,
                        json.loads((path / "reply.json").read_text()),
                    )
                else:
                    self.state.finish(
                        r["id"],
                        "uncertain",
                        {
                            "reason": "saved reply requires reconciliation with original checkout"
                        },
                    )
            else:
                self.state.finish(
                    r["id"],
                    "uncertain",
                    {"reason": "original worker exited without verified receipt"},
                )

    def tick(self):
        db = self.state.db
        for r in db.execute(
            "select * from runs where state in ('reserved','accepted','uncertain')"
        ).fetchall():
            try:
                self.recover(r)
            except (OSError, ValueError, KeyError, RuntimeError) as exc:
                self.state.finish(
                    r["id"],
                    "uncertain",
                    {
                        "reason": f"Inspect retained original run files: {type(exc).__name__}"
                    },
                )
        for j in db.execute(
            "select * from jobs where phase in ('publishing','merging')"
        ).fetchall():
            if not self.available(j["project"]) or not self.available(
                "publication/" + j["run"]
            ):
                continue
            try:
                (self.merge if j["phase"] == "merging" else self.publish)(j)
            except Exception as exc:
                if isinstance(exc, Failure) and exc.status == 429:
                    self.defer(j["project"], max(5, exc.retry_after))
                else:
                    self.defer("publication/" + j["run"], 15)
                db.execute(
                    "update jobs set reason=? where run=?", (str(exc)[:180], j["run"])
                )
        allowed = self.discover() if not self.conf.get("demo") else {("demo", 1)}
        while rid := self.state.reserve(
            self.conf.get("slots", 2), allowed, self.conf.get("consultant_slots", 1)
        ):
            self.start(rid)
