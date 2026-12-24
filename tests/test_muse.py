"""Meta Muse Code plugin. Fixtures are real muse 1.4.28 output: a run with the
offline echo provider, and a Meta run without a plan (402 billing error;
team id redacted)."""

from __future__ import annotations

import json
import os
import unittest
from pathlib import Path
from unittest import mock

from agent_hopper import registry
from agent_hopper.config import HandoverRules
from agent_hopper.handover import SWITCH, decide
from agent_hopper.proc import RunResult
from agent_hopper.providers import muse
from agent_hopper.quota import FIVE_HOUR, WEEKLY
from agent_hopper.run import ERROR, MESSAGE, SESSION, McpServer, RunRequest, RunState

FIXTURES = Path(__file__).parent / "fixtures"


def parse_file(name):
    state = RunState("muse")
    events = [e for line in (FIXTURES / name).read_text().splitlines()
              for e in muse.parse_exec_line(json.loads(line), state)]
    return events, state.result


class Runner:
    def __init__(self, stdout):
        self.stdout, self.calls = stdout, []

    def __call__(self, args, *, timeout, cwd=None):
        self.calls.append((args, cwd))
        return RunResult(0, self.stdout, "")


class ParseTests(unittest.TestCase):
    def test_echo_run(self):
        events, res = parse_file("muse_echo.jsonl")
        self.assertEqual(events[0].kind, SESSION)
        self.assertEqual(res.session_id, "01a26a09-b0c7-7e82-a66d-8994162106c8")
        self.assertTrue(res.ok)
        self.assertEqual(res.final_text, "echo: hello from agent-hopper")
        self.assertEqual([e.kind for e in events if e.kind == MESSAGE], [MESSAGE])
        self.assertEqual(res.usage["calls"], 1)
        # The model call and the reminder agent are background tasks, not tool calls.
        self.assertFalse([e for e in events if e.kind in ("tool_call", "tool_result")])

    def test_no_plan_is_a_quota_failure(self):
        events, res = parse_file("muse_no_plan.jsonl")
        self.assertFalse(res.ok)
        self.assertIn("402", res.error)
        self.assertTrue(res.quota_exhausted)  # so the chain hands over instead of stopping
        self.assertEqual(events[-1].kind, ERROR)

    def test_tool_tasks(self):
        state = RunState("muse")
        lines = [
            {"stream": {"kind": "session", "id": "s"}, "payload_type": "task.lifecycle.proposed",
             "payload": {"task_id": "t1", "event": {"kind": "proposed", "task_id": "t1", "task_kind": "tool.write_file"}}},
            {"stream": {"kind": "session", "id": "s"}, "payload_type": "task.lifecycle.failed",
             "payload": {"task_id": "t1", "event": {"kind": "failed", "task_id": "t1", "reason": "writes disabled"}}},
        ]
        events = [e for raw in lines for e in muse.parse_exec_line(raw, state)]
        self.assertEqual([e.kind for e in events], [SESSION, "tool_call", "tool_result"])
        self.assertFalse(events[2].data["ok"])


class CommandTests(unittest.TestCase):
    def test_flags(self):
        cmd = muse.build_run_command(RunRequest("-fix", model="muse-ember-1.1", effort="low", resume="s1",
                                                system_prompt="be brief", access="read-only"))
        self.assertEqual(cmd[:3], ["muse", "exec", "--json"])
        for flag, value in (("--model", "muse-ember-1.1"), ("--reasoning-effort", "low"), ("--session-id", "s1"),
                            ("--approval-mode", "never")):
            self.assertEqual(cmd[cmd.index(flag) + 1], value)
        self.assertIn("--disable-write", cmd)
        self.assertIn("--disable-shell", cmd)
        self.assertTrue(cmd[-1].startswith("<instructions>\nbe brief"))
        ww = muse.build_run_command(RunRequest("x"))
        self.assertIn("--disable-shell", ww)
        self.assertNotIn("--disable-write", ww)
        self.assertIn("--yolo", muse.build_run_command(RunRequest("x", access="full")))
        self.assertEqual(muse.build_run_command(RunRequest("-x", access="full"))[-1], " -x")

    def test_mcp_servers_use_env_references(self):
        server = McpServer("agent_hopper", "/py", ("-m", "agent_hopper"), (("PYTHONPATH", "/src"),), ("delegate",))
        req = RunRequest("x", mcp_servers=[server])
        cmd = muse.build_run_command(req)
        self.assertIn("--trust-workspace", cmd)  # Muse loads -c MCP servers only in a trusted workspace
        flag = cmd[cmd.index("-c") + 1]
        key, _, value = flag.partition("=")
        self.assertEqual(key, "mcpServers.agent_hopper")
        conf = json.loads(value)
        var = "AGENT_HOPPER_MCP_ENV_AGENT_HOPPER_PYTHONPATH"
        self.assertEqual(conf["env"], {"PYTHONPATH": "${" + var + "}"})  # never the secret itself
        _, env = muse.mcp_config(req)
        self.assertEqual(env, {var: "/src"})
        self.assertEqual(muse.MuseProvider().run(req).env[var], "/src")


class QuotaTests(unittest.TestCase):
    def provider(self, data):
        p = muse.MuseProvider(Runner(json.dumps(data)))
        p.is_installed = lambda: True
        return p

    def test_no_plan_blocks_the_provider(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("META_API_KEY", None)
            rep = self.provider({"allowance": None, "hint": None, "reason": "no_allowance", "schemaVersion": 1}).read_quota()
        self.assertTrue(rep.ok and rep.blocked)
        self.assertIn("no_allowance", rep.note)
        d = decide(rep, HandoverRules())
        self.assertEqual(d.level, SWITCH)
        self.assertIn("no Muse Code plan", d.reason)

    def test_api_key_means_no_plan_limits(self):
        with mock.patch.dict(os.environ, {"META_API_KEY": "x"}):
            rep = self.provider({"allowance": None, "reason": "no_allowance"}).read_quota()
        self.assertFalse(rep.blocked)

    def test_plan_windows(self):
        # Shape from muse's own wire schema (SubscriptionUsage).
        rep = self.provider({"allowance": {"tier": "everyday",
                                           "window": {"usedPercent": 40, "resetsAtMs": 1797078000000,
                                                      "windowDurationMins": 300},
                                           "weekly": {"usedPercent": 97, "resetsAtMs": 1797177600000}}}).read_quota()
        self.assertAlmostEqual(rep.window(FIVE_HOUR).used, 0.40)
        self.assertAlmostEqual(rep.window(WEEKLY).used, 0.97)
        self.assertEqual(rep.window(FIVE_HOUR).resets_at.timestamp(), 1797078000)

    def test_helper_calls_do_not_run_in_the_temp_dir(self):
        runner = Runner(json.dumps({"allowance": None, "reason": "no_allowance"}))
        p = muse.MuseProvider(runner)
        p.is_installed = lambda: True
        p.read_quota()
        self.assertEqual(runner.calls[0][1], str(Path.home()))

    def test_registered(self):
        self.assertIs(registry.get("muse"), muse.MuseProvider)
        self.assertTrue(muse.MuseProvider.supports_mcp)


if __name__ == "__main__":
    unittest.main()
