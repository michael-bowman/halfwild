import contextlib
import io
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

from halfwild.__main__ import doctor


class DoctorTests(unittest.TestCase):
    def test_reports_every_problem_and_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = dict(
                projects=dict(app=dict(tracker="gitlab", repo="team/app", token_env="HALFWILD_ABSENT")),
                agents=dict(
                    codex=dict(profile=os.path.join(tmp, "missing"), command=["/usr/bin/true"]),
                    claude=dict(profile=tmp, command=["/usr/bin/echo"]),
                    opencode=dict(command=[os.path.join(tmp, "no-such-cli")]),
                ),
            )
            out = io.StringIO()
            with patch.dict("os.environ", {}), contextlib.redirect_stdout(out):
                os.environ.pop("HALFWILD_ABSENT", None)
                code = doctor(cfg)
            text = out.getvalue()
            self.assertEqual(code, 1)
            self.assertIn("FAIL  project app: missing setting or environment variable 'HALFWILD_ABSENT'", text)
            self.assertIn("FAIL  agent codex (codex): configured login profile unavailable", text)
            self.assertIn("ok    agent claude (claude)", text)
            self.assertIn("FAIL  agent opencode (opencode): CLI did not start", text)
            self.assertTrue(text.endswith("3 problem(s) found.\n"), text)

    def test_clean_configuration_passes(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = doctor({"agents": {"codex": {"command": ["/usr/bin/echo"]}}})
        self.assertEqual(code, 0 if shutil.which("git") else 1)
        self.assertNotIn("bwrap", out.getvalue())


class StatusTableTests(unittest.TestCase):
    def test_table_lists_each_issue_on_one_line(self):
        from halfwild.__main__ import table

        self.assertEqual(table([]), "No tracked issues.")
        text = table([
            dict(project="client", issue=3, phase="review", route="patch", model="m1", reason="https://x/pull/9"),
            dict(project="service", issue=12, phase="waiting", route=None, agent="claude", model="m2",
                 reason="dependency #3\n is open"),
        ])
        lines = text.splitlines()
        self.assertEqual(len(lines), 3)
        self.assertTrue(lines[0].startswith("PROJECT"))
        self.assertIn("claude", lines[2])
        self.assertIn("dependency #3 is open", lines[2])


if __name__ == "__main__":
    unittest.main()


class NotifyExampleTests(unittest.TestCase):
    def test_telegram_example_formats_and_sends(self):
        import json
        import subprocess
        from pathlib import Path

        script = Path(__file__).resolve().parents[1] / "examples" / "notify-telegram.sh"
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "curl"
            fake.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$(dirname "$0")/args"\n')
            fake.chmod(0o755)
            env = dict(os.environ, PATH=f"{tmp}:{os.environ['PATH']}", TELEGRAM_BOT_TOKEN="t", TELEGRAM_CHAT_ID="42")
            event = {"event": "held", "project": "app", "issue": 7, "title": "Fix it", "reason": "agent blocked: which region?"}
            subprocess.run(["sh", str(script)], input=json.dumps(event).encode(), env=env, check=True)
            args = (Path(tmp) / "args").read_text()
        self.assertIn("text=HalfWild held: app#7 (Fix it) agent blocked: which region?", args)
        self.assertIn("chat_id=42", args)
