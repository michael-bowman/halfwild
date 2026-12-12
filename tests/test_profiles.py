"""Per-profile agent overrides: args, timeout, env and unset_env."""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from halfwild import agents, routes
from halfwild.engine import Engine


def conf(**consultant):
    return {
        "auth_profiles": {"login": {"profile": "/tmp"}},
        "agents": {
            "codex": {
                "args": ["--full-access"],
                "env": {"GIT_CONFIG_COUNT": "1", "IDENTITY": "agent"},
                "timeout": 1800,
            }
        },
        "profiles": {
            "worker": {"adapter": "codex", "model": "m", "auth": "login"},
            "consultant": {"adapter": "codex", "model": "m", "auth": "login", **consultant},
        },
    }


class ProfileOverrides(unittest.TestCase):
    def test_profile_without_overrides_uses_the_agent_settings(self):
        _, cfg = routes.definition(conf(), "worker")
        self.assertEqual(cfg["args"], ["--full-access"])
        self.assertEqual(cfg["env"], {"GIT_CONFIG_COUNT": "1", "IDENTITY": "agent"})
        self.assertEqual(cfg["timeout"], 1800)
        self.assertNotIn("unset_env", cfg)

    def test_profile_replaces_args_and_adjusts_environment(self):
        c = conf(args=["--read-only"], env={"MODE": "advice"}, unset_env=["GIT_CONFIG_COUNT", "SECRET"])
        _, cfg = routes.definition(c, "consultant")
        self.assertEqual(cfg["args"], ["--read-only"])
        self.assertEqual(cfg["env"], {"IDENTITY": "agent", "MODE": "advice"})
        with patch.dict(os.environ, {"SECRET": "x", "KEEP": "y"}):
            env = agents.environment(cfg)
        self.assertNotIn("SECRET", env)
        self.assertNotIn("GIT_CONFIG_COUNT", env)
        self.assertEqual(env["KEEP"], "y")
        # The agent table itself is untouched for other profiles.
        _, worker = routes.definition(c, "worker")
        self.assertEqual(worker["args"], ["--full-access"])
        self.assertIn("GIT_CONFIG_COUNT", worker["env"])

    def test_profile_timeout_overrides_agent_timeout_without_mutating_agent(self):
        c = conf(timeout=7200)
        _, consultant = routes.definition(c, "consultant")
        _, worker = routes.definition(c, "worker")
        self.assertEqual(consultant["timeout"], 7200)
        self.assertEqual(worker["timeout"], 1800)
        # Positive float timeouts are accepted too.
        _, fractional = routes.definition(conf(timeout=1.5), "consultant")
        self.assertEqual(fractional["timeout"], 1.5)
        # When neither profile nor agent sets timeout, callers fall back to 3600.
        c_default = conf()
        del c_default["agents"]["codex"]["timeout"]
        _, default_cfg = routes.definition(c_default, "worker")
        self.assertNotIn("timeout", default_cfg)
        self.assertEqual(default_cfg.get("timeout", 3600), 3600)

    def test_profile_timeout_is_honoured_by_run_agent(self):
        c = conf(timeout=1)
        c["agents"]["codex"]["timeout"] = 60
        _, cfg = routes.definition(c, "consultant")
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "work"
            run_dir = Path(tmp) / "run"
            work.mkdir()
            run_dir.mkdir()
            cmd = [sys.executable, "-u", "-c", "import time; time.sleep(30)"]
            with patch.object(agents, "invocation", return_value=cmd):
                turn = agents.run_agent(
                    "codex", cfg, "m", "rid", work, "do it", lambda: None, lambda: None, run_dir=run_dir
                )
        self.assertTrue(turn["timed_out"])
        self.assertIn("1s deadline", turn["reply"]["checkpoint"])

    def test_overrides_change_the_route_key(self):
        a, _ = routes.definition(conf(), "consultant")
        b, _ = routes.definition(conf(args=[]), "consultant")
        c, _ = routes.definition(conf(timeout=7200), "consultant")
        self.assertNotEqual(a["key"], b["key"])
        self.assertNotEqual(a["key"], c["key"])

    def test_invalid_overrides_are_rejected_at_configuration(self):
        bad_timeouts = (0, -10, "3600", True, False, None, float("nan"), float("inf"), float("-inf"))
        with tempfile.TemporaryDirectory() as tmp:
            for bad in (
                {"args": "--x"},
                {"unset_env": "A"},
                {"args": [1]},
                *({"timeout": v} for v in bad_timeouts),
            ):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    Engine(conf(**bad), Path(tmp))
            for v in bad_timeouts:
                with self.subTest(agent_timeout=v), self.assertRaisesRegex(ValueError, "timeout must be a positive number"):
                    Engine({"agents": {"codex": {"timeout": v}}}, Path(tmp) / "agent")
                with self.subTest(route_timeout=v), self.assertRaises(routes.Unavailable):
                    routes.definition(conf(timeout=v), "consultant")


if __name__ == "__main__":
    unittest.main()
