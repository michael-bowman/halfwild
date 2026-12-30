import argparse
import fcntl
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import tomllib
from pathlib import Path

from . import limits
from .engine import Engine, birth, tmp_root, tree_size, worker
from .state import State
from .tracker import Tracker

DEFAULT = Path.home() / ".local/state/halfwild"


def serve(cfg, root, once=False, config_path=None):
    engine = Engine(cfg, root)
    with (root / "controller.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        endpoint = root / "control.sock"
        endpoint.unlink(missing_ok=True)
        stop = False
        config_error = None
        tick_error = None

        def halt(*_):
            nonlocal stop
            stop = True

        signal.signal(signal.SIGTERM, halt)
        signal.signal(signal.SIGINT, halt)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.bind(str(endpoint))
            sock.listen(8)
            sock.settimeout(min(60, max(0.1, cfg.get("interval", 10))))
            try:
                while not stop:
                    try:
                        if config_path:
                            candidate = tomllib.loads(config_path.read_text())
                            if candidate != engine.conf:
                                engine.configure(candidate)
                                sock.settimeout(
                                    min(60, max(0.1, candidate.get("interval", 10)))
                                )
                        config_error = None
                    except (OSError, ValueError, KeyError, TypeError) as exc:
                        message = "configuration unavailable: " + str(exc)[:180]
                        if config_error != message:
                            engine.state.event(None, message)
                            print(message, file=sys.stderr, flush=True)
                        config_error = message
                    if not config_error:
                        try:
                            engine.tick()
                            tick_error = None
                        except Exception as exc:
                            # State is durable; log and retry on the next tick.
                            if once:
                                raise
                            message = f"tick failed: {type(exc).__name__}: {str(exc)[:160]}"
                            if tick_error != message:
                                engine.state.event(None, message)
                                print(message, file=sys.stderr, flush=True)
                            tick_error = message
                    if once:
                        break
                    try:
                        c, _ = sock.accept()
                        with c:
                            c.sendall(b"halfwild\n")
                    except TimeoutError:
                        pass
            finally:
                endpoint.unlink(missing_ok=True)


def demo():
    with tempfile.TemporaryDirectory(prefix="halfwild-demo-") as tmp:
        root = Path(tmp)
        s = State(root)
        spec = dict(
            agent="demo",
            model="offline",
            number=1,
            title="example",
            body="",
            priority=1,
        )
        s.observe("demo", 1, spec, "")
        conf = root / "config.toml"
        conf.write_text(
            'demo=true\ninterval=0.2\n[projects.demo]\n[agents.demo]\nmodel="offline"\n'
        )
        cmd = [
            sys.executable,
            "-m",
            "halfwild",
            "--root",
            tmp,
            "--config",
            str(conf),
            "serve",
        ]
        proc = subprocess.Popen(cmd)

        def until(fn):
            for _ in range(160):
                if fn():
                    return
                time.sleep(0.1)
            raise RuntimeError("demo timeout")

        try:
            until(lambda: list(root.glob("runs/*/agent-accepted.json")))
            run = s.db.execute("select id,pid from runs").fetchone()
            print("Accepted run", run[0], "worker PID", run[1], flush=True)
            proc.kill()
            proc.wait()
            proc = subprocess.Popen(cmd)
            print("Controller restarted; observing original run.", flush=True)
            until(
                lambda: s.db.execute("select phase from jobs").fetchone()[0] == "handed_off"
            )
            assert s.db.execute("select count(*) from runs").fetchone()[0] == 1
            print("PASS: one run, same worker, survived a controller restart, handed off once.")
        finally:
            proc.terminate()
            proc.wait(timeout=10)


def table(rows):
    """Compact status view: one line per tracked issue."""
    if not rows:
        return "No tracked issues."
    columns = [("PROJECT", "project"), ("ISSUE", "issue"), ("PHASE", "phase"),
               ("ROUTE", "route"), ("MODEL", "model"), ("LIMITS", "summary"), ("REASON", "reason")]
    if any(r.get("stage") for r in rows):
        columns.insert(3, ("STAGE", "stage"))
        columns.insert(4, ("LANE", "lane"))

    def value(row, key):
        found = row.get(key) or {
            "route": row.get("agent") or row.get("planned_agent"),
            "model": row.get("planned_model"),
        }.get(key)
        return "" if found is None else str(found)

    rows = [dict(r, summary=limits.summary(r), reason=r.get("reason") or r.get("route_note") or "") for r in rows]
    cells = [[value(r, key) for _, key in columns] for r in rows]
    for line in cells:
        line[-1] = " ".join(line[-1].split())[:70]
    widths = [max(len(h), *(len(c[i]) for c in cells)) for i, (h, _) in enumerate(columns)]
    render = lambda values: "  ".join(v.ljust(w) for v, w in zip(values, widths)).rstrip()
    return "\n".join([render([h for h, _ in columns])] + [render(c) for c in cells])


def live_workers(state):
    """Live worker runs per project (reserved, accepted or uncertain)."""
    from .state import LIVE

    return dict(state.db.execute(
        f"select project,count(*) from runs where role='worker' and state in {LIVE} group by project"
    ).fetchall())


def running_summary(cfg, state):
    """One line: live workers per project against max_workers, and the global slots."""
    live = live_workers(state)
    projects = cfg.get("projects", {})
    names = sorted(set(projects) | set(live))
    if not names:
        return "Running: none"
    parts = [
        f"{name} {live.get(name, 0)}" + (f"/{projects[name].get('max_workers', 1)}" if name in projects else "")
        for name in names
    ]
    total = sum(live.values())
    slots = f"/{cfg.get('slots', 2)}" if cfg else ""
    return f"Running: {total}{slots} slots; " + ", ".join(parts)


def check_workers(cfg, state, report):
    """Report slots and each project's max_workers, with live counts."""
    slots, bad = cfg.get("slots", 2), []
    caps = {}
    for name, project in cfg.get("projects", {}).items():
        value = project.get("max_workers", 1)
        if type(value) is not int or not 1 <= value <= 3:
            bad.append(f"{name} ({value!r})")
        caps[name] = value
    if bad:
        report(False, "max_workers", "must be an integer from 1 to 3: " + ", ".join(bad))
        return
    live = live_workers(state) if state is not None else {}
    detail = ", ".join(
        f"{n} {caps[n]}" + (f" ({live[n]} running)" if live.get(n) else "") for n in sorted(caps)
    )
    report(True, "workers", f"slots {slots}, consultant_slots {cfg.get('consultant_slots', 1)}; max_workers: {detail or 'no projects'}")
    if caps and sum(min(c, slots) for c in caps.values()) > slots:
        print(f"note  workers: projects may want up to {sum(caps.values())} workers together; "
              f"slots = {slots} caps the total, and projects with fewer running go first")


def doctor(cfg, state=None):
    """Check git, tracker access and that every configured agent CLI starts."""
    failures = 0

    def report(ok, label, detail=""):
        nonlocal failures
        failures += not ok
        print(("ok    " if ok else "FAIL  ") + label + (": " + detail if detail else ""))

    report(bool(shutil.which("git")), "git", shutil.which("git") or "not on PATH")
    for name, project in cfg.get("projects", {}).items():
        try:
            info = Tracker(project).call()
            report(True, "project " + name, info.get("path_with_namespace", info.get("full_name", "")))
        except KeyError as exc:
            report(False, "project " + name, f"missing setting or environment variable {exc}")
        except Exception as exc:
            report(False, "project " + name, str(exc)[:160] or type(exc).__name__)
    check_workers(cfg, state, report)
    check_agents(cfg, report)
    check_usage(cfg, report)
    if state is not None:
        check_tmp(cfg, state)
    print(f"{failures} problem(s) found." if failures else "All checks passed.")
    return 1 if failures else 0


def check_tmp(cfg, state):
    """Report the size of the per-issue temporary directories, closed issues' directories
    waiting for removal, and orphans (issues no longer tracked). Informational only."""
    base = tmp_root(state.root)
    if not base.is_dir() or base.is_symlink():
        print("ok    tmp " + str(base) + ": none yet")
        return
    phases = {(r["project"], str(r["issue"])): r["phase"] for r in state.db.execute("select project,issue,phase from jobs")}
    size, dirs, orphans, closed = 0, 0, [], []
    for project in sorted(base.iterdir()):
        for d in sorted(project.iterdir()) if project.is_dir() and not project.is_symlink() else [project]:
            dirs += 1
            phase = phases.get((project.name, d.name))
            if phase is None or project.name not in cfg.get("projects", {}):
                orphans.append(f"{project.name}#{d.name}")
            elif phase == "done":
                closed.append(f"{project.name}#{d.name}")
            size += tree_size(d)
    line = f"{base}: {size / 2**20:.0f} MiB in {dirs} issue dir(s)"
    if closed:
        mode = cfg.get("tmp_cleanup", True)
        when = {True: f"removed {cfg.get('tmp_retention_hours', 24)} h after closing",
                False: "cleanup disabled", "report": "report only"}.get(mode, "")
        line += f"; {len(closed)} closed ({when}): {', '.join(closed[:10])}"
    if orphans:
        print(f"note  tmp {line}; {len(orphans)} orphaned: {', '.join(orphans[:10])}")
    else:
        print(f"ok    tmp {line}")


def check_usage(cfg, report):
    """Show each login's usage reading. A missing reading is a note: it never blocks a route."""
    from .usage import Monitor, validate

    try:
        validate(cfg)
    except ValueError as exc:
        report(False, "usage settings", str(exc))
        return
    monitor = Monitor()
    for name, auth in cfg.get("auth_profiles", {}).items():
        if auth.get("usage"):
            ok, line = monitor.summary(cfg, name)
            print(("ok    " if ok else "note  ") + f"usage {name}: {line}")


def usage_report(cfg, state, project=None, assume=()):
    """Readings per login and, for one project, the route each profile would get now."""
    from .routes import Unavailable, select
    from .usage import Monitor, window_minutes

    what_if = {}
    for item in assume:
        try:
            target, pct = item.split("=", 1)
            auth, window = target.split(":", 1)
            window_minutes(window)
            what_if[(auth, window)] = float(pct)
        except ValueError:
            raise SystemExit(f"--assume {item!r}: use AUTH:WINDOW=PERCENT, e.g. chatgpt:weekly=8") from None
    monitor = Monitor(assume=what_if)
    configured = [n for n, a in cfg.get("auth_profiles", {}).items() if a.get("usage")]
    if not configured:
        print("No auth profile has a usage source; early fallback is off.")
    for name in configured:
        ok, line = monitor.summary(cfg, name)
        print(f"{name}: {line}")
    projects = cfg.get("projects", {})
    name = project or next(iter(projects), None)
    if name is None:
        return 0
    if name not in projects:
        raise SystemExit(f"unknown project {name}")
    p = projects[name]
    print(f"\nRoutes for new work in {name}" + (" (assumed usage)" if what_if else "") + ":")
    for profile in p.get("enabled_profiles", []) or list(cfg.get("profiles", {})):
        is_consultant = profile in p.get("consultants", [])
        try:
            route = select(cfg, p, [] if is_consultant else [f"profile:{profile}"], state.db,
                           consultant=profile if is_consultant else None, usage=monitor)
            note = route.get("note", "")
            print(f"  {profile:<18} -> {route['route']}" + (f"  ({note})" if note else ""))
        except (Unavailable, KeyError) as exc:
            print(f"  {profile:<18} -> {exc}")
    return 0


def check_agents(cfg, report):
    """Start every configured agent CLI in its own environment and report its version."""
    from .agents import environment
    from .routes import definition

    configured = [(name, name, agent) for name, agent in cfg.get("agents", {}).items()]
    for name in cfg.get("profiles", {}):
        try:
            route, runtime = definition(cfg, name)
            configured.append((name, route["agent"], runtime))
        except Exception as exc:
            report(False, "profile " + name, f"invalid configuration: {exc}")
    for name, adapter, a in configured:
        label = f"agent {name} ({adapter})"
        try:
            env = environment(a)
        except Exception as exc:
            report(False, label, str(exc) or type(exc).__name__)
            continue
        try:
            version = subprocess.check_output(
                list(a.get("command", [adapter])) + ["--version"],
                env=env,
                timeout=60,
                text=True,
                stderr=subprocess.STDOUT,
            )
            report(True, label, version.strip().splitlines()[-1][:120] if version.strip() else "")
        except Exception as exc:
            report(False, label, f"CLI did not start: {type(exc).__name__}")


def report(args):
    """Agent-side: record this turn's status for the scheduler (last report wins)."""
    run_dir = os.environ.get("HALFWILD_RUN_DIR")
    if not run_dir or not Path(run_dir).is_dir():
        print("halfwild report runs inside a HalfWild turn (HALFWILD_RUN_DIR is not set)", file=sys.stderr)
        return 2
    if args.json:
        value = json.loads(args.json)
        if not isinstance(value, dict):
            raise SystemExit("--json must be an object")
    else:
        value = {}
        if args.status:
            value["status"] = args.status
        if args.depends_on:
            value["depends_on"] = args.depends_on
        if args.consult:
            if not (args.tried and args.observed):
                raise SystemExit("--consult needs --tried and --observed")
            value["consult"] = dict(question=args.consult, tried=args.tried, observed=args.observed,
                                    follow_up=args.follow_up)
        if args.advice:
            value["advice"] = args.advice
        checkpoint = Path(args.checkpoint_file).read_text() if args.checkpoint_file else args.checkpoint
        if checkpoint:
            value["checkpoint"] = checkpoint
        if args.reason:
            value["reason"] = args.reason
        if args.not_before:
            if value.setdefault("status", "continue") != "continue":
                raise SystemExit("--not-before goes with --status continue (a timed wait)")
            from .state import iso, parse_wait

            try:
                value["not_before"] = iso(parse_wait(args.not_before))
            except ValueError as exc:
                raise SystemExit(f"--not-before: {exc}") from None
    if not any(k in value for k in ("status", "depends_on", "consult", "advice")):
        raise SystemExit("give --status, --depends-on, --consult or --advice")
    target = Path(run_dir) / "status.json"
    temp = target.with_suffix(".new")
    temp.write_text(json.dumps(value), encoding="utf-8")
    os.replace(temp, target)
    print("Reported:", ", ".join(sorted(value)))
    return 0


def main():
    os.umask(0o077)
    p = argparse.ArgumentParser(prog="halfwild")
    p.add_argument("--root", type=Path, default=DEFAULT)
    p.add_argument(
        "--config", type=Path, default=Path.home() / ".config/halfwild/config.toml"
    )
    sub = p.add_subparsers(dest="action", required=True)
    for x in ["serve", "tick", "doctor", "demo", "wake"]:
        sub.add_parser(x)
    a = sub.add_parser("usage", help="show subscription usage readings and the routes they select")
    a.add_argument("--project", help="project whose routes to show (default: the first configured)")
    a.add_argument("--assume", action="append", default=[], metavar="AUTH:WINDOW=PERCENT",
                   help="what-if: pretend a login has this much left, e.g. chatgpt:weekly=8 (changes nothing)")
    a = sub.add_parser("status")
    a.add_argument("--table", action="store_true", help="print a human-readable table")
    a = sub.add_parser("worker", help=argparse.SUPPRESS)
    a.add_argument("run")
    a = sub.add_parser("explain")
    a.add_argument("project")
    a.add_argument("issue", type=int)
    a = sub.add_parser(
        "release-route", help="clear an explicit rejection after correcting the route"
    )
    a.add_argument("route")
    a.add_argument("--reason", required=True)
    a = sub.add_parser(
        "reroute",
        help="release the accepted route of a waiting job after operator review",
    )
    a.add_argument("project")
    a.add_argument("issue", type=int)
    a.add_argument("--reason", required=True)
    a = sub.add_parser(
        "requeue", help="give a held, handed-off or failed issue another turn"
    )
    a.add_argument("project")
    a.add_argument("issue", type=int)
    a.add_argument("--reason", required=True)
    a.add_argument("--fresh", action="store_true", help="start a new agent conversation")
    a = sub.add_parser(
        "wait", help="park an idle issue until a time; measurement labels can suppress early wakes"
    )
    a.add_argument("project")
    a.add_argument("issue", type=int)
    a.add_argument("--until", required=True, help="ISO-8601 UTC time or +N[mhd]")
    a.add_argument("--reason", required=True)
    for name in ("pause", "resume"):
        a = sub.add_parser(name, help=f"{name} admission of new turns for a project")
        a.add_argument("project")
        if name == "pause":
            a.add_argument("--reason", required=True)
    a = sub.add_parser("report", help="(agents) report this turn's status")
    a.add_argument("--status", choices=["done", "continue", "blocked"])
    a.add_argument("--checkpoint")
    a.add_argument("--checkpoint-file")
    a.add_argument("--reason")
    a.add_argument("--depends-on", type=int, nargs="+")
    a.add_argument("--consult", help="question for the consultant")
    a.add_argument("--tried")
    a.add_argument("--observed")
    a.add_argument("--follow-up", action="store_true")
    a.add_argument("--advice", help="(consultants) advice for the worker")
    a.add_argument(
        "--not-before",
        help="with --status continue: resume no earlier than this time (ISO-8601 UTC, or +N[mhd]); "
        "for waits on real time instead of --status blocked",
    )
    a.add_argument("--json", help="the whole status as a JSON object")
    a = sub.add_parser("resolve")
    a.add_argument("run")
    a.add_argument("kind", choices=["agent"])
    a.add_argument(
        "--confirmed-absent",
        required=True,
        help="original runtime stopped or remote absence independently established; supply evidence reference",
    )
    args = p.parse_args()
    root = args.root.expanduser().resolve()
    if args.action == "demo":
        return demo()
    if args.action == "worker":
        return worker(root, args.run)
    if args.action == "report":
        return report(args)
    if args.action == "wake":
        with socket.socket(socket.AF_UNIX) as c:
            c.connect(str(root / "control.sock"))
            print(c.recv(40).decode().strip())
        return
    s = State(root)
    if args.action in ("status", "explain"):
        q = """select j.project,j.issue,j.phase,j.reason,j.run,j.checkpoint,
               json_extract(j.spec,'$.stage') as stage, json_extract(j.spec,'$.lane') as lane,
               json_extract(j.spec,'$.measurement') as measurement,
               json_extract(j.spec,'$.ready_since') as ready_since,
               j.turns as completed_turns, json_extract(j.spec,'$.limits') as limits_json,
               json_extract(j.spec,'$.reasoning') as reasoning,
               case when j.not_before is not null then strftime('%Y-%m-%dT%H:%M:%SZ', j.not_before, 'unixepoch') end as not_before,
               r.agent,r.model,r.role,json_extract(a.route,'$.route') as route,
               json_extract(a.route,'$.primary') as requested_route,json_extract(a.route,'$.auth') as authentication_profile,
               r.state as execution_state,r.pid as original_worker_pid,
               json_extract(j.spec,'$.agent') as planned_agent,json_extract(j.spec,'$.model') as planned_model,
               json_extract(j.spec,'$.route_note') as route_note
               from jobs j left join runs r on r.id=j.run left join assignments a on a.run=r.id"""
        rows = s.db.execute(
            q
            + (
                " where j.project=? and j.issue=?"
                if args.action == "explain"
                else " order by j.project,j.issue"
            ),
            (args.project, args.issue) if args.action == "explain" else (),
        ).fetchall()
        rows = [s.status_limits(dict(x)) for x in rows]
        if args.action == "status" and args.table:
            print(table(rows))
            try:
                status_cfg = tomllib.loads(args.config.read_text())
            except (OSError, ValueError):
                status_cfg = {}
            print(running_summary(status_cfg, s))
            for project, why in s.paused().items():
                print(f"Paused: {project} ({why})")
        else:
            print(json.dumps([dict(x) for x in rows], indent=2))
        if args.action == "explain" and rows:
            job = rows[0]
            if job["phase"] in ("failed", "uncertain", "cancelled-uncertain"):
                print(
                    "Inspect preserved work and receipts in", root / "runs" / job["run"]
                )
                print(
                    "After confirming the original worker and session ended without a deliverable, stop the controller and run:"
                )
                print(
                    f'halfwild --root "{root}" resolve {job["run"]} agent --confirmed-absent "evidence reference"'
                )
            for past in s.db.execute(
                """select r.id,r.role,r.agent,r.model,r.state,json_extract(a.route,'$.route') as route,
                                       case when r.state='rejected' then json_extract(r.result,'$.reason') end as rejection
                                       from runs r left join assignments a on a.run=r.id
                                       where r.project=? and r.issue=? order by r.created""",
                (args.project, args.issue),
            ):
                print(json.dumps(dict(past)))
        return
    # requeue, wait and reroute are single database transactions, which SQLite
    # serializes against the controller's tick, so they work while it runs.
    if args.action == "requeue":
        try:
            s.requeue(args.project, args.issue, args.reason)
        except ValueError as exc:
            raise SystemExit(f"halfwild requeue: {exc}") from None
        if args.fresh:
            s.forget_session(args.project, args.issue)
        print(f"{args.project}#{args.issue} requeued.")
        return
    if args.action == "wait":
        from .state import iso, parse_wait

        try:
            until = parse_wait(args.until)
            s.wait(args.project, args.issue, until, args.reason)
        except ValueError as exc:
            raise SystemExit(f"halfwild wait: {exc}") from None
        print(f"{args.project}#{args.issue} waits until {iso(until)}.")
        return
    if args.action in ("pause", "resume"):
        if args.action == "pause":
            s.pause(args.project, args.reason)
        else:
            s.resume(args.project)
        print(f"{args.project} {args.action}d.")
        return
    if args.action == "reroute":
        try:
            s.release_pin(args.project, args.issue, args.reason)
        except ValueError as exc:
            raise SystemExit(f"halfwild reroute: {exc}") from None
        print(f"{args.project}#{args.issue} will choose its route again.")
        return
    if args.action == "resolve":
        r = s.db.execute("select * from runs where id=?", (args.run,)).fetchone()
        if not r:
            raise ValueError("unknown run")
        # Serialize operator reconciliation against a controller tick.
        with (root / "controller.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            s.db.execute("begin immediate")
            group_alive = False
            if r["pid"]:
                try:
                    os.killpg(r["pid"], 0)
                    group_alive = True
                except ProcessLookupError:
                    pass
            if (
                r["state"] not in ("uncertain", "failed")
                or group_alive
                or (r["pid"] and birth(r["pid"]) == r["birth"])
            ):
                raise ValueError("original runtime still owned or state ineligible")
            s.db.execute(
                "update runs set state='abandoned' where id=?", (args.run,)
            )
            s.db.execute(
                "update jobs set phase=case when phase='cancelled-uncertain' then 'cancelled' else 'queued' end,reason='operator reconciled' where run=?",
                (args.run,),
            )
            s.event(
                args.run,
                "operator reconciliation "
                + args.kind
                + ": "
                + args.confirmed_absent[:240],
            )
            s.db.commit()
        return
    cfg = tomllib.loads(args.config.read_text())
    if args.action == "release-route":
        from .routes import definition

        route, _ = definition(cfg, args.route)
        with (root / "controller.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            s.db.execute("begin immediate")
            count = s.db.execute(
                "delete from route_holds where key in (?,?)",
                (route["key"], route["auth_key"]),
            ).rowcount
            s.event(
                None, "operator released route " + args.route + ": " + args.reason[:180]
            )
            s.db.commit()
        print("Released", count, "route hold(s).")
        return
    if args.action == "doctor":
        return doctor(cfg, s)
    if args.action == "usage":
        return usage_report(cfg, s, args.project, args.assume)
    serve(cfg, root, args.action == "tick", args.config)


if __name__ == "__main__":
    sys.exit(main())
