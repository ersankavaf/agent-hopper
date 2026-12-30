"""Safety and limits: [safety], access "auto", max_turns, sandbox, and what
reaches the CLIs' command lines."""

from __future__ import annotations

import json
import tempfile
import tomllib
import unittest
from pathlib import Path

from agent_hopper import config as config_mod
from agent_hopper.config import AgentSpec, HandoverRules, RoleConfig, Safety
from agent_hopper.handover import HandoverRunner
from agent_hopper.providers import claude, codex
from agent_hopper.run import RunRequest, RunState
from tests.test_handover import FakeProvider, done, init

BASE = """version = 1
[providers.claude]
enabled = true
[roles.lead]
provider = "claude"
"""


def settings_of(argv: list[str]) -> dict:
    return json.loads(argv[argv.index("--settings") + 1]) if "--settings" in argv else {}


class ConfigTests(unittest.TestCase):
    def parse(self, text: str) -> config_mod.Config:
        return config_mod.parse(tomllib.loads(BASE + text))

    def test_defaults_guard_on(self):
        cfg = self.parse("")
        self.assertEqual(cfg.safety, Safety())
        self.assertIn("Bash(git push --force*)", cfg.safety.rules())
        self.assertIn("Read(~/.codex/auth.json)", cfg.safety.rules())

    def test_safety_table_round_trips(self):
        cfg = config_mod.parse(tomllib.loads(
            BASE + 'max_turns = 40\nsandbox = true\naccess = "auto"\n'
                   '[roles.video]\nprovider = "claude"\ndoes = "video"\nisolation = "worktree"\n'
                   '[safety]\nguard = false\ndeny = ["Bash(terraform apply*)"]\nmax_parallel = 2\n'))
        self.assertEqual(cfg.safety.rules(), ("Bash(terraform apply*)",))
        self.assertEqual((cfg.roles["lead"].max_turns, cfg.roles["lead"].sandbox, cfg.roles["lead"].access),
                         (40, True, "auto"))
        self.assertEqual(cfg.roles["video"].isolation, "worktree")
        again = config_mod.parse(tomllib.loads(config_mod.render(cfg)))
        self.assertEqual((again.safety, again.roles), (cfg.safety, cfg.roles))

    def test_bad_values(self):
        for text in ("max_turns = 0\n", "sandbox = 1\n", 'isolation = "docker"\n', "[safety]\nmax_parallel = 0\n",
                     '[safety]\ndeny = ["rm -rf"]\n', "[safety]\nsurprise = 1\n"):
            with self.subTest(text=text), self.assertRaises(config_mod.ConfigError):
                self.parse(text)

    def test_warnings(self):
        cfg = self.parse('[roles.video]\nprovider = "codex"\nisolation = "worktree"\nsandbox = true\n'
                         'partner = { provider = "claude" }\naccess = "auto"\n')
        issues = [str(i) for i in config_mod.validate(cfg, {})]
        self.assertTrue(any("worktree yet" in i and i.startswith("error") for i in issues), issues)
        self.assertTrue(any("nobody delegates" in i for i in issues), issues)

    def test_effective_access_orders_auto_below_full(self):
        self.assertEqual(config_mod.effective_access("full", "auto"), "auto")
        self.assertEqual(config_mod.effective_access("auto", "workspace-write"), "workspace-write")
        self.assertEqual(config_mod.effective_access("auto", None), "auto")


class ClaudeFlagsTests(unittest.TestCase):
    def test_headless_guard_sandbox_turns_and_auto(self):
        argv = claude.build_run_command(RunRequest("hi", access="auto", deny=("Bash(git clean *)",), sandbox=True,
                                                   max_turns=30))
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "auto")
        self.assertEqual(argv[argv.index("--max-turns") + 1], "30")
        settings = settings_of(argv)
        self.assertEqual(settings["permissions"], {"deny": ["Bash(git clean *)"]})
        self.assertEqual(settings["sandbox"], {"enabled": True, "allowUnsandboxedCommands": False})

    def test_nothing_extra_without_them(self):
        argv = claude.build_run_command(RunRequest("hi"))
        self.assertNotIn("--settings", argv)
        self.assertNotIn("--max-turns", argv)

    def test_interactive_keeps_hooks_and_adds_rules(self):
        argv = claude.interactive_argv(instructions="x", mcp_servers=[], model=None, effort=None, access="full",
                                       hooks={"Stop": "/h.sh"}, deny=("Read(**/.env)",))
        settings = settings_of(argv)
        self.assertIn("Stop", settings["hooks"])
        self.assertEqual(settings["permissions"]["deny"], ["Read(**/.env)"])
        self.assertIn("--dangerously-skip-permissions", argv)  # deny rules hold in this mode too

    def test_refusals_and_turn_limit_are_read(self):
        state = RunState("claude")
        claude.parse_stream_line({"type": "result", "subtype": "error_max_turns", "is_error": True, "result": "",
                                  "permission_denials": [{"tool_name": "Bash",
                                                          "tool_input": {"command": "git push --force"}}]}, state)
        res = state.result
        self.assertFalse(res.ok)
        self.assertFalse(res.quota_exhausted)
        self.assertIn("turn limit", res.error)
        self.assertEqual(res.denied, ["Bash git push --force"])


class CodexFlagsTests(unittest.TestCase):
    def test_auto_is_workspace_write(self):
        argv = codex.build_run_command(RunRequest("hi", access="auto", deny=("Bash(x)",), max_turns=3))
        self.assertEqual(argv[argv.index("--sandbox") + 1], "workspace-write")
        self.assertNotIn("--max-turns", argv)

    def test_interactive_auto_asks_to_go_further(self):
        argv = codex.interactive_argv(instructions="x", mcp_servers=[], model=None, effort=None, access="auto")
        self.assertEqual(argv[argv.index("--ask-for-approval") + 1], "on-request")


class RunnerTests(unittest.TestCase):
    def test_role_limits_and_rules_reach_the_request_and_refusals_are_told(self):
        refused = {**done("ok"), "permission_denials": [{"tool_name": "Bash",
                                                          "tool_input": {"command": "git reset --hard"}}]}
        provider = FakeProvider("a", [[init(), refused]])
        notices: list[str] = []
        role = RoleConfig("lead", AgentSpec("a"), max_turns=12, sandbox=True)
        with tempfile.TemporaryDirectory() as tmp:
            HandoverRunner(role, HandoverRules(), {"a": provider}, workdir=Path(tmp), access="full",
                           safety=Safety(deny=["Bash(make deploy*)"]), on_notice=notices.append).run("task")
        req = provider.requests[0]
        self.assertEqual((req.max_turns, req.sandbox), (12, True))
        self.assertIn("Bash(make deploy*)", req.deny)
        self.assertIn("Bash(git push --force*)", req.deny)
        self.assertTrue(any("refused: Bash git reset --hard" in n for n in notices), notices)


if __name__ == "__main__":
    unittest.main()
