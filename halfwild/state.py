"""Durable dispatch state. Only SQLite transactions allocate capacity."""

import collections
import json
import re
import sqlite3
import time
import uuid
from pathlib import Path

from . import limits, stages


def dependencies(body):
    block = re.search(r"```halfwild-task\s*\n(.*?)\n```", body, re.S)
    if block:
        value = json.loads(block[1])
        if not isinstance(value, dict):
            raise ValueError("invalid dependency contract")
        deps = value.get("depends_on", [])
        if (
            value.get("version") != 1
            or not isinstance(deps, list)
            or any(type(n) is not int or n <= 0 for n in deps)
        ):
            raise ValueError("invalid dependency contract")
        return deps
    line = re.search(r"^Depends on:\s*([^\n]*)", body, re.M | re.I)
    if not line or line[1].strip().lower() == "none":
        return []
    parts = re.split(r"[, \t]+", line[1].strip())
    if not all(re.fullmatch(r"#?[1-9]\d*", part) for part in parts):
        raise ValueError("invalid dependency contract")
    deps = [int(part.lstrip("#")) for part in parts]
    if any(n <= 0 for n in deps):
        raise ValueError("invalid dependency contract")
    return deps


SCHEMA_VERSION = 8
MAX_WAIT = 30 * 86400
# Run states that own capacity: a reserved or accepted run is live, and an uncertain
# run keeps its slot until an operator resolves it.
LIVE = "('reserved','accepted','uncertain')"


def iso(ts):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def parse_wait(value, now=None):
    """A timed-wait deadline: ISO-8601 (UTC unless an offset is given) or +N[mhd].

    Returns epoch seconds. Raises ValueError for anything unparseable, in the past
    or more than MAX_WAIT ahead."""
    import datetime

    now = time.time() if now is None else now
    text = str(value).strip()
    relative = re.fullmatch(r"\+(\d+(?:\.\d+)?)([mhd])", text)
    if relative:
        ts = now + float(relative[1]) * {"m": 60, "h": 3600, "d": 86400}[relative[2]]
    else:
        try:
            moment = datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            raise ValueError(f"not an ISO-8601 time or +N[mhd]: {text[:40]!r}") from None
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=datetime.timezone.utc)
        ts = moment.timestamp()
    if ts <= now:
        raise ValueError(f"{iso(ts)} is not in the future")
    if ts - now > MAX_WAIT:
        raise ValueError(f"{iso(ts)} is more than {MAX_WAIT // 86400} days ahead")
    return ts


def backup(db, root, version):
    """Copy the database before a schema migration."""
    target = root / f"halfwild.sqlite.bak-v{version}-{int(time.time())}"
    with sqlite3.connect(target) as copy:
        db.backup(copy)
    target.chmod(0o600)
    return target


