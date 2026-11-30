import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from halfwild.sandbox import command, verify


@unittest.skipUnless(shutil.which("bwrap"), "requires Linux bubblewrap")
class SandboxTests(unittest.TestCase):
    def test_source_mount_is_read_only_and_operator_home_is_absent(self):
        with tempfile.TemporaryDirectory() as base:
            root = Path(base)
            work = root / "repo"
            home = root / "profile"
            work.mkdir()
            home.mkdir()
            (root / "private").write_text("sensitive sentinel")
            code = """import os,sys,pathlib
assert not pathlib.Path(sys.argv[1]).exists()
assert 'HALFWILD_SENTINEL' not in os.environ
try:pathlib.Path('/work/file').write_text('no')
except PermissionError:pass
except OSError as e:assert e.errno==30
else:raise AssertionError('writable agent checkout')
"""
            env = {**os.environ, "HALFWILD_SENTINEL": "controller"}
            subprocess.run(
                command(
                    work, ["python3", "-c", code, str(root / "private")], home=home
                ),
                env=env,
                check=True,
            )

    def test_verifier_cannot_change_material_for_publication(self):
        with tempfile.TemporaryDirectory() as base:
            root = Path(base) / "source"
            root.mkdir()
            f = root / "code"
            f.write_text("before")
            self.assertEqual(verify(root, ["sh", "-c", "echo after >code"]), 0)
            self.assertEqual(f.read_text(), "before")

    def test_dedicated_claude_profile_retains_cli_rotation_only_when_enabled(self):
        from halfwild.agents import run_agent

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work = root / "runs" / "fixture" / "work"
            work.mkdir(parents=True)
            profile = root / "test-profile"
            (profile / ".claude").mkdir(parents=True)
            marker = profile / ".claude" / "revision"
            marker.write_text("1")
            code = """from pathlib import Path
import json
p=Path.home()/'.claude/revision'
p.write_text(str(int(p.read_text())+1))
print(json.dumps({'type':'result','result':'{"advice":"sample"}'}))"""
            cfg = dict(command=["python3", "-c", code], profile=str(profile))
            for persistent, expected in [(False, "1"), (True, "2"), (True, "3")]:
                cfg["persist_claude_login"] = persistent
                reply = run_agent(
                    "claude",
                    cfg,
                    "sample",
                    "fixture",
                    work,
                    "demo",
                    lambda: None,
                    lambda: None,
                )
                self.assertEqual(reply, {"advice": "sample"})
                self.assertEqual(marker.read_text(), expected)

    def test_agent_timeout_is_reported_as_a_timeout(self):
        from halfwild.agents import run_agent

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work = root / "runs" / "fixture" / "work"
            work.mkdir(parents=True)
            profile = root / "test-profile"
            profile.mkdir()
            code = "import json,time; print(json.dumps({'type':'system'}), flush=True); time.sleep(30)"
            cfg = dict(command=["python3", "-c", code], profile=str(profile), timeout=1)
            with self.assertRaisesRegex(RuntimeError, "exceeded the 1s agent timeout"):
                run_agent("claude", cfg, "m", "fixture", work, "r", lambda: None, lambda: None)

    def test_verification_keeps_a_log_and_honours_its_timeout(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "work"
            work.mkdir()
            log = Path(tmp) / "verify.log"
            code = verify(work, ["python3", "-c", "print('assertion detail'); raise SystemExit(3)"], log=log)
            self.assertEqual(code, 3)
            text = log.read_text()
            self.assertIn("[exit 3]", text)
            self.assertIn("assertion detail", text)
            with self.assertRaisesRegex(TimeoutError, "exceeded 1s"):
                verify(work, ["python3", "-c", "import time; time.sleep(10)"], timeout=1, log=log)
            self.assertIn("[timed out after 1s]", log.read_text())
