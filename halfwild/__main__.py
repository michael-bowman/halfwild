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

from .engine import Engine, birth, worker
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
                        engine.tick()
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
            'demo=true\ninterval=0.2\n[projects.demo]\neditable=["value.py"]\ncontext=["value.py"]\ntest=[]\n[agents.demo]\nmodel="offline"\n'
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
                lambda: s.db.execute("select phase from jobs").fetchone()[0] == "review"
            )
            assert s.db.execute("select count(*) from runs").fetchone()[0] == 1
            print("PASS: one run, same worker, verified fix, one simulated review.")
        finally:
            proc.terminate()
            proc.wait(timeout=10)


def main():
    os.umask(0o077)
    p = argparse.ArgumentParser(prog="halfwild")
    p.add_argument("--root", type=Path, default=DEFAULT)
    p.add_argument(
        "--config", type=Path, default=Path.home() / ".config/halfwild/config.toml"
    )
    sub = p.add_subparsers(dest="action", required=True)
    for x in ["serve", "tick", "status", "doctor", "demo", "wake"]:
        sub.add_parser(x)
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
    a = sub.add_parser("resolve")
    a.add_argument("run")
    a.add_argument(
        "kind", choices=["agent", "branch", "review", "note", "merge", "closure"]
    )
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
    if args.action == "wake":
        with socket.socket(socket.AF_UNIX) as c:
            c.connect(str(root / "control.sock"))
            print(c.recv(40).decode().strip())
        return
    s = State(root)
    if args.action in ("status", "explain"):
        q = """select j.project,j.issue,j.phase,j.reason,j.run,j.checkpoint,
               r.agent,r.model,r.role,json_extract(a.route,'$.route') as route,
               json_extract(a.route,'$.primary') as requested_route,json_extract(a.route,'$.auth') as authentication_profile,
               r.state as execution_state,r.pid as original_worker_pid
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
            for row in s.db.execute(
                "select kind,state,receipt from effects where run=?", (rows[0]["run"],)
            ):
                print(json.dumps(dict(row)))
        return
    if args.action == "reroute":
        with (root / "controller.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            s.release_pin(args.project, args.issue, args.reason)
        return
    if args.action == "resolve":
        r = s.db.execute("select * from runs where id=?", (args.run,)).fetchone()
        if not r:
            raise ValueError("unknown run")
        # Serialize operator reconciliation against a controller tick.
        with (root / "controller.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            s.db.execute("begin immediate")
            if args.kind == "agent":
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
            elif not s.db.execute(
                "update effects set state='retry' where run=? and kind=? and state='intent'",
                (args.run, args.kind),
            ).rowcount:
                raise ValueError("no uncertain publication for this identity")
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
        from .sandbox import command
        from .routes import definition

        if not shutil.which("git") or not shutil.which("bwrap"):
            raise RuntimeError("git and bubblewrap required")
        for name, project in cfg["projects"].items():
            t = Tracker(project)
            info = t.call()
            print(
                name,
                "connected",
                info.get("path_with_namespace", info.get("full_name")),
            )
        with tempfile.TemporaryDirectory() as d:
            subprocess.run(command(Path(d), ["/usr/bin/true"]), check=True)
            configured = [
                (name, name, agent)
                for name, agent in cfg["agents"].items()
                if "profile" in agent
            ]
            for name in cfg.get("profiles", {}):
                route, runtime = definition(cfg, name)
                configured.append((name, route["agent"], runtime))
            for name, adapter, a in configured:
                profile = Path(a["profile"]).expanduser()
                if not profile.is_dir():
                    raise ValueError(name + " missing private profile")
                with tempfile.TemporaryDirectory() as h:
                    argv = command(
                        Path(d),
                        a.get("command", [adapter]) + ["--version"],
                        home=Path(h),
                        mounts=a.get("mounts", {}).items(),
                        env=a.get("env", {}),
                    )
                    print(
                        name,
                        subprocess.check_output(argv, timeout=60, text=True).strip(),
                    )
        return
    serve(cfg, root, args.action == "tick", args.config)


if __name__ == "__main__":
    main()
