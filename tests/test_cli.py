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


if __name__ == "__main__":
    unittest.main()
