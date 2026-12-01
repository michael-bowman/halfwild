"""The published 0.1 schema can be opened with work still in flight."""

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from halfwild.state import State


class Upgrade(unittest.TestCase):
    def test_populated_v01(self):
        with tempfile.TemporaryDirectory() as d:
            prev = sqlite3.connect(Path(d) / "halfwild.sqlite")
            prev.executescript("""
            CREATE TABLE jobs(project TEXT, issue INTEGER, phase TEXT, reason TEXT,
              spec TEXT, waits TEXT DEFAULT '[]', run TEXT, checkpoint TEXT DEFAULT '',PRIMARY KEY(project,issue));
            CREATE TABLE runs(id TEXT PRIMARY KEY, project TEXT, issue INTEGER,agent TEXT, model TEXT, state TEXT,
              pid INTEGER,birth TEXT,created REAL,result TEXT);
            CREATE UNIQUE INDEX project_slot ON runs(project) WHERE state in ('reserved','accepted','uncertain');
            """)
            for n, phase, run in [(1, "running", "old"), (2, "waiting", None)]:
                prev.execute(
                    "insert into jobs values('a',?,?, '',?, ?, ?, 'preserved')",
                    (
                        n,
                        phase,
                        json.dumps({"agent": "codex", "model": "m", "priority": 1}),
                        json.dumps([5]) if n == 2 else "[]",
                        run,
                    ),
                )
            prev.execute(
                "insert into runs values('old','a',1,'codex','m','accepted',123,'birth',123,null)"
            )
            prev.commit()
            prev.close()
            s = State(d)
            old = s.db.execute("select * from runs where id='old'").fetchone()
            self.assertEqual(
                (old["role"], old["state"], old["birth"]),
                ("worker", "accepted", "birth"),
            )
            self.assertIsNone(s.reserve(2, {("a", 2)}))
            self.assertEqual(
                tuple(
                    s.db.execute(
                        "select waits,checkpoint from jobs where issue=2"
                    ).fetchone()
                ),
                ("[5]", "preserved"),
            )
            s.finish("old", "done", {"reason": "handed off"})
            s.db.close()
            reopened = State(d)
            self.assertEqual(
                reopened.db.execute("select phase from jobs where issue=1").fetchone()[
                    0
                ],
                "handed_off",
            )
            reopened.db.close()

    def test_v03_publication_phases_are_held_for_the_operator(self):
        with tempfile.TemporaryDirectory() as d:
            s = State(d)
            for n, phase in [(1, "publishing"), (2, "merging"), (3, "review")]:
                s.db.execute("insert into jobs(project,issue,phase,reason,spec) values('a',?,?,'','{}')", (n, phase))
            s.db.close()
            s = State(d)
            phases = dict(s.db.execute("select issue,phase from jobs"))
            self.assertEqual(phases, {1: "held", 2: "held", 3: "handed_off"})
            self.assertIn("0.3 publication", s.db.execute("select reason from jobs where issue=1").fetchone()[0])
            s.db.close()
