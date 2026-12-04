"""Adapter contracts that need no CLI or model.

Antigravity event shapes are copied from Antigravity CLI 1.5.20 and 1.5.24 stream-json output.
"""

import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from halfwild import agents
from halfwild.routes import Rejected

INIT = json.dumps(
    {
        "event": "init",
        "conversation_id": "c1",
        "init": {"cwd": "/work", "tools": ["view_file"], "permission_mode": "request-review"},
    }
)
STEP = json.dumps(
    {
        "event": "step_update",
        "step_update": {"conversation_id": "c1", "step_index": 0, "state": "DONE", "step_type": "user_input"},
    }
)


def result(status, response="", error=None):
    body = {"conversation_id": "c1", "status": status, "response": response, "num_turns": 1}
    if error:
        body["error"] = error
    return json.dumps({"event": "result", "result": body})


class AntigravityAdapter(unittest.TestCase):
    def test_invocation_points_the_prompt_at_the_request_file(self):
        argv = agents.invocation(
            "antigravity", {"command": ["/opt/bin/agy"], "args": ["--dangerously-skip-permissions"]},
            "gemini-4-neon-high", "rid", "/run/request.txt",
        )
        self.assertEqual(argv[0], "/opt/bin/agy")
        self.assertEqual(argv[-2], "-p")
        self.assertIn("/run/request.txt", argv[-1])
        self.assertNotIn("-", argv[1:])  # "-p -" made agy answer a literal "-"
        self.assertIn("--disable-slash-commands", argv)
        self.assertLess(argv.index("--dangerously-skip-permissions"), argv.index("-p"))
        self.assertEqual(argv[argv.index("--model") + 1], "gemini-4-neon-high")
        self.assertEqual(argv[argv.index("--output-format") + 1], "stream-json")
        self.assertNotIn("antigravity", agents.STDIN_ADAPTERS)

    def test_reported_model_comes_from_the_init_event(self):
        init = json.dumps({"event": "init", "conversation_id": "c1", "init": {"model": "gemini-4-neon-high"}})
        self.assertEqual(agents.observed_models("antigravity", [init]), ["gemini-4-neon-high"])

    def test_default_command(self):
        self.assertEqual(agents.invocation("antigravity", {}, "m", "rid", "r")[0], "antigravity")

    def test_init_event_acknowledges_acceptance(self):
        self.assertTrue(agents.acknowledged(json.loads(INIT)))
        self.assertTrue(agents.acknowledged(json.loads(STEP)))
        self.assertTrue(agents.acknowledged({"type": "thread.started"}))
        self.assertFalse(agents.acknowledged({"event": "result"}))
        self.assertFalse(agents.acknowledged(["init"]))

    def test_successful_result_is_decoded(self):
        lines = [INIT, STEP, result("SUCCESS", '{"edits":[]}')]
        self.assertEqual(agents.decode("antigravity", lines), '{"edits":[]}')
        agents.route_error(lines)

    def test_location_rejection_holds_the_login_not_the_issue(self):
        lines = [
            INIT,
            result("ERROR", error="FAILED_PRECONDITION (code 400): User location is not supported for the API use."),
        ]
        with self.assertRaises(Rejected) as caught:
            agents.route_error(lines)
        self.assertTrue(caught.exception.account_limit)
        self.assertIn("location", str(caught.exception))

    def test_error_result_without_classification_is_not_a_reply(self):
        lines = [INIT, result("ERROR", error="something unexpected")]
        agents.route_error(lines)  # Unclassified errors stay with the original run.
        with self.assertRaises(agents.InvalidReply):
            agents.decode("antigravity", lines)


class DecodeRobustness(unittest.TestCase):
    def test_missing_final_message_is_an_invalid_reply_for_every_adapter(self):
        for kind in ("codex", "claude", "opencode", "openclaw", "antigravity"):
            with self.subTest(kind=kind), self.assertRaises(agents.InvalidReply):
                agents.decode(kind, ['{"type":"noise"}'])

    def test_unknown_adapter_is_rejected(self):
        with self.assertRaises(ValueError):
            agents.decode("unknown", [])


