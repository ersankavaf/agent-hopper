"""Antigravity CLI plugin, tested with real agy 1.5.30 output (fixtures/agy_write_file.jsonl
is a real run, with paths shortened)."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

from agent_hopper import registry
from agent_hopper.handover import Activity
from agent_hopper.proc import RunResult
from agent_hopper.providers import antigravity as agy
from agent_hopper.quota import WEEKLY
from agent_hopper.run import (ERROR, MESSAGE, SESSION, TOOL_CALL, TOOL_RESULT, JsonlAgentRun, McpServer,
                              RunRequest, RunState)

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

    def test_mcp_call_shows_the_real_tool(self):
        # Parameters as recorded by agy 1.5.30 for a delegate call.
        events, _ = parse([{"event": "step_update", "step_update": {"step_index": 5, "state": "DONE",
                            "step_type": "tool", "tool_info": {"name": "call_mcp_tool", "parameters": {
                                "ServerName": "agent_hopper", "ToolName": "delegate",
                                "Arguments": {"role": "simple", "task": "make b.txt"}}}}}])
        self.assertEqual(events[0].data["name"], "mcp__agent_hopper__delegate")
        self.assertEqual(events[0].data["input"], {"role": "simple", "task": "make b.txt"})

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

    def test_mcp_tools_are_allowed_per_run(self):
        server = McpServer("agent_hopper", "py", tools=("delegate",))
        cmd = agy.build_run_command(RunRequest("x", access="read-only", mcp_servers=[server]))
        settings = json.loads(cmd[cmd.index("--settings") + 1])
        self.assertEqual(settings["permissions"], {"deny": ["write_file(/)"], "allow": ["mcp(agent_hopper/delegate)"]})
        self.assertNotIn("--mcp-config", cmd)  # agy has no such flag
        full = agy.build_run_command(RunRequest("x", access="full", mcp_servers=[server]))
        self.assertNotIn("--settings", full)  # full access approves everything anyway


SERVER = McpServer("agent_hopper", "/py", ("-m", "agent_hopper"), (("A", "1"),), ("delegate",))


class WorkspaceMcpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.workdir = Path(self.tmp.name)
        self.file = self.workdir / ".agents" / "mcp_config.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_new_file_and_folder_are_removed_again(self):
        cache = self.workdir / "agy-mcp-cache"
        (cache / "agent_hopper").mkdir(parents=True)  # what agy leaves behind
        (cache / "github").mkdir()
        (cache / "github" / "tool.json").write_text("{}")
        mcp = agy.WorkspaceMcp(self.workdir, [SERVER], agy_home=cache)
        mcp.install()
        conf = json.loads(self.file.read_text())
        self.assertEqual(conf["mcpServers"]["agent_hopper"], {"command": "/py", "args": ["-m", "agent_hopper"],
                                                              "env": {"A": "1"}})
        mcp.restore()
        self.assertFalse((self.workdir / ".agents").exists())
        self.assertFalse((cache / "agent_hopper").exists())  # empty cache folder removed
        self.assertTrue((cache / "github" / "tool.json").exists())  # other servers untouched

    def test_existing_file_is_restored_byte_for_byte(self):
        self.file.parent.mkdir()
        (self.file.parent / "rules.md").write_text("keep me")
        original = '{\n  "mcpServers": {"github": {"command": "gh-mcp"}},\n  "x": 1\n}\n'
        self.file.write_text(original)
        mcp = agy.WorkspaceMcp(self.workdir, [SERVER], agy_home=self.workdir / "cache")
        mcp.install()
        conf = json.loads(self.file.read_text())
        self.assertEqual(set(conf["mcpServers"]), {"github", "agent_hopper"})  # the user's servers stay
        self.assertEqual(conf["x"], 1)
        mcp.restore()
        self.assertEqual(self.file.read_text(), original)
        self.assertEqual((self.file.parent / "rules.md").read_text(), "keep me")
        self.assertFalse(mcp.backup.exists())

    def test_leftover_from_a_crashed_run_is_recovered(self):
        self.file.parent.mkdir()
        self.file.write_text('{"mcpServers": {}}')
        crashed = agy.WorkspaceMcp(self.workdir, [SERVER])
        crashed.install()  # never restored
        again = agy.WorkspaceMcp(self.workdir, [SERVER])
        again.install()
        again.restore()
        self.assertEqual(self.file.read_text(), '{"mcpServers": {}}')

    def test_unreadable_file_is_left_alone(self):
        self.file.parent.mkdir()
        self.file.write_text("{ not json")
        with self.assertRaises(ValueError):
            agy.WorkspaceMcp(self.workdir, [SERVER]).install()
        self.assertEqual(self.file.read_text(), "{ not json")

    def test_run_installs_and_restores_around_the_process(self):
        provider = agy.AntigravityProvider()
        run = provider.run(RunRequest("x", workdir=self.workdir, mcp_servers=[SERVER]))
        # Swap in a child process that reports whether the config exists while it runs.
        run.args = [sys.executable, "-c", "import json,os;print(json.dumps({'event':'result','result':"
                    "{'status':'SUCCESS','response':str(os.path.exists('.agents/mcp_config.json'))}}))"]
        list(run)
        self.assertEqual(run.result.final_text, "True")
        self.assertFalse((self.workdir / ".agents").exists())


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
        for name in ("claude", "codex", "qwen", "antigravity"):
            self.assertTrue(registry.get(name).supports_mcp, name)


if __name__ == "__main__":
    unittest.main()
