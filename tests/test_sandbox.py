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
