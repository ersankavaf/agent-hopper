"""Antigravity CLI plugin, tested with real agy 1.5.30 output (fixtures/agy_write_file.jsonl
is a real run, with paths shortened)."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from agent_hopper import registry
from agent_hopper.handover import Activity
from agent_hopper.proc import RunResult
from agent_hopper.providers import antigravity as agy
from agent_hopper.quota import WEEKLY
from agent_hopper.run import ERROR, MESSAGE, SESSION, TOOL_CALL, TOOL_RESULT, McpServer, RunRequest, RunState

FIXTURE = Path(__file__).parent / "fixtures" / "agy_write_file.jsonl"

USAGE = {"conversation_id": "", "status": "SUCCESS", "command": {"name": "usage", "data": {"groups": [
    {"name": "Gemini Models", "buckets": [{"id": "gemini-weekly", "name": "Weekly Limit Remaining",
                                           "window": "weekly", "remaining_fraction": 0.97,
                                           "reset_time": "2026-12-19T11:19:41Z"}]}]}}}

MODELS = """Fetching available models...
gemini-4-hydrogen-high\tGemini 4 Hydrogen (High)
gemini-4-hydrogen-xhigh\tGemini 4 Hydrogen (XHigh)
gemini-4-hydrogen-medium\tGemini 4 Hydrogen (Medium)
gemini-4-hydrogen-low\tGemini 4 Hydrogen (Low)
"""


def parse(lines):
    state = RunState("antigravity")
    out = [e for raw in lines for e in agy.parse_stream_line(raw, state)]
    return out, state.result


class Runner:
    def __init__(self, outputs):
        self.outputs, self.calls = outputs, []

    def __call__(self, args, *, timeout, cwd=None):
        self.calls.append(args)
        return RunResult(0, self.outputs[args[1]], "")


class ParseTests(unittest.TestCase):
    def test_real_run(self):
        events, res = parse(json.loads(l) for l in FIXTURE.read_text().splitlines())
        self.assertEqual([e.kind for e in events], [SESSION, TOOL_CALL, TOOL_RESULT, MESSAGE])
        self.assertEqual(events[1].text, "write_file /work/hello.txt")
        self.assertIn("hi from antigravity", events[3].text)  # text deltas joined into one message
        self.assertTrue(res.ok)
        self.assertEqual(res.session_id, "8cdbb21f-fdae-4619-9dfc-4e82672dc5fc")
        activity = Activity()
        for e in events:
            activity.add(e)
        self.assertEqual(activity.files, ["/work/hello.txt"])  # "Path" normalized for handover

    def test_error_and_quota(self):
        _, res = parse([{"event": "result", "result": {"status": "ERROR", "error": {"message": "boom"}}}])
        self.assertEqual((res.ok, res.error, res.quota_exhausted), (False, "boom", False))
        _, res = parse([{"event": "result", "result": {"status": "ERROR",
                                                       "error": "Weekly limit reached for Gemini Models"}}])
        self.assertTrue(res.quota_exhausted)

    def test_empty_answer_is_a_failure(self):
        # Real agy 1.5.30 behaviour after an auto-denied shell command.
        events, res = parse([{"event": "result", "result": {"status": "SUCCESS", "response": "", "num_turns": 1}}])
        self.assertFalse(res.ok)
        self.assertIn("permission", res.error)
        self.assertEqual(events[-1].kind, ERROR)

    def test_failed_tool(self):
        events, _ = parse([{"event": "step_update", "step_update": {"step_index": 4, "state": "DONE",
                            "step_type": "tool", "tool_info": {"name": "run_command",
                            "parameters": {"CommandLine": "ls"}, "error": "denied"}}}])
        self.assertEqual([e.kind for e in events], [TOOL_CALL, TOOL_RESULT])
        self.assertEqual(events[0].text, "run_command ls")
        self.assertFalse(events[1].data["ok"])


class CommandTests(unittest.TestCase):
    def test_access_and_flags(self):
        cmd = agy.build_run_command(RunRequest("-do it", model="gemini-4-hydrogen-low", effort="low",
                                               resume="c1", system_prompt="be brief", access="read-only"))
        self.assertEqual(cmd[:2], ["agy", "-p"])
        self.assertTrue(cmd[2].startswith("<instructions>\nbe brief"))
        self.assertIn("Shell commands", cmd[2])
        self.assertNotIn("Shell commands", agy.build_run_command(RunRequest("x", access="full"))[2])
        for flag, value in (("--model", "gemini-4-hydrogen-low"), ("--effort", "low"), ("--conversation", "c1"),
                            ("--mode", "accept-edits"), ("--output-format", "stream-json")):
            self.assertEqual(cmd[cmd.index(flag) + 1], value)
        self.assertEqual(json.loads(cmd[cmd.index("--settings") + 1]), {"permissions": {"deny": ["write_file(/)"]}})
        self.assertNotIn("--settings", agy.build_run_command(RunRequest("x")))
        self.assertIn("--dangerously-skip-permissions", agy.build_run_command(RunRequest("x", access="full")))
        self.assertTrue(agy.build_run_command(RunRequest("-x", access="full"))[2] == " -x")

    def test_mcp_is_not_supported(self):
        self.assertFalse(agy.AntigravityProvider.supports_mcp)
        server = McpServer("agent_hopper", "py")
        self.assertNotIn("--mcp-config", agy.build_run_command(RunRequest("x", mcp_servers=[server])))


class ProviderTests(unittest.TestCase):
    def provider(self):
        p = agy.AntigravityProvider(Runner({"usage": json.dumps(USAGE), "models": MODELS}))
        p.is_installed = lambda: True
        return p

    def test_quota(self):
        rep = self.provider().read_quota()
        self.assertTrue(rep.ok, rep.error)
        w = rep.window(WEEKLY)
        self.assertAlmostEqual(w.used, 0.03)
        self.assertEqual(w.resets_at.isoformat(), "2026-12-19T11:19:41+00:00")

    def test_models_and_recommendations(self):
        p = self.provider()
        self.assertEqual(p.recommend("lead").model, "gemini-4-hydrogen-high")
        self.assertEqual(p.recommend("simple").model, "gemini-4-hydrogen-low")
        self.assertEqual([c.level for c in p.check_agent("gemini-4-hydrogen-low", "turbo")], ["error"])
        self.assertEqual([c.level for c in p.check_agent("gemini-9", None)], ["warning"])

    def test_registered_and_mcp_flags(self):
        self.assertIs(registry.get("antigravity"), agy.AntigravityProvider)
        for name in ("claude", "codex", "qwen"):
            self.assertTrue(registry.get(name).supports_mcp, name)


if __name__ == "__main__":
    unittest.main()
