"""Turn lifecycle: resume, deadlines, process custody, reports, wake, routing knobs."""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from halfwild import agents, tracker
from halfwild.engine import Engine, finish_reply, seen_hash
from halfwild.state import State


def fake_cli(script):
    return {"command": [sys.executable, "-c", script]}


def plain(kind, cfg, model, rid, request_file, **kw):
    """Run the fake CLI as-is, recording the resume argument it would get."""
    return cfg["command"] + (["--resume", kw["session"]] if kw.get("session") else [])


class TurnTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.run_dir = Path(self.tmp.name) / "run"
        self.work = Path(self.tmp.name) / "work"
        self.run_dir.mkdir()
        self.work.mkdir()

    def turn(self, script, **kw):
        with patch.object(agents, "invocation", plain):
            return agents.run_agent("codex", dict(fake_cli(script), **kw.pop("cfg", {})), "m", "rid",
                                    self.work, "do it", lambda: None, lambda: None, run_dir=self.run_dir, **kw)

    def test_codex_and_claude_resume_arguments(self):
        codex = agents.invocation("codex", {}, "m", "rid", "r", session="th-1", reasoning="medium")
        self.assertEqual(codex[:3], ["codex", "exec", "resume"])
        self.assertEqual(codex[-2:], ["th-1", "-"])
        self.assertIn('model_reasoning_effort="medium"', codex)
        claude = agents.invocation("claude", {}, "m", "rid", "r", session="s-1", reasoning="high")
        self.assertEqual(claude[claude.index("--resume") + 1], "s-1")
        self.assertEqual(claude[claude.index("--effort") + 1], "high")
        self.assertNotIn("--session-id", claude)
        self.assertIn("--conversation", agents.invocation("antigravity", {}, "m", "rid", "r", session="c"))
        self.assertIn("m#high", agents.invocation("opencode", {}, "m", "rid", "r", reasoning="high"))

    def test_unsupported_settings_are_refused(self):
        with self.assertRaisesRegex(ValueError, "reasoning level"):
            agents.check_settings("openclaw", "xhigh")
        with self.assertRaisesRegex(ValueError, "fast mode"):
            agents.check_settings("claude", None, True)
        agents.check_settings("codex", "xhigh", True)
        for level in ("low", "medium", "high", "xhigh", "max", "ultra", "persistent"):
            with self.subTest(codex_level=level):
                agents.check_settings("codex", level)
                fresh = agents.invocation("codex", {}, "m", "rid", "r", reasoning=level)
                resumed = agents.invocation("codex", {}, "m", "rid", "r", session="th-1", reasoning=level)
                expected = f'model_reasoning_effort="{level}"'
                self.assertIn(expected, fresh)
                self.assertEqual(fresh[fresh.index(expected) - 1], "-c")
                self.assertIn(expected, resumed)
                self.assertEqual(resumed[resumed.index(expected) - 1], "-c")
        for adapter in ("claude", "antigravity", "opencode", "openclaw"):
            for level in ("max", "ultra", "persistent"):
                with self.subTest(adapter=adapter, level=level):
                    with self.assertRaisesRegex(ValueError, "reasoning level"):
                        agents.check_settings(adapter, level)

    def test_session_id_is_captured_from_codex_events(self):
        script = ("import json; print(json.dumps({'type':'thread.started','thread_id':'th-9'}));"
                  "print(json.dumps({'item':{'type':'agent_message','text':'{\"status\":\"done\"}'}}))")
        turn = self.turn(script)
        self.assertEqual(turn["session"], "th-9")
        self.assertFalse(turn["resumed"])

    def test_unresumable_session_falls_back_to_a_fresh_turn(self):
        script = ("import json,sys\n"
                  "if '--resume' in sys.argv: print('no such session', file=sys.stderr); sys.exit(1)\n"
                  "print(json.dumps({'type':'thread.started','thread_id':'new'}))\n"
                  "print(json.dumps({'item':{'type':'agent_message','text':'{\"status\":\"done\"}'}}))")
        turn = self.turn(script, session="stale")
        self.assertEqual((turn["session"], turn["resumed"]), ("new", False))
        self.assertTrue((self.run_dir / "resume-failed.txt").exists())

    def test_long_cli_output_preserves_session_and_terminal_report(self):
        script = """
import json
print(json.dumps({'type': 'thread.started', 'thread_id': 'kept'}))
for i in range(50):
    print(json.dumps({'output': 'x' * 100000}))
print(json.dumps({'item': {'type': 'agent_message', 'text': json.dumps({'status': 'done'})}}))
"""
        turn = self.turn(script)
        self.assertEqual((turn["session"], turn["reply"]), ("kept", {"status": "done"}))

    def test_failed_resume_and_retry_share_warning_and_deadline(self):
        error = dict(accepted=False, code=1, timed_out=False, stderr="stale")
        ok = dict(accepted=True, code=0, timed_out=True, survivors=[], lines=[])
        with patch.object(agents, "launch", side_effect=[error, ok]) as launch, \
                patch.object(agents.time, "monotonic", side_effect=[100, 100, 130]):
            self.turn("", cfg={"timeout": 100, "warning": 20}, session="old")
        self.assertEqual([c.args[12:14] for c in launch.call_args_list], [(100, 80), (70, 50)])

    def test_report_file_wins_over_final_message(self):
        script = ("import json,os,pathlib\n"
                  "pathlib.Path(os.environ['HALFWILD_RUN_DIR'],'status.json').write_text(json.dumps({'status':'blocked','reason':'need prod'}))\n"
                  "print(json.dumps({'type':'thread.started','thread_id':'t'}))\n"
                  "print(json.dumps({'item':{'type':'agent_message','text':'{\"status\":\"done\"}'}}))")
        turn = self.turn(script, extra_env={"HALFWILD_RUN_DIR": str(self.run_dir)})
        self.assertEqual(turn["reply"], {"status": "blocked", "reason": "need prod"})

    def test_cli_error_after_acceptance_resumes_instead_of_uncertain(self):
        script = "import json,sys; print(json.dumps({'type':'thread.started','thread_id':'t'}), flush=True); sys.exit(3)"
        turn = self.turn(script)
        self.assertEqual(turn["reply"]["status"], "continue")
        self.assertIn("exit 3", turn["reply"]["checkpoint"])

    def test_cli_error_before_acceptance_is_not_started(self):
        with self.assertRaises(agents.NotStarted):
            self.turn("import sys; sys.exit(2)")

    def test_deadline_warning_file_then_stop(self):
        script = ("import json,os,time,pathlib; print(json.dumps({'type':'thread.started','thread_id':'t'}), flush=True)\n"
                  "time.sleep(30)")
        turn = self.turn(script, cfg={"timeout": 2})
        self.assertTrue(turn["timed_out"])
        self.assertTrue((self.run_dir / "stop-requested").exists())
        self.assertEqual(turn["reply"]["status"], "continue")

    def test_detached_daemon_is_found_and_stopped(self):
        marker = Path(self.tmp.name) / "daemon.pid"
        script = (
            "import json,os,sys,time\n"
            "if os.fork() == 0:\n"
            "    os.setsid()\n"
            "    if os.fork() == 0:\n"
            f"        open({str(marker)!r},'w').write(str(os.getpid())); time.sleep(120)\n"
            "    os._exit(0)\n"
            "time.sleep(0.5)\n"
            "print(json.dumps({'type':'thread.started','thread_id':'t'}))\n"
            "print(json.dumps({'item':{'type':'agent_message','text':'{\"status\":\"done\"}'}}))"
        )
        turn = self.turn(script, cfg={"grace": 0})
        pid = int(marker.read_text())
        self.assertIn(pid, turn["survivors"])
        self.assertFalse(Path(f"/proc/{pid}").exists() and "Z" not in Path(f"/proc/{pid}/stat").read_text().split()[2])

    def test_report_command_writes_status(self):
        env = dict(os.environ, HALFWILD_RUN_DIR=str(self.run_dir))
        root = Path(__file__).resolve().parents[1]
        env["PYTHONPATH"] = str(root)
        subprocess.run([sys.executable, "-m", "halfwild", "report", "--status", "continue",
                        "--checkpoint", "tests pass"], env=env, check=True, capture_output=True)
        self.assertEqual(json.loads((self.run_dir / "status.json").read_text()),
                         {"status": "continue", "checkpoint": "tests pass"})
        subprocess.run([sys.executable, "-m", "halfwild", "report", "--consult", "why?", "--tried", "a",
                        "--observed", "b", "--follow-up"], env=env, check=True, capture_output=True)
        self.assertTrue(json.loads((self.run_dir / "status.json").read_text())["consult"]["follow_up"])
        bare = subprocess.run([sys.executable, "-m", "halfwild", "report", "--status", "done"],
                              env={k: v for k, v in env.items() if k != "HALFWILD_RUN_DIR"}, capture_output=True)
        self.assertEqual(bare.returncode, 2)

    def test_token_is_removed_from_agent_environment(self):
        with patch.dict(os.environ, {"SECRET_TOKEN": "x", "KEEP": "y"}):
            env = agents.environment({}, strip=["SECRET_TOKEN"], extra={"HALFWILD_RUN": "r"})
        self.assertNotIn("SECRET_TOKEN", env)
        self.assertEqual((env["KEEP"], env["HALFWILD_RUN"]), ("y", "r"))


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.conf = dict(
            projects={"p": dict(repo="o/r", tracker="gitlab", enabled_profiles=["astra", "luna"],
                                default_profile="astra", consultants=["luna"])},
            profiles={"astra": dict(adapter="codex", model="astra", auth="a", reasoning="medium"),
                      "luna": dict(adapter="codex", model="luna", auth="a")},
            auth_profiles={"a": {"profile": "/nonexistent"}},
            agents={"codex": {}},
        )
        self.e = Engine(self.conf, self.root)
        self.addCleanup(lambda: self.e.state.db.close())
        self.tracker = Mock()
        self.tracker.closed.return_value = False
        self.tracker.activity.return_value = False
        self.issues = [dict(number=1, title="t", body="b", labels=[], updated_at=100.0)]
        self.tracker.issues.side_effect = lambda: iter(self.issues)
        p = patch("halfwild.engine.Tracker", return_value=self.tracker)
        p.start()
        self.addCleanup(p.stop)

    def job(self):
        return self.e.state.db.execute("select * from jobs").fetchone()

    def spec(self):
        return json.loads(self.job()["spec"])

    def run_turn(self, reply):
        rid = self.e.state.reserve(2, self.e.discover())
        self.assertIsNotNone(rid)
        finish_reply(self.e.state, rid, {"spec": self.spec(), "project": {}}, reply)
        return rid

    def test_reasoning_precedence_label_then_profile(self):
        self.e.discover()
        self.assertEqual(self.spec()["reasoning"], "medium")
        self.issues[0]["labels"] = ["reasoning:high", "fast:on"]
        self.e.discover()
        self.assertEqual((self.spec()["reasoning"], self.spec()["fast"]), ("high", True))
        for level in ("max", "ultra", "persistent"):
            self.issues[0]["labels"] = [f"reasoning:{level}"]
            self.assertEqual(self.e.discover(), {("p", 1)})
            self.assertEqual(self.spec()["reasoning"], level)
        self.issues[0]["labels"] = ["reasoning:extreme"]
        self.assertEqual(self.e.discover(), set())
        self.assertIn("does not support reasoning level", self.job()["reason"])
        # Non-codex profile rejects codex-only reasoning labels during discovery.
        self.conf["profiles"]["claude_p"] = dict(adapter="claude", model="c", auth="a")
        self.conf["agents"]["claude"] = {}
        self.conf["projects"]["p"]["enabled_profiles"].append("claude_p")
        self.e.configure(self.conf)
        for level in ("max", "ultra", "persistent"):
            self.issues[0]["labels"] = ["profile:claude_p", f"reasoning:{level}"]
            self.assertEqual(self.e.discover(), set())
            self.assertIn("does not support reasoning level", self.job()["reason"])

    def test_comment_wakes_held_issue_once_and_hold_label_wins(self):
        self.run_turn({"status": "blocked", "reason": "which region?"})
        self.assertEqual(self.job()["phase"], "held")
        self.assertEqual(self.e.discover(), set())
        self.tracker.activity.assert_not_called()  # issue not updated since the turn
        self.issues[0]["updated_at"] = time.time() + 5
        self.issues[0]["labels"] = ["halfwild:blocked"]
        self.e.discover()
        self.assertEqual(self.job()["phase"], "held")
        self.issues[0]["labels"] = []
        self.tracker.activity.return_value = True
        self.assertEqual(self.e.discover(), {("p", 1)})
        self.assertTrue(self.spec()["woken"])
        self.e.state.reserve(2, {("p", 1)})
        self.assertFalse(self.spec()["woken"])

    def test_description_edit_wakes_handed_off_issue(self):
        self.run_turn({"status": "done"})
        self.assertEqual(self.job()["phase"], "handed_off")
        self.issues[0]["body"] = "b, and also update the docs"
        self.issues[0]["updated_at"] = time.time() + 5
        self.assertEqual(self.e.discover(), {("p", 1)})

    def test_profile_label_change_on_idle_issue_reroutes_fresh(self):
        self.run_turn({"status": "continue", "checkpoint": "x"})
        self.e.state.save_session("p", 1, "worker", self.spec()["routing"]["key"], "th")
        self.issues[0]["labels"] = ["profile:luna"]
        self.e.discover()
        self.assertEqual(self.spec()["routing"]["route"], "luna")
        self.assertIsNone(self.e.state.session("p", 1, "worker", self.spec()["routing"]["key"]))

    def test_follow_up_consultation_stays_in_its_round(self):
        rid = self.e.state.reserve(2, self.e.discover())
        q = dict(question="why?", tried="a", observed="b")
        finish_reply(self.e.state, rid, {"spec": self.spec(), "project": {}}, {"consult": q})
        rid = self.e.state.reserve(2, self.e.discover())
        finish_reply(self.e.state, rid, {"spec": self.spec(), "project": {}}, {"advice": "try c"})
        rid = self.e.state.reserve(2, self.e.discover())
        finish_reply(self.e.state, rid, {"spec": self.spec(), "project": {}}, {"consult": dict(q, follow_up=True)})
        rounds = [r[0] for r in self.e.state.db.execute("select round from consultations order by level")]
        self.assertEqual(rounds, [1, 1])
        self.e.discover()
        self.assertEqual((self.spec()["role"], self.spec()["round"]), ("consultant", 1))

    def test_pause_blocks_admission(self):
        self.e.state.pause("p", "maintenance")
        with patch.object(self.e, "start") as start:
            self.e.tick()
        start.assert_not_called()
        self.e.state.resume("p")
        with patch.object(self.e, "start") as start:
            self.e.tick()
        start.assert_called_once()

    def test_notifications_are_sent_once(self):
        sent = []
        self.e.conf["notify"] = ["notify"]
        self.run_turn({"status": "blocked", "reason": "need a decision"})
        with patch.object(self.e, "send", side_effect=lambda payload: sent.append(payload) or True):
            self.e.notify_pending()
            self.e.notify_pending()
        self.assertEqual(len(sent), 1)
        self.assertEqual((sent[0]["event"], sent[0]["issue"]), ("held", 1))

    def test_done_workspace_is_removed_after_retention(self):
        work = self.e.workspace("p", 1)
        work.mkdir(parents=True)
        self.run_turn({"status": "done"})
        self.issues.clear()
        self.tracker.closed.return_value = True
        self.e.discover()
        self.assertEqual(self.job()["phase"], "done")
        self.e.clean_workspaces()
        self.assertTrue(work.exists())
        self.e.state.db.execute("update jobs set closed_at=?", (time.time() - 8 * 86400,))
        self.e.clean_workspaces()
        self.assertFalse(work.exists())

    def test_issue_closed_by_the_agent_during_its_turn_is_done(self):
        rid = self.e.state.reserve(2, self.e.discover())
        self.issues.clear()
        self.tracker.closed.return_value = True
        self.e.discover()
        self.assertEqual(self.job()["phase"], "draining")
        finish_reply(self.e.state, rid, {"spec": self.spec(), "project": {}}, {"status": "done"})
        self.assertEqual(self.job()["phase"], "cancelled")
        self.e.discover()
        self.assertEqual(tuple(self.job()[k] for k in ("phase", "reason")), ("done", "closed on the tracker"))

    def test_label_removed_while_running_stays_cancelled_and_is_checked_once(self):
        rid = self.e.state.reserve(2, self.e.discover())
        self.issues.clear()
        self.e.discover()
        finish_reply(self.e.state, rid, {"spec": self.spec(), "project": {}}, {"status": "continue"})
        self.e.discover()
        self.e.discover()
        self.assertEqual(self.job()["phase"], "cancelled")
        self.assertEqual(self.tracker.closed.call_count, 1)

    def test_new_settings_are_validated(self):
        for bad in ({"max_consultations": 0}, {"workspace_retention_days": -1}, {"share_token": "yes"}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                Engine({"projects": {"p": dict(repo="o/x", **bad)}}, self.root / "other")
        with self.assertRaisesRegex(ValueError, "reasoning must be one of"):
            Engine({"profiles": {"x": {"reasoning": "extreme"}}}, self.root / "other2")
        for level in ("max", "ultra", "persistent"):
            with self.subTest(codex_config=level):
                Engine({"profiles": {"x": {"adapter": "codex", "reasoning": level}}}, self.root / f"ok_p_{level}").state.db.close()
                Engine({"agents": {"codex": {"reasoning": level}}}, self.root / f"ok_a_{level}").state.db.close()
            for adapter in ("claude", "antigravity", "opencode", "openclaw"):
                with self.subTest(rejected_adapter=adapter, level=level):
                    with self.assertRaisesRegex(ValueError, "reasoning must be one of"):
                        Engine({"profiles": {"x": {"adapter": adapter, "reasoning": level}}}, self.root / f"bad_p_{adapter}_{level}")
                    with self.assertRaisesRegex(ValueError, "reasoning must be one of"):
                        Engine({"agents": {adapter: {"reasoning": level}}}, self.root / f"bad_a_{adapter}_{level}")

    def test_instructions_setting_is_validated_without_reading_the_file(self):
        for bad in ("", "repo:", "repo:/abs/x.md", "repo:../x.md", "repo:docs/../../x.md"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                Engine({"projects": {"p": dict(repo="o/x", instructions=bad)}}, self.root / "bad")
        for good in ("/does/not/exist.md", "repo:docs/DIRECTION.md", "repo:AGENTS.md"):
            with self.subTest(good=good):
                Engine({"projects": {"p": dict(repo="o/x", instructions=good)}}, self.root / "good").state.db.close()

    def test_priority_accepts_both_label_forms_and_lowest_number_wins(self):
        from halfwild.engine import priority

        self.assertEqual(priority([]), 3)
        self.assertEqual(priority(["priority:1"]), 1)
        self.assertEqual(priority(["priority::1"]), 1)
        self.assertEqual(priority(["priority::4", "priority:2"]), 2)
        self.assertEqual(priority(["priority:4", "priority::2"]), 2)
        self.assertEqual(priority(["priority::high", "priority:", "priority:::1", "other::1"]), 3)
        self.issues[0]["labels"] = ["priority::0"]
        self.e.discover()
        self.assertEqual(self.spec()["priority"], 0)


class WorkspaceTests(unittest.TestCase):
    def test_existing_clone_is_reused_and_damaged_one_set_aside(self):
        from halfwild import gitops

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "p" / "1"
            gitops.git(None, "init", "-q", str(work))
            (work / "draft.txt").write_text("uncommitted")
            self.assertEqual(gitops.prepare(work, None, "main", "halfwild/1"), "reused")
            self.assertEqual((work / "draft.txt").read_text(), "uncommitted")
            broken = Path(tmp) / "p" / "2"
            broken.mkdir()
            (broken / "junk").write_text("x")
            calls = []
            with patch.object(gitops, "git", side_effect=lambda *a, **k: calls.append(a) or ""):
                gitops.prepare(broken, Mock(host="h", repo="o/r"), "main", "halfwild/2")
            self.assertTrue(list(Path(tmp, "p").glob("2.damaged-*")))
            self.assertEqual(calls[0][1], "clone")


class AdoptTests(unittest.TestCase):
    def test_linked_git_worktree_is_adopted(self):
        from halfwild import gitops

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            gitops.git(None, "init", "-q", "-b", "main", str(repo))
            gitops.git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "seed")
            tree = Path(tmp) / "tree"
            gitops.git(repo, "worktree", "add", "-q", "-b", "old/7", str(tree))
            (tree / "evidence.json").write_text("{}")
            link = Path(tmp) / "workspaces" / "p" / "7"
            link.parent.mkdir(parents=True)
            link.symlink_to(tree)
            self.assertEqual(gitops.prepare(link, None, "main", "halfwild/7"), "reused")
            self.assertTrue((link / "evidence.json").exists())
            broken = Path(tmp) / "workspaces" / "p" / "8"
            broken.symlink_to(Path(tmp) / "missing")
            with self.assertRaisesRegex(RuntimeError, "does not lead to a usable repository"):
                gitops.prepare(broken, None, "main", "halfwild/8")


class TokenAndMigrationTests(unittest.TestCase):
    def test_token_command_is_cached(self):
        tracker.TOKENS.clear()
        cmd = [sys.executable, "-c", "print('tok')"]
        with patch("halfwild.tracker.subprocess.run", wraps=subprocess.run) as run:
            self.assertEqual(tracker.token({"token_command": cmd}), "tok")
            self.assertEqual(tracker.token({"token_command": cmd}), "tok")
        self.assertEqual(run.call_count, 1)
        with self.assertRaisesRegex(ValueError, "token_command failed"):
            tracker.token({"token_command": [sys.executable, "-c", "raise SystemExit(1)"]})

    def test_schema_migration_takes_a_backup(self):
        with tempfile.TemporaryDirectory() as d:
            old = sqlite3.connect(Path(d) / "halfwild.sqlite")
            old.execute("create table jobs(project TEXT, issue INTEGER, phase TEXT, reason TEXT, spec TEXT,"
                        " waits TEXT DEFAULT '[]', run TEXT, checkpoint TEXT DEFAULT '', PRIMARY KEY(project,issue))")
            old.commit()
            old.close()
            State(d).db.close()
            self.assertEqual(len(list(Path(d).glob("halfwild.sqlite.bak-v0-*"))), 1)
            State(d).db.close()
            self.assertEqual(len(list(Path(d).glob("halfwild.sqlite.bak-*"))), 1)

    def test_seen_hash_tracks_title_and_body(self):
        self.assertNotEqual(seen_hash({"title": "a", "body": "b"}), seen_hash({"title": "a", "body": "c"}))


if __name__ == "__main__":
    unittest.main()
