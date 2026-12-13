"""Early fallback: a route whose subscription allowance is under a threshold is skipped like a held one."""

import json
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from halfwild import routes, usage
from halfwild.__main__ import table
from halfwild.engine import Engine, finish_reply
from halfwild.state import State


def write_codex_log(home, used_5h, used_weekly, at=None, resets_5h=None, resets_weekly=None, name="rollout-a.jsonl"):
    """A Codex session log line with the account's rate limits, as Codex CLI writes it on each turn."""
    at = time.time() if at is None else at
    day = Path(home, "sessions/2026/12/13")
    day.mkdir(parents=True, exist_ok=True)
    limits = {
        "limit_id": "codex",
        "primary": {"used_percent": used_5h, "window_minutes": 300, "resets_at": resets_5h or at + 3600},
        "secondary": {"used_percent": used_weekly, "window_minutes": 10080, "resets_at": resets_weekly or at + 5 * 86400},
        "plan_type": "plus",
    }
    stamp = datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    lines = [
        {"timestamp": stamp, "type": "event_msg", "payload": {"type": "token_count", "rate_limits": {"limit_id": "premium", "primary": None, "secondary": None}}},
        {"timestamp": stamp, "type": "event_msg", "payload": {"type": "token_count", "rate_limits": limits}},
    ]
    with open(day / name, "a") as f:
        for line in lines:
            f.write(json.dumps(line) + "\n")


def config(home, enabled=None, **usage_settings):
    settings = dict(source="codex", label="ChatGPT", homes=[str(home)])
    settings.update(usage_settings)
    return dict(
        projects={"p": dict(repo="o/r", tracker="gitlab", default_profile="astra", max_turns=10,
                            consultants=["astra-consultant"],
                            enabled_profiles=enabled or ["astra", "astra-consultant", "opus", "opus-consultant", "sol"])},
        profiles={
            "astra": dict(adapter="codex", model="astra", auth="chatgpt", fallbacks=["opus"],
                          min_remaining_percent=15, min_remaining_percent_short=10),
            "astra-consultant": dict(adapter="codex", model="astra", auth="chatgpt", fallbacks=["opus-consultant"],
                                     min_remaining_percent=15, min_remaining_percent_short=10),
            "sol": dict(adapter="codex", model="sol", auth="chatgpt"),
            "opus": dict(adapter="claude", model="opus", auth="max"),
            "opus-consultant": dict(adapter="claude", model="opus", auth="max"),
        },
        auth_profiles={"chatgpt": {"profile": "/tmp", "usage": settings}, "max": {"profile": "/tmp"}},
        agents={"codex": {}, "claude": {}},
    )


class Selection(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name, "codex")
        self.state = State(Path(tmp.name, "state"))
        self.addCleanup(self.state.db.close)
        self.logs = []
        self.monitor = usage.Monitor(log=self.logs.append)

    def select(self, conf, labels=(), **kw):
        return routes.select(conf, conf["projects"]["p"], list(labels), self.state.db, usage=self.monitor, **kw)

    def test_below_weekly_threshold_falls_back(self):
        write_codex_log(self.home, 0, 92)
        route = self.select(config(self.home))
        self.assertEqual((route["route"], route["primary"]), ("opus", "astra"))
        self.assertEqual(route["note"], "fallback: astra: ChatGPT weekly allowance 8% left (< 15%)")
        self.assertEqual(self.logs, ["usage chatgpt: ChatGPT weekly allowance 8% left (< 15%); its routes fall back"])

    def test_below_short_window_threshold_falls_back(self):
        write_codex_log(self.home, 95, 10)
        route = self.select(config(self.home))
        self.assertEqual(route["route"], "opus")
        self.assertIn("ChatGPT 5h allowance 5% left (< 10%)", route["note"])

    def test_above_threshold_keeps_the_primary(self):
        write_codex_log(self.home, 85, 80)  # 15% and 20% left: not under 10% / 15%
        route = self.select(config(self.home))
        self.assertEqual(route["route"], "astra")
        self.assertNotIn("note", route)

    def test_window_reset_since_the_reading_counts_as_unused(self):
        now = time.time()
        write_codex_log(self.home, 99, 99, at=now - 600, resets_5h=now - 60, resets_weekly=now - 30)
        self.assertEqual(self.select(config(self.home))["route"], "astra")

    def test_missing_reading_never_blocks(self):
        route = self.select(config(self.home))
        self.assertEqual(route["route"], "astra")
        self.select(config(self.home))
        self.assertEqual(len(self.logs), 1)  # logged once
        self.assertIn("no Codex rate_limits record found; its routes are not held back", self.logs[0])

    def test_stale_reading_never_blocks(self):
        write_codex_log(self.home, 100, 100, at=time.time() - 7 * 3600)
        self.assertEqual(self.select(config(self.home))["route"], "astra")
        self.assertIn("h old (limit 6 h)", self.logs[0])
        # A longer max_age_hours accepts the same reading.
        self.monitor.cache.clear()
        self.assertEqual(self.select(config(self.home, max_age_hours=12))["route"], "opus")

    def test_unreadable_command_never_blocks(self):
        conf = config(self.home, source="command", command=[sys.executable, "-c", "print('not json')"])
        self.assertEqual(self.select(conf)["route"], "astra")
        self.assertIn("JSONDecodeError", self.logs[0])

    def test_recovers_to_the_primary_when_usage_returns(self):
        clock = [time.time()]
        self.monitor.clock = lambda: clock[0]
        write_codex_log(self.home, 0, 90, at=clock[0])
        self.assertEqual(self.select(config(self.home))["route"], "opus")
        write_codex_log(self.home, 0, 0, at=clock[0] + 120, name="rollout-b.jsonl")
        clock[0] += 30  # cached for refresh_seconds (60 for codex)
        self.assertEqual(self.select(config(self.home))["route"], "opus")
        clock[0] += 120
        self.assertEqual(self.select(config(self.home))["route"], "astra")
        self.assertEqual(self.logs[-1], "usage chatgpt: ChatGPT allowance above its thresholds")

    def test_all_routes_low_waits_with_reasons(self):
        write_codex_log(self.home, 0, 95)
        conf = config(self.home)
        conf["profiles"]["opus"] = dict(adapter="codex", model="sol", auth="chatgpt", min_remaining_percent=15)
        with self.assertRaises(routes.Unavailable) as caught:
            self.select(conf)
        self.assertEqual(
            str(caught.exception),
            "waiting for route: astra: ChatGPT weekly allowance 5% left (< 15%), opus: ChatGPT weekly allowance 5% left (< 15%)",
        )

    def test_low_route_and_held_fallback_wait_with_both_reasons(self):
        write_codex_log(self.home, 0, 95)
        conf = config(self.home)
        route, _ = routes.definition(conf, "opus")
        self.state.db.execute("insert into route_holds values(?,?,?)", (route["auth_key"], "provider usage limit", time.time() + 600))
        with self.assertRaises(routes.Unavailable) as caught:
            self.select(conf)
        self.assertIn("astra: ChatGPT weekly allowance 5% left (< 15%), opus: provider usage limit until", str(caught.exception))

    def test_consultant_falls_back_to_its_own_fallback(self):
        write_codex_log(self.home, 0, 92)
        route = self.select(config(self.home), consultant="astra-consultant")
        self.assertEqual(route["route"], "opus-consultant")

    def test_fallback_must_be_enabled_for_the_project(self):
        write_codex_log(self.home, 0, 92)
        with self.assertRaises(routes.Unavailable) as caught:
            self.select(config(self.home, enabled=None) | {"projects": {"p": dict(
                repo="o/r", tracker="gitlab", default_profile="astra", enabled_profiles=["astra"])}})
        self.assertEqual(str(caught.exception), "waiting for route: astra: ChatGPT weekly allowance 8% left (< 15%)")

    def test_profiles_without_thresholds_are_unaffected(self):
        write_codex_log(self.home, 100, 100)
        self.assertEqual(self.select(config(self.home), ["profile:sol"])["route"], "sol")

    def test_off_by_default_reads_nothing(self):
        conf = config(self.home)
        for p in conf["profiles"].values():
            p.pop("min_remaining_percent", None)
            p.pop("min_remaining_percent_short", None)
        with patch.object(usage, "codex_reading") as reader:
            self.assertEqual(self.select(conf)["route"], "astra")
        reader.assert_not_called()

    def test_auth_level_thresholds_and_profile_override(self):
        write_codex_log(self.home, 0, 88)  # 12% left
        conf = config(self.home, min_remaining_percent=5)
        for p in conf["profiles"].values():
            p.pop("min_remaining_percent", None)
            p.pop("min_remaining_percent_short", None)
        self.assertEqual(self.select(conf)["route"], "astra")
        self.assertEqual(self.select(conf, ["profile:sol"])["route"], "sol")
        conf["auth_profiles"]["chatgpt"]["usage"]["min_remaining_percent"] = 20
        self.monitor.cache.clear()
        self.assertEqual(self.select(conf)["route"], "opus")
        conf["profiles"]["astra"]["min_remaining_percent"] = 0  # a profile can opt out
        self.assertEqual(self.select(conf)["route"], "astra")

    def test_pinned_conversation_is_not_checked(self):
        write_codex_log(self.home, 0, 99)
        conf = config(self.home)
        pinned, _ = routes.definition(conf, "astra")
        route = self.select(conf, pinned=dict(pinned, primary="astra", legacy=False))
        self.assertEqual(route["route"], "astra")

    def test_command_source(self):
        doc = {"windows": [{"window": "weekly", "remaining_percent": 9}, {"window": "5h", "used_percent": 20}]}
        conf = config(self.home, source="command", command=[sys.executable, "-c", f"print({json.dumps(json.dumps(doc))})"])
        route = self.select(conf)
        self.assertEqual(route["note"], "fallback: astra: ChatGPT weekly allowance 9% left (< 15%)")

    def test_what_if_assumption(self):
        write_codex_log(self.home, 0, 0)
        self.monitor.assume = {("chatgpt", "weekly"): 3}
        self.assertEqual(self.select(config(self.home))["route"], "opus")


