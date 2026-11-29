import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from halfwild import agents, routes
from halfwild.engine import Engine, finish_reply


class Fixture:
    def __init__(self, name):
        self.name = name
        self.data = {}
        self.done = set()

    def issues(self):
        return [
            dict(number=n, title="fixture", body=body, labels=labels)
            for n, (body, labels) in self.data.items()
            if n not in self.done
        ]

    def closed(self, n):
        return n in self.done


class Backlog(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.trackers = {n: Fixture(n) for n in ("a", "b", "c", "d")}
        self.conf = dict(
            slots=2,
            projects={n: dict(repo=n, agent="codex") for n in self.trackers},
            agents=dict(
                codex=dict(model="small", profile="/codex"),
                claude=dict(model="second", profile="/claude"),
            ),
            profiles={
                "first": dict(
                    adapter="codex", auth="one", model="m1", fallbacks=["second"]
                ),
                "second": dict(adapter="claude", auth="two", model="m2"),
            },
            auth_profiles={"one": {"profile": "/codex"}, "two": {"profile": "/claude"}},
        )
        self.e = Engine(self.conf, self.root)
        self.db = self.e.state.db
        mock = patch(
            "halfwild.engine.Tracker", side_effect=lambda p: self.trackers[p["repo"]]
        )
        mock.start()
        self.addCleanup(mock.stop)
        self.addCleanup(lambda: self.e.state.db.close())

    def restart(self):
        self.db.close()
        self.e = Engine(self.conf, self.root)
        self.db = self.e.state.db

    def seed(self, n=1, labels=(), project="a"):
        self.trackers[project].data[n] = ("", list(labels))
        self.e.discover()

    def test_scheduler_44_issues(self):
        for name, t in self.trackers.items():
            for n in range(1, 12):
                t.data[n] = (
                    "Depends on: #2" if n == 3 else "",
                    ["priority:" + str(n % 3)]
                    + (["halfwild:blocked"] if n == 1 else []),
                )
        completed = set()
        max_slots = 0
        for tick in range(75):
            if tick in (2, 9):
                self.restart()
            allowed = self.e.discover()
            while self.e.state.reserve(2, allowed):
                pass
            rows = self.db.execute(
                "select * from runs where state='reserved'"
            ).fetchall()
            max_slots = max(max_slots, len(rows))
            self.assertLessEqual(len(rows), 2)
            self.assertEqual(len(rows), len({r["project"] for r in rows}))
            for r in rows:
                key = (r["project"], r["issue"])
                self.assertNotIn(key, completed)
                completed.add(key)
                if r["issue"] == 3:
                    self.assertIn((r["project"], 2), completed)
                if tick == 0 and r == rows[0]:
                    self.trackers[key[0]].data.pop(key[1])
                    self.e.discover()
                self.e.state.finish(r["id"], "ready", {"commit": "test"})
                self.db.execute(
                    "update jobs set phase='review' where run=? and phase='publishing'",
                    (r["id"],),
                )
                self.trackers[key[0]].done.add(key[1])
            if tick == 10:
                for t in self.trackers.values():
                    t.data[1] = ("", [])
            if len(completed) == 44:
                break
        self.assertEqual(len(completed), 44)
        self.assertEqual(max_slots, 2)
        self.assertEqual(
            dict(self.db.execute("select phase,count(*) from jobs group by phase")),
            {"review": 43, "cancelled": 1},
        )

    def profiles(self):
        p = self.conf["projects"]["a"]
        p.pop("agent")
        p["enabled_profiles"] = ["first", "second"]
        self.conf["default_profile"] = "first"
        return p

    def test_selection_cooldown_and_config_recovery(self):
        p = self.profiles()

        def select(labels=()):
            return routes.select(self.conf, p, labels, self.db)

        self.assertEqual(select()["route"], "first")
        p["default_profile"] = "second"
        self.assertEqual(select()["route"], "second")
        self.assertEqual(select(["profile:first"])["route"], "first")
        self.assertEqual(select(["agent:codex"])["route"], "first")
        for labels in (["profile:rogue"], ["agent:codex", "profile:first"]):
            with self.assertRaises(routes.Unavailable):
                select(labels)
        first = select(["profile:first"])
        self.db.execute(
            "insert into route_holds values(?,?,?)",
            (first["auth_key"], "rate limited", time.time() + 60),
        )
        self.assertEqual(select(["profile:first"])["route"], "second")
        second = select()
        self.db.execute(
            "insert into route_holds values(?,?,null)",
            (second["key"], "model unavailable"),
        )
        with self.assertRaises(routes.Unavailable):
            select(["profile:first"])
        self.conf["profiles"]["second"]["model"] = "corrected"
        self.assertEqual(select(["profile:first"])["model"], "corrected")
        self.db.execute(
            "update route_holds set until=0 where key=?", (first["auth_key"],)
        )
        self.assertEqual(select(["profile:first"])["route"], "first")

    def test_consult_escalate_fallback_restart(self):
        p = self.profiles()
        p["consultants"] = ["first", "second"]
        self.seed()

        def allocate():
            allowed = self.e.discover()
            run = self.e.state.reserve(2, allowed)
            job = self.db.execute("select * from jobs where run=?", (run,)).fetchone()
            return run, json.loads(job["spec"])

        def finish(run, spec, reply):
            finish_reply(
                self.e.state, run, self.root, {"spec": spec, "project": {}}, reply
            )

        question = dict(
            question="why?", tried="ran failing test", observed="expected two, got one"
        )
        run, spec = allocate()
        finish(run, spec, {"consult": question})
        self.restart()
        run, spec = allocate()
        self.assertEqual(spec["role"], "consultant")
        self.e.state.finish(
            run, "rejected", {"reason": "model unavailable", "until": None}
        )
        run, spec = allocate()
        self.assertEqual(spec["routing"]["route"], "second")
        self.assertEqual(len(spec["history"]), 1)
        finish(run, spec, {"advice": "review negative input"})
        # Restore the worker's initial route.
        self.db.execute("delete from route_holds")
        run, spec = allocate()
        self.assertEqual(spec["role"], "worker")
        self.assertEqual(spec["history"][0]["advice"], "review negative input")
        question["observed"] = "negative case passed, zero still fails"
        finish(run, spec, {"consult": question})
        run, spec = allocate()
        self.assertEqual(spec["routing"]["route"], "second")
        self.assertEqual(len(spec["history"]), 2)
        finish(run, spec, {"advice": "repair zero case"})
        run, spec = allocate()
        finish(run, spec, {"consult": question})
        self.assertIn(
            "ladder exhausted", self.db.execute("select reason from jobs").fetchone()[0]
        )

    def test_dependency_does_not_consult_and_uncertainty_does_not_fall_back(self):
        p = self.profiles()
        p["consultants"] = ["second"]
        self.trackers["a"].data[1] = ("Depends on: #7", [])
        self.assertFalse(self.e.discover())
        self.assertEqual(
            self.db.execute("select count(*) from consultations").fetchone()[0], 0
        )
        self.trackers["a"].done.add(7)
        allowed = self.e.discover()
        run = self.e.state.reserve(2, allowed)
        self.e.state.finish(
            run, "uncertain", {"reason": "lost connection after acceptance"}
        )
        self.restart()
        self.assertIsNone(self.e.state.reserve(2, self.e.discover()))
        self.assertEqual(self.db.execute("select count(*) from runs").fetchone()[0], 1)

    def test_cli_outcomes(self):
        agents.route_error(['{"type":"agent_message","text":"unknown model"}'])
        agents.route_error(
            [
                '{"type":"text","part":{"text":"work"}}',
                '{"type":"error","message":"unknown model"}',
            ]
        )
        with self.assertRaises(routes.Rejected):
            agents.route_error(
                ['{"type":"turn.failed","error":{"code":"model_not_found"}}']
            )
        with self.assertRaises(routes.Rejected) as cm:
            agents.route_error(
                ['{"type":"error","message":"rate_limit_exceeded retry in 47"}']
            )
        self.assertEqual(cm.exception.delay, 47)

    def test_separate_consultant_capacity_and_api_opt_in(self):
        p = self.profiles()
        p["consultants"] = ["second"]
        self.seed()
        rid = self.e.state.reserve(1, self.e.discover())
        spec = json.loads(
            self.db.execute("select spec from jobs where run=?", (rid,)).fetchone()[0]
        )
        finish_reply(
            self.e.state,
            rid,
            self.root,
            {"spec": spec, "project": {}},
            {"consult": dict(question="q", tried="a", observed="error")},
        )
        self.seed(2)
        eligible = self.e.discover()
        self.assertIsNotNone(self.e.state.reserve(1, eligible))
        self.assertIsNotNone(self.e.state.reserve(1, eligible))
        self.assertIsNone(self.e.state.reserve(1, eligible))
        self.assertEqual(
            {
                r[0]
                for r in self.db.execute("select role from runs where state='reserved'")
            },
            {"worker", "consultant"},
        )
        self.conf["auth_profiles"]["two"]["method"] = "api"
        first = routes.select(self.conf, p, [], self.db)
        self.db.execute(
            "insert into route_holds values(?,?,null)", (first["key"], "unavailable")
        )
        with self.assertRaisesRegex(routes.Unavailable, "billable fallback disabled"):
            routes.select(self.conf, p, [], self.db)
        p["allow_api_fallback"] = True
        self.assertEqual(routes.select(self.conf, p, [], self.db)["method"], "api")

    def test_legacy_project_survives_colliding_profile_name_elsewhere(self):
        self.conf["profiles"]["codex"] = dict(
            adapter="claude", model="other", auth="two"
        )
        self.conf["default_profile"] = "first"
        self.seed(labels=["agent:codex"])
        spec = json.loads(self.db.execute("select spec from jobs").fetchone()[0])
        self.assertEqual((spec["agent"], spec["model"]), ("codex", "small"))
        self.assertTrue(spec["routing"]["legacy"])

    def test_restart_while_consultant_active(self):
        import os
        from halfwild.engine import birth

        p = self.profiles()
        p["consultants"] = ["second"]
        self.seed()
        r = self.e.state.reserve(2, self.e.discover())
        spec = json.loads(
            self.db.execute("select spec from jobs where run=?", (r,)).fetchone()[0]
        )
        finish_reply(
            self.e.state,
            r,
            self.root,
            {"spec": spec, "project": {}},
            {"consult": dict(question="why", tried="case", observed="failed")},
        )
        consult = self.e.state.reserve(2, self.e.discover())
        self.assertTrue(self.e.state.claim(consult, os.getpid(), birth(os.getpid())))
        self.restart()
        self.e.tick()
        self.assertEqual(
            self.db.execute(
                "select count(*) from runs where role='consultant'"
            ).fetchone()[0],
            1,
        )
        self.assertEqual(self.db.execute("select run from jobs").fetchone()[0], consult)

    def test_production_tick_with_forty_two_issues(self):
        import os
        from halfwild.engine import birth

        for t in self.trackers.values():
            for n in range(1, 12):
                t.data[n] = (
                    "Depends on: #2" if n == 5 else "",
                    ["priority:" + str(n % 4)],
                )

        def accept(rid):
            self.assertTrue(self.e.state.claim(rid, os.getpid(), birth(os.getpid())))

        def publish(job):
            self.db.execute("update jobs set phase='review' where run=?", (job["run"],))
            self.trackers[job["project"]].done.add(job["issue"])

        seen = set()
        for at in range(60):
            if at in (1, 11):
                self.restart()
            with (
                patch.object(self.e, "start", side_effect=accept),
                patch.object(self.e, "publish", side_effect=publish),
            ):
                self.e.tick()
            rows = self.db.execute(
                "select * from runs where state='accepted'"
            ).fetchall()
            self.assertLessEqual(len(rows), 2)
            self.assertEqual(len(rows), len({j["project"] for j in rows}))
            for j in rows:
                identity = (j["project"], j["issue"])
                self.assertNotIn(identity, seen)
                seen.add(identity)
                if j["issue"] == 5:
                    self.assertIn(2, self.trackers[j["project"]].done)
                self.e.state.finish(j["id"], "ready", {"commit": "deterministic"})
            if len(seen) == 44 and not rows:
                break
        self.assertEqual(len(seen), 44)
        self.assertEqual(
            self.db.execute(
                "select count(*) from jobs where phase='review'"
            ).fetchone()[0],
            44,
        )

    def test_missing_named_route_cannot_fall_through_to_legacy_api_adapter(self):
        p = self.profiles()
        self.conf["profiles"]["first"]["fallbacks"] = ["claude"]
        p["enabled_profiles"].append("claude")
        first = routes.select(self.conf, p, [], self.db)
        self.db.execute(
            "insert into route_holds values(?,?,null)", (first["key"], "rejected")
        )
        with self.assertRaisesRegex(routes.Unavailable, "missing named profile"):
            routes.select(self.conf, p, [], self.db)

    def test_example_matches_operator_policy(self):
        import tomllib

        config = tomllib.loads(
            (Path(__file__).parents[1] / "examples/backlog.toml").read_text()
        )
        e = Engine(config, self.root)
        self.assertFalse(config["projects"]["client"]["auto_merge"])
        self.assertTrue(config["projects"]["service"]["auto_merge"])
        route = routes.select(config, config["projects"]["service"], [], e.state.db)
        self.assertEqual(
            (route["agent"], route["auth"]), ("codex", "coding-subscription")
        )
        self.assertFalse(config["projects"]["client"].get("consultants"))
        e.state.db.close()

    def test_no_advice_uses_same_level_fallback_and_never_repeats_unusable_answer(self):
        project = self.profiles()
        project["consultants"] = ["first"]
        self.seed()

        def take():
            rid = self.e.state.reserve(2, self.e.discover())
            spec = json.loads(
                self.db.execute("select spec from jobs where run=?", (rid,)).fetchone()[
                    0
                ]
            )
            return rid, spec

        rid, spec = take()
        finish_reply(
            self.e.state,
            rid,
            self.root,
            {"project": {}, "spec": spec},
            {"consult": dict(question="q", tried="x", observed="y")},
        )
        rid, spec = take()
        finish_reply(
            self.e.state, rid, self.root, {"project": {}, "spec": spec}, {"advice": ""}
        )
        self.restart()
        rid, spec = take()
        self.assertEqual(
            (spec["role"], spec["routing"]["route"], len(spec["history"])),
            ("consultant", "second", 1),
        )
        finish_reply(
            self.e.state, rid, self.root, {"project": {}, "spec": spec}, {"advice": " "}
        )
        self.assertFalse(self.e.discover())
        self.assertIn(
            "consultation attempts exhausted",
            self.db.execute("select reason from jobs").fetchone()[0],
        )
        self.assertEqual(
            self.db.execute(
                "select count(*) from runs where role='consultant'"
            ).fetchone()[0],
            2,
        )

    def test_rejection_between_discovery_and_second_reservation(self):
        p = self.profiles()
        self.conf["projects"]["b"] = dict(p, repo="b")
        for project in ("a", "b"):
            self.trackers[project].data[1] = ("", [])
        allowed = self.e.discover()
        first = self.e.state.reserve(2, allowed)
        self.e.state.finish(
            first,
            "rejected",
            {
                "reason": "shared quota",
                "account_limit": True,
                "until": time.time() + 60,
            },
        )
        self.assertIsNone(self.e.state.reserve(2, allowed))
        next_run = self.e.state.reserve(2, self.e.discover())
        self.assertEqual(
            self.db.execute(
                "select agent from runs where id=?", (next_run,)
            ).fetchone()[0],
            "claude",
        )

    def test_reconfiguration_cannot_retarget_a_project_with_pending_effects(self):
        p = self.conf["projects"]["a"]
        p.update(tracker="gitlab", repo="group/repository")
        self.e.configure(self.conf)
        self.restart()
        new = dict(self.conf, projects={"a": dict(p, repo="group/different")})
        with self.assertRaisesRegex(ValueError, "identity changed"):
            self.e.configure(new)
        self.assertEqual(self.e.conf["projects"]["a"]["repo"], "group/repository")

    def test_operator_reroute_preserves_original_and_refuses_active_work(self):
        self.profiles()
        self.seed()
        rid = self.e.state.reserve(2, self.e.discover())
        self.e.state.finish(
            rid, "blocked", dict(depends_on=[9], reason="dependency", checkpoint="wait")
        )
        self.assertTrue(self.db.execute("select route from job_routes").fetchone())
        self.e.state.release_pin("a", 1, "operator changed the subscription profile")
        self.assertEqual(
            self.db.execute("select state from runs where id=?", (rid,)).fetchone()[0],
            "blocked",
        )
        self.trackers["a"].done.add(9)
        self.e.state.reserve(2, self.e.discover())
        with self.assertRaisesRegex(ValueError, "waiting or queued"):
            self.e.state.release_pin("a", 1, "busy")

    def test_accepted_subscription_route_cannot_become_a_billable_route(self):
        p = self.profiles()
        pinned = routes.select(self.conf, p, [], self.db)
        self.conf["auth_profiles"]["one"]["method"] = "api"
        with self.assertRaisesRegex(
            routes.Unavailable, "accepted worker route changed"
        ):
            routes.select(self.conf, p, [], self.db, pinned=pinned)
