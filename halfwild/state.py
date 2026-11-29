"""Execution and publication identities. Only SQLite transactions allocate capacity."""

import json
import re
import sqlite3
import time
import uuid
from pathlib import Path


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
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS jobs(project TEXT, issue INTEGER, phase TEXT, reason TEXT,
          spec TEXT, waits TEXT DEFAULT '[]', run TEXT, checkpoint TEXT DEFAULT '',
          PRIMARY KEY(project,issue));
        CREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY, project TEXT, issue INTEGER,
          agent TEXT, model TEXT, state TEXT, pid INTEGER, birth TEXT, created REAL, result TEXT);
        CREATE UNIQUE INDEX IF NOT EXISTS project_slot ON runs(project)
          WHERE state IN ('reserved','accepted','uncertain');
        CREATE TABLE IF NOT EXISTS effects(run TEXT, kind TEXT, state TEXT, receipt TEXT,
          PRIMARY KEY(run,kind));
        CREATE TABLE IF NOT EXISTS backoff(project TEXT PRIMARY KEY,until REAL);
        CREATE TABLE IF NOT EXISTS events(at REAL,run TEXT,event TEXT);
        """)

    def event(self, run, action):
        self.db.execute("insert into events values(?,?,?)", (time.time(), run, action))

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

    def reserve(self, limit, allowed):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            active = {
                r[0]
                for r in self.db.execute(
                    "select project from runs where state in ('reserved','accepted','uncertain')"
                )
            }
            rows = self.db.execute(
                "select * from jobs where phase='queued' order by json_extract(spec,'$.priority'),issue,project"
            ).fetchall()
            j = next(
                (
                    r
                    for r in rows
                    if (r["project"], r["issue"]) in allowed
                    and r["project"] not in active
                ),
                None,
            )
            if len(active) >= limit or j is None:
                self.db.commit()
                return None
            rid = str(uuid.uuid4())
            spec = json.loads(j["spec"])
            self.db.execute(
                "insert into runs values(?,?,?,?,?,?,NULL,NULL,?,NULL)",
                (
                    rid,
                    j["project"],
                    j["issue"],
                    spec["agent"],
                    spec["model"],
                    "reserved",
                    time.time(),
                ),
            )
            self.db.execute(
                "update jobs set phase='running',run=?,reason='' where project=? and issue=?",
                (rid, j["project"], j["issue"]),
            )
            self.event(rid, "reserved")
            self.db.commit()
            return rid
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
        """Commit result and next step together; waiting releases the partial-index slot."""
        phases = {
            "ready": "publishing",
            "blocked": "waiting",
            "failed": "failed",
            "uncertain": "uncertain",
        }
        self.db.execute("BEGIN IMMEDIATE")
        try:
            changed = self.db.execute(
                "update runs set state=?,result=? where id=? and state in ('accepted','reserved','uncertain')",
                (status, json.dumps(result), rid),
            ).rowcount
            if changed:
                self.db.execute(
                    """update jobs set phase=case when phase='draining' then ? else ? end,
                    reason=case when phase='draining' then reason || '; original run retained: ' || ? else ? end,
                    waits=?, checkpoint=coalesce(nullif(?, ''),checkpoint) where run=?""",
                    (
                        "cancelled-uncertain" if status == "uncertain" else "cancelled",
                        phases[status],
                        result.get("reason", status),
                        result.get("reason", ""),
                        json.dumps(result.get("depends_on", [])),
                        result.get("checkpoint", ""),
                        rid,
                    ),
                )
                self.event(rid, status)
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise
