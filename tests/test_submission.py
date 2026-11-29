import tempfile
import unittest
from pathlib import Path
from halfwild.agents import apply, decode


class SubmissionTests(unittest.TestCase):
    def test_bounded_edits(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            (p / "source.py").write_text("old")
            for name in ("../outside", "test.sh"):
                with self.assertRaises(ValueError):
                    apply(
                        p, ["source.py"], [dict(path=name, before="old", after="new")]
                    )
            apply(p, ["source.py"], [dict(path="source.py", before="old", after="new")])
            self.assertEqual((p / "source.py").read_text(), "new")

    def test_sessions_decode(self):
        self.assertEqual(
            decode("codex", ['{"item":{"type":"agent_message","text":"ok"}}']), "ok"
        )
        self.assertEqual(decode("claude", ['{"type":"result","result":"ok"}']), "ok")
        self.assertEqual(
            decode("opencode", ['{"type":"text","part":{"text":"ok"}}']), "ok"
        )
        self.assertEqual(decode("openclaw", ['{"payloads":[{"text":"ok"}]}']), "ok")
