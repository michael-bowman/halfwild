"""Per-profile agent overrides: args, env and unset_env."""

import os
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

    def test_overrides_change_the_route_key(self):
        a, _ = routes.definition(conf(), "consultant")
        b, _ = routes.definition(conf(args=[]), "consultant")
        self.assertNotEqual(a["key"], b["key"])

    def test_invalid_overrides_are_rejected_at_configuration(self):
        with tempfile.TemporaryDirectory() as tmp:
            for bad in ({"args": "--x"}, {"unset_env": "A"}, {"args": [1]}):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    Engine(conf(**bad), Path(tmp))


if __name__ == "__main__":
    unittest.main()