class State:
    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.db = sqlite3.connect(
            self.root / "halfwild.sqlite", timeout=10, isolation_level=None
        )
        self.db.row_factory = sqlite3.Row
        self.db.execute("pragma journal_mode=WAL")
        self.db.execute("pragma synchronous=FULL")
        version = self.db.execute("pragma user_version").fetchone()[0]
        populated = self.db.execute(
            "select 1 from sqlite_master where name='jobs'"
        ).fetchone()
        if populated and version < SCHEMA_VERSION:
            backup(self.db, self.root, version)
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS jobs(project TEXT, issue INTEGER, phase TEXT, reason TEXT,
          spec TEXT, waits TEXT DEFAULT '[]', run TEXT, checkpoint TEXT DEFAULT '',
          PRIMARY KEY(project,issue));
        CREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY, project TEXT, issue INTEGER,
          agent TEXT, model TEXT, state TEXT, pid INTEGER, birth TEXT, created REAL, result TEXT);
        CREATE TABLE IF NOT EXISTS run_clock(
          run TEXT PRIMARY KEY, project TEXT, issue INTEGER, started REAL, ceiling REAL, seconds REAL);
        CREATE INDEX IF NOT EXISTS issue_clock ON run_clock(project,issue);
        CREATE TABLE IF NOT EXISTS effects(run TEXT, kind TEXT, state TEXT, receipt TEXT,
          PRIMARY KEY(run,kind));
        CREATE TABLE IF NOT EXISTS backoff(project TEXT PRIMARY KEY,until REAL);
        CREATE TABLE IF NOT EXISTS project_identity(name TEXT PRIMARY KEY,tracker TEXT,repo TEXT, UNIQUE(tracker,repo));
        CREATE TABLE IF NOT EXISTS route_holds(key TEXT PRIMARY KEY,reason TEXT,until REAL);
        CREATE TABLE IF NOT EXISTS job_routes(project TEXT,issue INTEGER,route TEXT,PRIMARY KEY(project,issue));
        CREATE TABLE IF NOT EXISTS assignments(run TEXT PRIMARY KEY,route TEXT,role TEXT);
        CREATE TABLE IF NOT EXISTS consultation_misses(project TEXT,issue INTEGER,level INTEGER,
          route_key TEXT,attempts INTEGER,reason TEXT, PRIMARY KEY(project,issue,level,route_key));
        CREATE TABLE IF NOT EXISTS consultations(project TEXT,issue INTEGER,level INTEGER,
          question TEXT,advice TEXT,worker TEXT,ladder TEXT, PRIMARY KEY(project,issue,level));
        CREATE TABLE IF NOT EXISTS dispatches(
            run TEXT PRIMARY KEY, project TEXT, issue INTEGER, stage TEXT, lane TEXT,
            ready REAL, started REAL, receipt TEXT);
        CREATE INDEX IF NOT EXISTS dispatch_project ON dispatches(project);
        CREATE INDEX IF NOT EXISTS dispatch_receipt ON dispatches(project,issue,receipt);
        CREATE TABLE IF NOT EXISTS events(at REAL,run TEXT,event TEXT);
        CREATE TABLE IF NOT EXISTS agent_sessions(project TEXT,issue INTEGER,role TEXT,
          route TEXT,session TEXT,PRIMARY KEY(project,issue,role));
        CREATE TABLE IF NOT EXISTS paused(project TEXT PRIMARY KEY,reason TEXT,at REAL);
        CREATE TABLE IF NOT EXISTS notified(key TEXT PRIMARY KEY,at REAL);
        """)

        # Serialize the additive migration with other controller/worker connections.
        self.db.execute("begin immediate")
        try:
            if "role" not in {
                r["name"] for r in self.db.execute("pragma table_info(runs)")
            }:
                self.db.execute(
                    "alter table runs add column role TEXT NOT NULL DEFAULT 'worker'"
                )
                self.db.execute("drop index if exists project_slot")
            columns = {r["name"] for r in self.db.execute("pragma table_info(jobs)")}
            for name, kind in (
                ("turns", "INTEGER NOT NULL DEFAULT 0"),
                ("turn_ended", "REAL"),
                ("seen", "TEXT"),
                ("closed_at", "REAL"),
                ("not_before", "REAL"),
            ):
                if name not in columns:
                    self.db.execute(f"alter table jobs add column {name} {kind}")
            if "round" not in {r["name"] for r in self.db.execute("pragma table_info(consultations)")}:
                # Each consultation round can span several question/advice exchanges.
                self.db.execute("alter table consultations add column round INTEGER")
                self.db.execute("update consultations set round=level where round is null")
            # 0.3 publication phases: HalfWild no longer publishes or merges.
            self.db.execute(
                """update jobs set phase='held',reason='unfinished 0.3 publication; finish it on the tracker, then requeue'
                   where phase in ('publishing','merging')"""
            )
            self.db.execute("update jobs set phase='handed_off' where phase='review'")
            # Up to 0.12 a partial *unique* index allowed one live worker per project.
            # From schema 7 admission counts live workers per project inside reserve()'s
            # immediate transaction instead (max_workers). The index keeps its name but is
            # no longer unique: an older release's "create unique index if not exists
            # project_slot" is then a no-op, so a downgrade still opens this database.
            unique = {r["name"]: r["unique"] for r in self.db.execute("pragma index_list(runs)")}
            if unique.get("project_slot"):
                self.db.execute("drop index project_slot")
            self.db.execute(f"""create index if not exists project_slot on runs(project)
                             where role='worker' and state in {LIVE}""")
            self.db.execute(f"pragma user_version={SCHEMA_VERSION}")
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def event(self, run, action):
        self.db.execute("insert into events values(?,?,?)", (time.time(), run, action))

    def runtime(self, project, issue):
        """Closed worker time plus any still-open turn, counted once per run."""
        return self.db.execute(
            """select coalesce(sum(coalesce(seconds, min(ceiling,max(0,?-started)))),0)
               from run_clock where project=? and issue=?""", (time.time(), project, issue)
        ).fetchone()[0]

    def worker_turns(self, project, issue):
        # A rejected launch uses time but consumes no worker turn.
        return self.db.execute(
            """select count(*) from run_clock c join runs r on r.id=c.run
               where c.project=? and c.issue=? and r.state not in ('rejected','failed')""",
            (project, issue),
        ).fetchone()[0]

    def start_clock(self, rid, ceiling):
        # Called before the first CLI launch. A failed resume shares this clock.
        self.db.execute(
            """insert or ignore into run_clock(run,project,issue,started,ceiling)
               select id,project,issue,?,? from runs where id=? and role='worker' and state='accepted'""",
            (time.time(), ceiling, rid),
        )

    def stop_clock(self, rid, elapsed):
        self.db.execute(
            "update run_clock set seconds=min(ceiling,max(0,?)) where run=? and seconds is null",
            (elapsed, rid),
        )

    def status_limits(self, row):
        policy = row.pop("limits_json")
        turns = row.pop("completed_turns")
        if not policy:
            return row
        row["limits"] = policy = json.loads(policy)
        used = self.runtime(row["project"], row["issue"])
        row["active_seconds"] = round(used, 3)
        if policy["runtime"] is not None:
            row["runtime_remaining_seconds"] = round(max(0, policy["runtime"] - used), 3)
        active = self.db.execute(
            "select started,ceiling from run_clock where run=? and seconds is null", (row["run"],)
        ).fetchone()
        if policy["turn_scope"] == "issue":
            turns = self.worker_turns(row["project"], row["issue"])
        elif active:
            turns += 1
        elif row["phase"] == "held" and (row["reason"] or "").startswith("turn limit reached"):
            turns = policy["turns"]
        row["turns_remaining"] = max(0, policy["turns"] - turns)
        if active:
            started, ceiling = active
            row["turn_remaining_seconds"] = round(max(0, ceiling - max(0, time.time() - started)), 3)
            row["turn_deadline"] = iso(started + ceiling)
            row["effective_timeout"] = ceiling
            row["effective_warning"] = limits.warning(policy, ceiling)
        else:
            row["effective_timeout"], row["effective_warning"] = limits.allocation(policy, used)
        return row

    def observe(self, project, issue, spec, blocked):
        with self.db:
            self.db.execute(
                """insert into jobs(project,issue,phase,reason,spec) values(?,?,?,?,?)
              on conflict(project,issue) do update set spec=excluded.spec,phase=excluded.phase,
              reason=excluded.reason where jobs.phase in ('queued','waiting')""",
                (
                    project,
                    issue,
                    "waiting" if blocked else "queued",
                    blocked,
                    json.dumps(spec),
                ),
            )

    def reserve(self, limit, allowed, consultant_limit=1, max_workers=None):
        """Reserve one run for the next admissible job, or return None.

        limit caps live worker runs across all projects, consultant_limit live
        consultant runs, and max_workers (a mapping of project to its own cap,
        default 1) live worker runs per project. All counts are read and the run
        inserted in one immediate transaction, so concurrent callers (another
        controller connection, a second tick) serialize and never overshoot.

        Fair order: among admissible jobs, those of projects with fewer live
        workers come first, then priority, issue number and project name. A
        project's next concurrent worker therefore waits until every other
        project with admissible work runs as many."""
        caps = max_workers or {}
        self.db.execute("BEGIN IMMEDIATE")
        try:
            # A running job keeps its reservation-time spec. Neither tracker edits
            # nor a config reload may opt a previous turn into concurrent work.
            running = collections.Counter()
            exclusive = set()
            active = collections.defaultdict(list)
            for project, state, rid, raw in self.db.execute(
                f"""select r.project,r.state,r.id,j.spec
                    from runs r left join jobs j on j.run=r.id
                    and j.project=r.project and j.issue=r.issue
                    where r.role='worker' and r.state in {LIVE}"""
            ):
                running[project] += 1
                info = json.loads(raw or "{}")
                active[project].append({} if state == "uncertain" else dict(info, dispatch_id=rid))
                if state == "uncertain" or not info.get("parallel"):
                    exclusive.add(project)
            total = sum(running.values())
            advisers = self.db.execute(
                f"select count(*) from runs where role='consultant' and state in {LIVE}"
            ).fetchone()[0]

            def free(row):
                spec = json.loads(row["spec"])
                route = spec.get("routing")
                if (
                    route
                    and self.db.execute(
                        """select 1 from route_holds where key in (?,?)
                                    and (until is null or until>?) limit 1""",
                        (route["key"], route["auth_key"], time.time()),
                    ).fetchone()
                ):
                    return False
                if spec.get("role") == "consultant":
                    return advisers < consultant_limit
                project = row["project"]
                policy = spec.get("limits")
                if policy:
                    used = self.runtime(project, row["issue"])
                    timeout, _ = limits.allocation(policy, used)
                    turns = (self.worker_turns(project, row["issue"])
                             if policy["turn_scope"] == "issue" else row["turns"])
                    if timeout <= 0 or turns >= policy["turns"]:
                        reason = "active runtime exhausted" if timeout <= 0 else "turn limit reached"
                        self.db.execute(
                            "update jobs set phase='waiting',reason=? where project=? and issue=?",
                            (reason, project, row["issue"]),
                        )
                        return False
                if spec.get("stage"):
                    return total < limit and running[project] < caps.get(project, 1)
                if total >= limit or project in exclusive:
                    return False
                if running[project] and not spec.get("parallel"):
                    # Let a queued exclusive turn drain this project's slots.
                    exclusive.add(project)
                    return False
                return running[project] < caps.get(project, 1)

            rows = self.db.execute(
                "select * from jobs where phase='queued' order by json_extract(spec,'$.priority'),issue,project"
            ).fetchall()
            # Replace each opted-in project's list with its best compatible
            # candidate. Keep the cross-project fairness and admission gates.
            groups = collections.defaultdict(list)
            ordinary = []
            for row in rows:
                project = row["project"]
                spec = json.loads(row["spec"])
                if spec.get("stage"):
                    # A finished stage must be rediscovered before a new reservation.
                    if (project, row["issue"]) in allowed and spec.get("ready_since") and free(row):
                        groups[project].append(row)
                else:
                    ordinary.append(row)
            for project, group in groups.items():
                candidate = stages.choose(self.db, project, group, active[project],
                                          caps.get(project, 1), time.time())
                if candidate is not None:
                    ordinary.append(candidate)
            rows = sorted(ordinary, key=lambda r: (running[r["project"]],
                          json.loads(r["spec"]).get("priority", 3), r["issue"], r["project"]))
            j = next(
                (r for r in rows if (r["project"], r["issue"]) in allowed and free(r)),
                None,
            )
            if j is None:
                self.db.commit()
                return None
            rid = str(uuid.uuid4())
            spec = json.loads(j["spec"])
            self.db.execute(
                "insert into runs values(?,?,?,?,?,?,NULL,NULL,?,NULL,?)",
                (
                    rid,
                    j["project"],
                    j["issue"],
                    spec["agent"],
                    spec["model"],
                    "reserved",
                    time.time(),
                    spec.get("role", "worker"),
                ),
            )
            self.db.execute(
                "update jobs set phase='running',run=?,reason='',not_before=null,spec=json_set(spec,'$.woken',json('false')) where project=? and issue=?",
                (rid, j["project"], j["issue"]),
            )
            self.db.execute(
                "insert into assignments values(?,?,?)",
                (rid, json.dumps(spec.get("routing", {})), spec.get("role", "worker")),
            )
            if spec.get("stage"):
                self.db.execute("insert into dispatches values(?,?,?,?,?,?,?,null)",
                                (rid, j["project"], j["issue"], spec["stage"], spec["lane"],
                                 spec["ready_since"], time.time()))
                self.db.execute("update jobs set spec=json_remove(spec,'$.ready_since') where run=?", (rid,))
            if spec.get("handoff"):
                # Change the pin and drop only the old worker conversation in
                # the reservation transaction, after all admission checks.
                route = spec["routing"]
                self.db.execute(
                    "update job_routes set route=? where project=? and issue=?",
                    (json.dumps(route), j["project"], j["issue"]),
                )
                self.forget_session(j["project"], j["issue"], "worker")
                self.event(rid, spec["handoff"])
            self.event(rid, "reserved")
            self.db.commit()
            return rid
        except BaseException:
            self.db.rollback()
            raise

    def release_pin(self, project, issue, reason):
        self.db.execute("begin immediate")
        try:
            job = self.db.execute(
                "select phase from jobs where project=? and issue=?", (project, issue)
            ).fetchone()
            if not job or job["phase"] not in ("waiting", "queued"):
                raise ValueError(
                    "only a waiting or queued item can change its accepted route"
                )
            if not self.db.execute(
                "delete from job_routes where project=? and issue=?", (project, issue)
            ).rowcount:
                raise ValueError("item has no accepted route pin")
            self.event(None, f"operator reroute {project}#{issue}: {reason[:180]}")
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def session(self, project, issue, role, route):
        row = self.db.execute(
            "select route,session from agent_sessions where project=? and issue=? and role=?",
            (project, issue, role),
        ).fetchone()
        return row["session"] if row and row["route"] == route else None

    def save_session(self, project, issue, role, route, session):
        self.db.execute(
            "insert or replace into agent_sessions values(?,?,?,?,?)",
            (project, issue, role, route, session),
        )

    def forget_session(self, project, issue, role=None):
        self.db.execute(
            "delete from agent_sessions where project=? and issue=? and (? is null or role=?)",
            (project, issue, role, role),
        )

    def paused(self):
        return {r[0]: r[1] for r in self.db.execute("select project,reason from paused")}

    def pause(self, project, reason):
        self.db.execute("insert or replace into paused values(?,?,?)", (project, reason, time.time()))
        self.event(None, f"operator paused {project}: {reason[:180]}")

    def resume(self, project):
        if not self.db.execute("delete from paused where project=?", (project,)).rowcount:
            raise ValueError("project is not paused")
        self.event(None, f"operator resumed {project}")

    def requeue(self, project, issue, reason):
        """Operator decision: give a held, handed-off or failed item another turn."""
        self.db.execute("begin immediate")
        try:
            if not self.db.execute(
                """update jobs set phase='waiting',reason='operator requeue',turns=0,not_before=null
                   where project=? and issue=? and (phase in ('held','handed_off','failed','done','cancelled')
                   or (phase='waiting' and not_before is not null))""",
                (project, issue),
            ).rowcount:
                raise ValueError("only a held, handed-off, failed, done, cancelled or timed-waiting item can be requeued")
            self.event(None, f"operator requeue {project}#{issue}: {reason[:180]}")
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def wait(self, project, issue, until, reason):
        """Operator decision: park an idle item until a time; a new comment still wakes it."""
        self.db.execute("begin immediate")
        try:
            if not self.db.execute(
                """update jobs set phase='waiting',not_before=?,reason=?,turns=0,turn_ended=?
                   where project=? and issue=? and phase in ('held','handed_off','waiting','queued')""",
                (until, f"timed wait until {iso(until)}: {' '.join(reason.split())[:300]}", time.time(), project, issue),
            ).rowcount:
                raise ValueError("only a held, handed-off, waiting or queued item can be given a timed wait")
            self.event(None, f"operator timed wait {project}#{issue} until {iso(until)}: {reason[:160]}")
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def claim(self, rid, pid, birth):
        return (
            self.db.execute(
                "update runs set state='accepted',pid=?,birth=? where id=? and state='reserved'",
                (pid, birth, rid),
            ).rowcount
            == 1
        )

    def finish(self, rid, status, result):
        """Commit result and next step together; any outcome but uncertain releases the slot."""
        phases = {
            "done": "handed_off",
            "continue": "queued",
            "wait": "waiting",
            "held": "held",
            "blocked": "waiting",
            "failed": "failed",
            "uncertain": "uncertain",
            "rejected": "waiting",
            "consult": "waiting",
            "advised": "waiting",
            "advice_missing": "waiting",
        }
        self.db.execute("BEGIN IMMEDIATE")
        try:
            changed = self.db.execute(
                "update runs set state=?,result=? where id=? and state in ('accepted','reserved','uncertain')",
                (status, json.dumps(result), rid),
            ).rowcount
            if changed:
                # If a launched worker vanished, its actual stopping time is
                # unknown. Reserve the full slice once, even across recovery.
                self.db.execute(
                    "update run_clock set seconds=ceiling where run=? and seconds is null", (rid,)
                )
                assignment = self.db.execute(
                    "select route from assignments where run=?", (rid,)
                ).fetchone()
                route = json.loads(assignment[0]) if assignment else {}
                if status in ("done", "continue", "wait", "held", "blocked", "consult") and route:
                    self.db.execute(
                        """insert or ignore into job_routes select project,issue,?
                                    from runs where id=? and role='worker'""",
                        (json.dumps(route), rid),
                    )
                if (
                    status in ("advice_missing", "rejected")
                    and result["reason"] != "dedicated authentication profile busy"
                ):
                    job = self.db.execute(
                        "select project,issue,spec from jobs where run=?", (rid,)
                    ).fetchone()
                    spec = json.loads(job["spec"])
                    if spec.get("role") == "consultant":
                        self.db.execute(
                            """insert into consultation_misses values(?,?,?,?,?,?)
                            on conflict(project,issue,level,route_key) do update set attempts=attempts+excluded.attempts,reason=excluded.reason""",
                            (
                                job["project"],
                                job["issue"],
                                len(spec["history"]),
                                route["key"],
                                spec.get("consultant_attempts", 2)
                                if status == "advice_missing"
                                else 1,
                                result["reason"],
                            ),
                        )
                if status == "rejected" and route:
                    self.db.execute(
                        "insert or replace into route_holds values(?,?,?)",
                        (
                            route["auth_key"]
                            if result.get("account_limit")
                            else route["key"],
                            result["reason"],
                            result.get("until"),
                        ),
                    )
                if status in ("consult", "advised"):
                    job = self.db.execute(
                        "select * from jobs where run=?", (rid,)
                    ).fetchone()
                    if status == "consult":
                        self.db.execute(
                            "insert into consultations(project,issue,level,question,advice,worker,ladder,round) values(?,?,?,?,NULL,?,?,?)",
                            (
                                job["project"],
                                job["issue"],
                                result["level"],
                                json.dumps(result["question"]),
                                json.dumps(route),
                                json.dumps(result["ladder"]),
                                result.get("round", result["level"]),
                            ),
                        )
                    else:
                        self.db.execute(
                            "update consultations set advice=? where project=? and issue=? and level=? and advice is null",
                            (
                                result["advice"],
                                job["project"],
                                job["issue"],
                                result["level"],
                            ),
                        )
                self.db.execute(
                    """update jobs set phase=case when phase='draining' then ? else ? end,
                    reason=case when phase='draining' then reason || '; original run retained: ' || ? else ? end,
                    waits=?, checkpoint=coalesce(nullif(?, ''),checkpoint),
                    turns=case when ?='continue' then turns+1 when ? in ('done','held','blocked','wait') then 0 else turns end,
                    turn_ended=case when ? in ('done','continue','wait','held','blocked','consult') then ? else turn_ended end,
                    not_before=?,
                    seen=coalesce(?, seen)
                    where run=?""",
                    (
                        "cancelled-uncertain" if status == "uncertain" else "cancelled",
                        phases[status],
                        result.get("reason", status),
                        result.get("reason", ""),
                        json.dumps(result.get("depends_on", [])),
                        result.get("checkpoint", ""),
                        status,
                        status,
                        status,
                        time.time(),
                        result.get("not_before") if status == "wait" else None,
                        result.get("seen"),
                        rid,
                    ),
                )
                if status == "continue" and result.get("snapshot_receipt"):
                    self.db.execute("update dispatches set receipt=? where run=? and stage='snapshot'",
                                    (result["snapshot_receipt"], rid))
                self.event(rid, status)
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise
