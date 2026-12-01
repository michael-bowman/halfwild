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
                ),
            )
            out = io.StringIO()
            with patch.dict("os.environ", {}), contextlib.redirect_stdout(out):
                os.environ.pop("HALFWILD_ABSENT", None)
                code = doctor(cfg)
            text = out.getvalue()
            self.assertEqual(code, 1)
            self.assertIn("FAIL  project app: missing setting or environment variable 'HALFWILD_ABSENT'", text)
            if shutil.which("bwrap"):
                self.assertIn("FAIL  agent codex (codex): missing private profile", text)
                self.assertIn("ok    agent claude (claude)", text)
            self.assertIn("problem(s) found", text)

    def test_missing_bubblewrap_still_reports_a_summary(self):
        real = shutil.which
        out = io.StringIO()
        with patch("shutil.which", lambda tool: None if tool == "bwrap" else real(tool)), contextlib.redirect_stdout(out):
            code = doctor({"agents": {"codex": {"profile": "/nonexistent"}}})
        text = out.getvalue()
        self.assertEqual(code, 1)
        self.assertIn("FAIL  bwrap: not on PATH", text)
        self.assertIn("Install bubblewrap to check agent CLIs.", text)
        self.assertTrue(text.endswith("1 problem(s) found.\n"), text)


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