class ReplyParsing(unittest.TestCase):
    def test_plain_and_fenced_objects(self):
        self.assertEqual(agents.parse_reply('{"status":"done"}'), {"status": "done"})
        self.assertEqual(agents.parse_reply('```json\n{"status":"done"}\n```'), {"status": "done"})

    def test_status_after_prose_is_recovered(self):
        text = 'Pushed the fix and opened !12.\n{"status":"done"}'
        self.assertEqual(agents.parse_reply(text), {"status": "done"})

    def test_last_status_object_wins_and_unrelated_braces_are_ignored(self):
        text = 'I tried {curly} notes and {"status":"continue"} earlier. {"depends_on":[3],"reason":"needs #3"}'
        self.assertEqual(agents.parse_reply(text)["depends_on"], [3])

    def test_missing_status_is_invalid(self):
        for text in ("no json here", '{"unrelated": true} trailing words'):
            with self.subTest(text=text), self.assertRaises(agents.InvalidReply):
                agents.parse_reply(text)


class Assignment(unittest.TestCase):
    JOB = dict(number=7, title="Rotate the API key", description="Rotate it in Cloudflare.", repo="team/app",
               base="main", branch="halfwild/7")

    def test_prompt_hands_over_the_issue_without_restricting_it(self):
        text = agents.prompt(dict(self.JOB, checkpoint="halfway", closed_dependencies=[3]))
        for expected in ("#7", "team/app", "halfwild/7", "Rotate it in Cloudflare.", "halfway", "#3",
                         '--status done', "does not inspect, test or publish"):
            self.assertIn(expected, text)
        self.assertNotIn("--consult", text)
        self.assertIn("--consult", agents.prompt(dict(self.JOB, ladder=["expert"])))

    def test_absolute_instructions_path_is_named_as_is(self):
        text = agents.prompt(dict(self.JOB, instructions="/srv/team/agents.md"))
        self.assertIn("Before starting, read the project instructions: /srv/team/agents.md", text)

    def test_repo_instructions_point_into_the_checkout(self):
        text = agents.prompt(dict(self.JOB, instructions="repo:docs/DIRECTION.md"))
        self.assertIn(
            "Before starting, read the project instructions in your repository checkout: docs/DIRECTION.md", text
        )
        self.assertNotIn("repo:", text)
        self.assertNotIn("project instructions", agents.prompt(self.JOB))

    def test_repo_instructions_must_be_a_plain_relative_path(self):
        self.assertIsNone(agents.repo_instructions("/abs/agents.md"))
        self.assertEqual(agents.repo_instructions("repo:./AGENTS.md"), "./AGENTS.md")
        for bad in ("repo:", "repo:  ", "repo:/etc/passwd", "repo:../other/x.md", "repo:docs/../../x.md",
                    "repo:docs/..", "repo:docs\\..\\..\\x.md"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                agents.repo_instructions(bad)

    def test_operator_args_are_passed_through(self):
        cfg = {"command": ["codex"], "args": ["--dangerously-bypass-approvals-and-sandbox"]}
        argv = agents.invocation("codex", cfg, "m", "rid", "r")
        self.assertEqual(argv, ["codex", "exec", "--json", "-m", "m", "--dangerously-bypass-approvals-and-sandbox", "-"])
        claude = agents.invocation("claude", {"args": ["--dangerously-skip-permissions"]}, "m", "rid", "r")
        self.assertIn("--dangerously-skip-permissions", claude)
        for flag in ("--tools", "--safe-mode", "--strict-mcp-config"):
            self.assertNotIn(flag, claude)
        opencode = agents.invocation("opencode", {}, "m", "rid", "/run/request.txt")
        self.assertEqual(opencode[opencode.index("--file") + 1], "/run/request.txt")

    def test_environment_is_the_operators_with_profile_home(self):
        import os
        import tempfile

        with tempfile.TemporaryDirectory() as profile, patch.dict(os.environ, {"HALFWILD_PROBE": "1"}):
            env = agents.environment({"profile": profile, "env": {"EXTRA": 2}})
            self.assertEqual(env["HOME"], str(Path(profile).resolve()))
            self.assertEqual((env["HALFWILD_PROBE"], env["EXTRA"]), ("1", "2"))
            self.assertEqual(agents.environment({})["HOME"], os.environ["HOME"])
        with self.assertRaises(Rejected):
            agents.environment({"profile": "/nonexistent/halfwild"})


class RunAgent(unittest.TestCase):
    def setUp(self):
        import tempfile

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.work = Path(self.tmp.name) / "work"
        self.work.mkdir()

    def fake(self, script, **cfg):
        import sys

        return dict(cfg, command=[sys.executable, "-c", script])

    def test_agent_runs_in_the_workspace_with_full_access(self):
        script = (
            "import json,os,pathlib,sys; pathlib.Path('made-by-agent').write_text(os.getcwd());"
            "print(json.dumps({'type':'thread.started'}));"
            "print(json.dumps({'item':{'type':'agent_message','text':'did it {\\\"status\\\":\\\"done\\\"}'}}))"
        )
        acks = []
        with patch.object(agents, "invocation", lambda kind, cfg, model, rid, req, **kw: cfg["command"]):
            reply = agents.run_agent("codex", self.fake(script), "m", "rid", self.work, "do it", lambda: acks.append(1), lambda: None)
        self.assertEqual(reply["reply"], {"status": "done"})
        self.assertEqual((self.work / "made-by-agent").read_text(), str(self.work))
        self.assertEqual(acks, [1])
        self.assertTrue((self.work.parent / "agent.log").read_text())
        self.assertEqual((self.work.parent / "request.txt").read_text(), "do it")

    def test_antigravity_assignment_reaches_a_cli_that_only_reads_its_prompt_argument(self):
        # Like agy 1.5.24: the prompt is the -p argument and stdin is ignored.
        # The stand-in "model" follows a file path named in the prompt, the way
        # the agent reads request.txt, and only then sees the assignment.
        fake = Path(self.tmp.name) / "agy.py"
        fake.write_text(
            "import json, re, sys\n"
            "argv = sys.argv[1:]\n"
            "prompt = argv[argv.index('-p') + 1]\n"
            "seen = prompt\n"
            "for path in re.findall(r'(/\\S+?request\\.txt)', prompt):\n"
            "    seen += open(path).read()\n"
            "print(json.dumps({'event': 'init', 'conversation_id': 'c9', 'init': {'model': argv[argv.index('--model') + 1]}}))\n"
            "reply = '{\"status\":\"done\"}' if 'MARKER-4417' in seen else 'How can I help?'\n"
            "print(json.dumps({'event': 'result', 'result': {'conversation_id': 'c9', 'status': 'SUCCESS', 'response': reply}}))\n"
        )
        cfg = {"command": [sys.executable, str(fake)], "args": ["--dangerously-skip-permissions"]}
        turn = agents.run_agent("antigravity", cfg, "gemini-4-neon-high", "rid", self.work,
                                "Assignment MARKER-4417: do it.", lambda: None, lambda: None)
        self.assertEqual(turn["reply"], {"status": "done"})
        self.assertEqual(turn["session"], "c9")
        route = json.loads((self.work.parent / "native-route.json").read_text())
        self.assertEqual(route["reported_models"], ["gemini-4-neon-high"])

    def test_agent_timeout_is_reported_as_a_timeout(self):
        script = "import json,time; print(json.dumps({'type':'system'}), flush=True); time.sleep(30)"
        with patch.object(agents, "invocation", lambda kind, cfg, model, rid, req, **kw: cfg["command"]):
            turn = agents.run_agent("claude", self.fake(script, timeout=1), "m", "rid", self.work, "x", lambda: None, lambda: None)
        self.assertTrue(turn["timed_out"])
        self.assertEqual(turn["reply"]["status"], "continue")
        self.assertIn("deadline", turn["reply"]["checkpoint"])


if __name__ == "__main__":
    unittest.main()


class ClaudeUsageLimits(unittest.TestCase):
    """Claude Code's subscription-limit wording moves the route to its fallback."""

    def rejected(self, text):
        lines = [
            json.dumps({"type": "system", "subtype": "init", "session_id": "s"}),
            json.dumps({"type": "result", "subtype": "success", "is_error": True, "result": text}),
        ]
        with self.assertRaises(Rejected) as caught:
            agents.route_error(lines)
        return caught.exception

    def test_legacy_limit_message_with_reset_time(self):
        import time
        exc = self.rejected(f"Claude AI usage limit reached|{int(time.time()) + 3600}")
        self.assertTrue(exc.account_limit)
        self.assertGreater(exc.delay, 3000)

    def test_current_limit_messages(self):
        for text in (
            "You've hit your limit · resets 3pm (UTC)",
            "You’ve hit your session limit · resets 4pm",
            "You've hit your weekly limit · resets Dec 5",
        ):
            with self.subTest(text=text):
                exc = self.rejected(text)
                self.assertTrue(exc.account_limit)
                self.assertEqual(str(exc), "provider usage limit")

    def test_unrelated_error_is_not_a_limit(self):
        lines = [json.dumps({"type": "result", "is_error": True, "result": "Context window limit exceeded"})]
        agents.route_error(lines)
