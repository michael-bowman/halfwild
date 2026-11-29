import fcntl
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from . import agents, gitops
from .sandbox import verify
from .state import State, dependencies
from .tracker import Failure, Tracker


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


def finish_reply(s, rid, path, data, reply):
    p = data["project"]
    spec = data["spec"]
    if not isinstance(reply, dict):
        s.finish(rid, "failed", {"reason": "agent response must be an object"})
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
    try:
        edits = agents.apply(path / "work", p["editable"], reply["edits"])
        if data.get("demo"):
            assert (path / "work/value.py").read_text() == "def value(): return 1\n"
            sha = "demo"
        else:
            if verify(path / "work", p["test"]):
                raise ValueError("independent verification failed")
            sha = gitops.commit(path, edits, spec["number"])
        atomic(path / "verified.json", {"commit": sha, "test": "pass"})
        s.finish(
            rid,
            "ready",
            {"commit": sha, "checkpoint": "Verified fix awaiting publication"},
        )
    except Exception as exc:
        s.finish(rid, "failed", {"reason": type(exc).__name__ + ": " + str(exc)[:120]})


class Engine:
    def __init__(self, conf, root):
        projects = [
            (p.get("tracker"), p.get("repo", "").casefold())
            for p in conf.get("projects", {}).values()
        ]
        if len(projects) != len(set(projects)):
            raise ValueError("configure each tracker repository once")
        if not 1 <= conf.get("slots", 2) <= 64:
            raise ValueError("slots must be between 1 and 64")
        self.conf = conf
        self.state = State(root)
        self.root = self.state.root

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
                for issue in tracker.issues():
                    n = issue["number"]
                    seen.add(n)
                    labels = issue["labels"]
                    selected = [x[6:] for x in labels if x.startswith("agent:")]
                    agent = (
                        selected[0] if len(selected) == 1 else p.get("agent", "codex")
                    )
                    cfg = self.conf["agents"].get(agent, {})
                    reason = ""
                    spec = dict(
                        issue,
                        agent=agent,
                        model=cfg.get("model", ""),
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
                    if "halfwild:blocked" in labels:
                        reason = "tracker hold"
                    elif len(selected) > 1 or not cfg:
                        reason = "unconfigured or ambiguous agent"
                    else:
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
                                closed = tracker.closed(dep)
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
                self.state.event(None, name + " discovery: " + str(exc)[:120])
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
                    project={k: p[k] for k in ("context", "editable", "test")},
                    agent_config=self.conf["agents"][spec["agent"]],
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
                if exc.status == 429:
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
                lambda: t.create_pr(branch, base, j["issue"]),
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
        for j in db.execute("select * from jobs where phase='publishing'").fetchall():
            if not self.available(j["project"]) or not self.available(
                "publication/" + j["run"]
            ):
                continue
            try:
                self.publish(j)
            except Exception as exc:
                if isinstance(exc, Failure) and exc.status == 429:
                    self.defer(j["project"], max(5, exc.retry_after))
                else:
                    self.defer("publication/" + j["run"], 15)
                db.execute(
                    "update jobs set reason=? where run=?", (str(exc)[:180], j["run"])
                )
        allowed = self.discover() if not self.conf.get("demo") else {("demo", 1)}
        while rid := self.state.reserve(self.conf.get("slots", 2), allowed):
            self.start(rid)
