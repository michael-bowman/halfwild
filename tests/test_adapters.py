"""Adapter contracts that need no CLI or model.

Antigravity event shapes are copied from Antigravity CLI 1.5.20 stream-json output.
"""

import json
import unittest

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
    def test_invocation_reads_prompt_from_stdin_without_slash_commands(self):
        argv = agents.invocation("antigravity", {"command": ["/opt/bin/agy"]}, "gemini-3.8-flash-medium", "rid")
        self.assertEqual(argv[0], "/opt/bin/agy")
        self.assertEqual(argv[-2:], ["-p", "-"])
        self.assertIn("--disable-slash-commands", argv)
        self.assertEqual(argv[argv.index("--model") + 1], "gemini-3.8-flash-medium")
        self.assertEqual(argv[argv.index("--output-format") + 1], "stream-json")
        self.assertNotIn("--dangerously-skip-permissions", argv)
        self.assertIn("antigravity", agents.STDIN_ADAPTERS)

    def test_default_command_and_sandbox_environment(self):
        self.assertEqual(agents.invocation("antigravity", {}, "m", "rid")[0], "antigravity")
        env = agents.ADAPTER_ENV["antigravity"]
        self.assertEqual(env["AGY_CLI_DISABLE_AUTO_UPDATE"], "1")
        self.assertEqual(env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"], "1")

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
        self.assertEqual(agents.parse_reply('{"edits":[]}'), {"edits": []})
        self.assertEqual(agents.parse_reply('```json\n{"edits":[]}\n```'), {"edits": []})

    def test_object_wrapped_in_prose_is_recovered(self):
        text = 'Here is the fix:\n{"edits":[{"path":"a.py","before":"x = 1","after":"x = 2"}]}\nDone.'
        self.assertEqual(agents.parse_reply(text)["edits"][0]["after"], "x = 2")

    def test_braces_in_prose_are_ignored(self):
        text = 'I used {curly} notes. {"depends_on":[3],"reason":"needs #3"}'
        self.assertEqual(agents.parse_reply(text)["depends_on"], [3])

    def test_ambiguous_or_missing_objects_are_invalid(self):
        with self.assertRaises(agents.InvalidReply):
            agents.parse_reply("no json here")
        with self.assertRaises(agents.InvalidReply):
            agents.parse_reply('{"edits":[]} or maybe {"depends_on":[2]}')
        with self.assertRaises(agents.InvalidReply):
            agents.parse_reply('{"unrelated": true} trailing words')


class EditContract(unittest.TestCase):
    def setUp(self):
        import tempfile
        from pathlib import Path

        self.tmp = tempfile.TemporaryDirectory()
        self.work = Path(self.tmp.name)
        (self.work / "a.py").write_text("name = 'caf\u00e9'\n", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_malformed_edits_are_rejected_with_a_clear_reason(self):
        for edits in ([None], [{"path": "a.py", "before": "x"}], [{"path": "a.py", "before": 1, "after": "y"}]):
            with self.subTest(edits=edits), self.assertRaisesRegex(ValueError, "string path, before and after"):
                agents.apply(self.work, ["*.py"], edits)

    def test_utf8_sources_round_trip(self):
        agents.apply(self.work, ["*.py"], [{"path": "a.py", "before": "caf\u00e9", "after": "na\u00efve"}])
        self.assertEqual((self.work / "a.py").read_text(encoding="utf-8"), "name = 'na\u00efve'\n")

    def test_non_utf8_context_is_reported(self):
        (self.work / "b.py").write_bytes(b"\xff\xfe")
        with self.assertRaisesRegex(ValueError, "not UTF-8: b.py"):
            agents.files(self.work, ["*.py"])


if __name__ == "__main__":
    unittest.main()