class Validation(unittest.TestCase):
    def test_bad_settings_are_rejected(self):
        home = Path("/nonexistent")
        for bad in (
            dict(source="grafana"),
            dict(source="command"),
            dict(source="codex", min_remaining_percent=150),
            dict(source="codex", max_age_hours=0),
            dict(source="codex", homes="~/.codex"),
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                conf = config(home)
                conf["auth_profiles"]["chatgpt"]["usage"] = bad
                usage.validate(conf)
        conf = config(home)
        conf["profiles"]["astra"]["min_remaining_percent"] = True
        with self.assertRaises(ValueError):
            usage.validate(conf)
        usage.validate(config(home))


class Scheduling(unittest.TestCase):
    """Through the engine: new work, a pinned conversation and the status note."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name, "codex")
        self.conf = config(self.home)
        self.e = Engine(self.conf, Path(tmp.name, "state"))
        self.addCleanup(lambda: self.e.state.db.close())
        self.db = self.e.state.db
        tracker = Mock()
        tracker.closed.return_value = False
        tracker.activity.return_value = False
        tracker.issues.side_effect = lambda: iter([dict(number=1, title="t", body="b", labels=[], updated_at=1.0)])
        p = patch("halfwild.engine.Tracker", return_value=tracker)
        p.start()
        self.addCleanup(p.stop)

    def reserve(self):
        return self.e.state.reserve(2, self.e.discover())

    def model(self, rid):
        return self.db.execute("select model from runs where id=?", (rid,)).fetchone()[0]

    def route_of(self, rid):
        return self.db.execute("select json_extract(route,'$.route') from assignments where run=?", (rid,)).fetchone()[0]

    def finish(self, rid):
        spec = json.loads(self.db.execute("select spec from jobs").fetchone()["spec"])
        finish_reply(self.e.state, rid, {"spec": spec, "project": {"max_turns": 10}}, {"status": "continue", "checkpoint": "more"})

    def low(self, used_5h, used_weekly, name):
        write_codex_log(self.home, used_5h, used_weekly, name=name)
        self.e.usage.cache.clear()

    def test_new_issue_starts_on_the_fallback_with_a_status_note(self):
        self.low(0, 92, "a.jsonl")
        rid = self.reserve()
        self.assertEqual(self.route_of(rid), "opus")
        row = dict(self.db.execute("select project,issue,phase,reason,json_extract(spec,'$.route_note') as route_note from jobs").fetchone())
        self.assertEqual(row["route_note"], "fallback: astra: ChatGPT weekly allowance 8% left (< 15%)")
        self.assertIn("fallback: astra: ChatGPT weekly", table([row]))

    def test_pinned_issue_moves_at_its_next_turn_when_weekly_is_low(self):
        self.low(0, 50, "a.jsonl")
        rid = self.reserve()
        self.assertEqual(self.route_of(rid), "astra")
        self.finish(rid)
        self.db.execute("insert or replace into agent_sessions(project,issue,role,session) values('p',1,'worker','sess')")
        self.low(0, 90, "b.jsonl")
        rid = self.reserve()
        self.assertEqual(self.route_of(rid), "opus")
        events = [r[0] for r in self.db.execute("select event from events")]
        self.assertIn("p#1 rerouted from astra to opus: ChatGPT weekly allowance 10% left (< 15%)", events)
        self.assertIsNone(self.db.execute("select 1 from agent_sessions where project='p' and issue=1").fetchone())

    def test_pinned_issue_keeps_its_conversation_through_a_short_window_dip(self):
        self.low(0, 50, "a.jsonl")
        rid = self.reserve()
        self.finish(rid)
        self.low(95, 50, "b.jsonl")
        rid = self.reserve()
        self.assertEqual(self.route_of(rid), "astra")

    def test_pinned_issue_stays_when_every_route_is_low(self):
        self.conf["profiles"]["opus"] = dict(adapter="codex", model="sol", auth="chatgpt", min_remaining_percent=15)
        self.e.configure(self.conf)
        self.low(0, 50, "a.jsonl")
        rid = self.reserve()
        self.finish(rid)
        self.low(0, 95, "b.jsonl")
        rid = self.reserve()
        self.assertEqual(self.route_of(rid), "astra")  # nothing better: keep going until the provider says stop


if __name__ == "__main__":
    unittest.main()


class Commands(unittest.TestCase):
    def test_usage_command_shows_readings_and_what_if_routes(self):
        import contextlib
        import io

        from halfwild.__main__ import check_usage, usage_report

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp, "codex")
            write_codex_log(home, 3, 31)
            conf = config(home)
            state = State(Path(tmp, "state"))
            self.addCleanup(state.db.close)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                usage_report(conf, state, "p", ["chatgpt:weekly=8"])
                check_usage(conf, lambda ok, label, detail="": print(ok, label, detail))
            text = out.getvalue()
            self.assertIn("weekly 8% left", text)
            self.assertIn("astra              -> opus  (fallback: astra: ChatGPT weekly allowance 8% left (< 15%))", text)
            self.assertIn("sol                -> sol", text)
            self.assertIn("ok    usage chatgpt: codex session logs, read 0 min ago: 5h 97% left", text)
            with self.assertRaises(SystemExit):
                usage_report(conf, state, "p", ["weekly=8"])
