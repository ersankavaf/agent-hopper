"""Run tests. Claude lines are from a real run on 2026-12-12; Codex lines follow
the documented `codex exec --json` format (shortened)."""

from __future__ import annotations

import io
import json
import sys
import tempfile
import tomllib
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from agent_hopper import cli, registry
from agent_hopper.providers import claude, codex
from agent_hopper.providers.base import Provider
from agent_hopper.quota import QuotaReport
from agent_hopper.run import (
    ERROR,
    MESSAGE,
    QUOTA,
    SESSION,
    TOOL_CALL,
    TOOL_RESULT,
    JsonlAgentRun,
    McpServer,
    RunRequest,
    RunState,
)

CLAUDE_STREAM = [
    {"type": "system", "subtype": "init", "session_id": "f4bc10bd", "model": "claude-haiku-5-5"},
    {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": "toolu_1", "name": "Read", "input": {"file_path": "/tmp/note.txt"}}]}},
    {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "unifiedWindows": {
        "five_hour": {"utilization": 0.09, "resetsAt": 1797078000, "status": "allowed"}}}},
    {"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": "toolu_1", "content": "1\thello from file\n"}]}},
    {"type": "assistant", "message": {"content": [{"type": "text", "text": "The file says: hello from file."}]}},
    {"type": "result", "subtype": "success", "is_error": False, "result": "The file says: hello from file.",
     "session_id": "f4bc10bd", "num_turns": 2, "total_cost_usd": 0.0063, "usage": {"output_tokens": 30}},
]

CODEX_STREAM = [
    {"type": "thread.started", "thread_id": "0199a213-81c0"},
    {"type": "turn.started"},
    {"type": "item.started", "item": {"id": "item_1", "type": "command_execution", "command": "bash -lc ls",
                                      "status": "in_progress"}},
    {"type": "item.completed", "item": {"id": "item_1", "type": "command_execution", "command": "bash -lc ls",
                                        "aggregated_output": "docs\nsdk\n", "exit_code": 0, "status": "completed"}},
    {"type": "item.completed", "item": {"id": "item_2", "type": "file_change", "status": "completed",
                                        "changes": [{"path": "README.md", "kind": "update"}]}},
    {"type": "item.completed", "item": {"id": "item_3", "type": "agent_message",
                                        "text": "Repo contains docs and sdk."}},
    {"type": "turn.completed", "usage": {"input_tokens": 24763, "output_tokens": 122}},
]

CODEX_LIMIT = [
    {"type": "thread.started", "thread_id": "t2"},
    {"type": "turn.started"},
    {"type": "error", "message": "You’ve hit your usage limit. Upgrade to Pro ... or try again at 12:01 PM."},
    {"type": "turn.failed", "error": {"message": "You’ve hit your usage limit. Upgrade to Pro ... or try again at 12:01 PM."}},
]


def parse_all(parser, events, provider):
    state = RunState(provider)
    out = [e for raw in events for e in parser(raw, state)]
    return out, state.result


def script_run(lines, *, provider="fake", parser=claude.parse_stream_line, sleep=0.0, timeout=None,
               exit_code=0):
    """A JsonlAgentRun over a real child process that prints canned JSONL."""
    code = ("import json,sys,time\n"
            f"for l in {json.dumps([json.dumps(x) for x in lines])}:\n"
            "    print(l, flush=True)\n"
            f"    time.sleep({sleep})\n"
            "print('not json noise', flush=True)\n"
            f"sys.exit({exit_code})\n")
    return JsonlAgentRun(provider, [sys.executable, "-c", code], parser, cwd=Path(tempfile.gettempdir()),
                         timeout=timeout)


class ClaudeRunTests(unittest.TestCase):
    def test_parse_stream(self):
        events, res = parse_all(claude.parse_stream_line, CLAUDE_STREAM, "claude")
        self.assertEqual([e.kind for e in events], [SESSION, TOOL_CALL, QUOTA, TOOL_RESULT, MESSAGE])
        self.assertEqual(events[1].text, "Read /tmp/note.txt")
        self.assertIn("hello from file", events[3].text)
        self.assertTrue(res.ok)
        self.assertEqual(res.final_text, "The file says: hello from file.")
        self.assertEqual(res.session_id, "f4bc10bd")
        self.assertAlmostEqual(res.quota.max_used, 0.09)
        self.assertEqual(res.usage["num_turns"], 2)

    def test_limit_error_marks_quota_exhausted(self):
        _, res = parse_all(claude.parse_stream_line, [
            {"type": "result", "subtype": "error_during_execution", "is_error": True,
             "result": "Claude usage limit reached. Your limit will reset at 12pm."}], "claude")
        self.assertFalse(res.ok)
        self.assertTrue(res.quota_exhausted)

    def test_rejected_rate_limit_event(self):
        _, res = parse_all(claude.parse_stream_line, [{"type": "rate_limit_event", "rate_limit_info": {
            "status": "rejected", "unifiedWindows": {"five_hour": {"utilization": 1.0, "status": "rejected"}}}}],
            "claude")
        self.assertTrue(res.quota_exhausted)

    def test_command_and_access_flags(self):
        cmd = claude.build_run_command(RunRequest("hi", model="haiku", effort="low", resume="s1",
                                                  system_prompt="be brief", access="read-only"))
        self.assertEqual(cmd[:3], ["claude", "-p", "hi"])
        for flag, value in (("--model", "haiku"), ("--effort", "low"), ("--resume", "s1"),
                            ("--append-system-prompt", "be brief"), ("--permission-mode", "dontAsk"),
                            ("--allowedTools", "Read Grep Glob WebSearch WebFetch")):
            self.assertEqual(cmd[cmd.index(flag) + 1], value)
        full = claude.build_run_command(RunRequest("hi", access="full"))
        self.assertEqual(full[full.index("--permission-mode") + 1], "bypassPermissions")


class CodexRunTests(unittest.TestCase):
    def test_parse_stream(self):
        events, res = parse_all(codex.parse_exec_line, CODEX_STREAM, "codex")
        self.assertEqual([e.kind for e in events], [SESSION, TOOL_CALL, TOOL_RESULT, TOOL_RESULT, MESSAGE])
        self.assertEqual(events[1].text, "shell bash -lc ls")
        self.assertTrue(events[2].data["ok"])
        self.assertEqual(events[3].text, "update README.md")
        self.assertTrue(res.ok)
        self.assertEqual(res.final_text, "Repo contains docs and sdk.")
        self.assertEqual(res.session_id, "0199a213-81c0")

    def test_delegate_call_shows_the_role(self):
        events, _ = parse_all(codex.parse_exec_line, [{"type": "item.started", "item": {
            "id": "i1", "type": "mcp_tool_call", "server": "agent_hopper", "tool": "delegate",
            "arguments": {"role": "simple", "task": "Make clip.mp4 from the first second of test.mp4"}}}], "codex")
        self.assertEqual(events[0].text, "agent_hopper.delegate → simple: Make clip.mp4 from the first second of test.mp4")

    def test_usage_limit(self):
        events, res = parse_all(codex.parse_exec_line, CODEX_LIMIT, "codex")
        self.assertFalse(res.ok)
        self.assertTrue(res.quota_exhausted)
        self.assertIn("usage limit", res.error)
        self.assertEqual([e.kind for e in events], [SESSION, ERROR])  # repeated message shown once

    def test_command(self):
        cmd = codex.build_run_command(RunRequest("-x do it", workdir=Path("/w"), model="gpt-6-luna",
                                                 effort="low", resume="t1", access="full"))
        self.assertEqual(cmd[:3], ["codex", "exec", "--json"])
        self.assertEqual(cmd[cmd.index("--sandbox") + 1], "danger-full-access")
        self.assertEqual(cmd[cmd.index("--cd") + 1], "/w")
        self.assertIn('model_reasoning_effort="low"', cmd)
        self.assertLess(cmd.index("--model"), cmd.index("resume"))  # flags before the subcommand
        self.assertEqual(cmd[-2:], ["t1", " -x do it"])


class JsonlAgentRunTests(unittest.TestCase):
    def test_streams_and_finishes(self):
        run = script_run(CLAUDE_STREAM)
        kinds = [e.kind for e in run]
        self.assertIn(MESSAGE, kinds)
        self.assertTrue(run.result.ok)
        self.assertEqual(run.result.exit_code, 0)

    def test_process_failure_without_result_is_an_error(self):
        run = script_run(CLAUDE_STREAM[:2], exit_code=7)
        list(run)
        self.assertFalse(run.result.ok)
        self.assertIn("code 7", run.result.error)

    def test_timeout_kills_the_process(self):
        run = script_run(CLAUDE_STREAM, sleep=2, timeout=0.5)
        kinds = [e.kind for e in run]
        self.assertEqual(kinds[-1], ERROR)
        self.assertIn("timed out", run.result.error)
        self.assertLess(run.result.duration_s, 5)

    def test_missing_executable(self):
        run = JsonlAgentRun("x", ["definitely-not-a-real-cli-xyz"], claude.parse_stream_line, cwd=Path("."))
        self.assertEqual([e.kind for e in run], [ERROR])
        self.assertIn("not found", run.result.error)

    def test_request_rejects_unknown_access(self):
        with self.assertRaises(ValueError):
            RunRequest("x", access="root")


class ScriptedProvider(Provider):
    name = "scripted"
    display_name = "Scripted"
    lines: list = CODEX_STREAM

    def read_quota(self, *, allow_spend=False):
        return QuotaReport(self.name)

    def run(self, request):
        return script_run(self.lines, provider=self.name, parser=codex.parse_exec_line)


class CliRunTests(unittest.TestCase):
    def setUp(self):
        registry.register(ScriptedProvider)

    def tearDown(self):
        registry.unregister("scripted")
        ScriptedProvider.lines = CODEX_STREAM

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_human_output(self):
        code, out, err = self.run_cli("run", "--provider", "scripted", "list files")
        self.assertEqual(code, 0)
        self.assertIn("Repo contains docs and sdk.", out)
        self.assertIn("shell bash -lc ls", err)
        self.assertIn("done in", err)

    def test_json_output_and_quota_exit_code(self):
        ScriptedProvider.lines = CODEX_LIMIT
        code, out, _ = self.run_cli("run", "--provider", "scripted", "--json", "x")
        self.assertEqual(code, cli.EXIT_QUOTA)
        last = json.loads(out.strip().splitlines()[-1])
        self.assertTrue(last["result"]["quota_exhausted"])

    def test_provider_without_run(self):
        class NoRun(Provider):
            name, display_name = "norun", "No run"

            def read_quota(self, *, allow_spend=False):
                return QuotaReport(self.name)

        registry.register(NoRun)
        try:
            self.assertEqual(self.run_cli("run", "--provider", "norun", "x")[0], 2)
        finally:
            registry.unregister("norun")


class ProviderFlagTests(unittest.TestCase):
    SERVER = McpServer("agent_hopper", "/usr/bin/python3", ("-m", "agent_hopper", "mcp-delegate"),
                       (("PYTHONPATH", "/src"),), ("delegate",), 1800)

    def test_claude(self):
        req = RunRequest("x", mcp_servers=[self.SERVER])
        cmd = claude.build_run_command(req)
        conf = json.loads(cmd[cmd.index("--mcp-config") + 1])
        self.assertEqual(conf["mcpServers"]["agent_hopper"]["env"], {"PYTHONPATH": "/src"})
        self.assertIn("mcp__agent_hopper__delegate", cmd[cmd.index("--allowedTools") + 1])
        self.assertEqual(claude.run_env(req), {"MCP_TOOL_TIMEOUT": "1800000"})
        self.assertIsNone(claude.run_env(RunRequest("x")))

    def test_codex(self):
        cmd = codex.build_run_command(RunRequest("x", mcp_servers=[self.SERVER]))
        flags = [cmd[i + 1] for i, a in enumerate(cmd) if a == "-c"]
        self.assertIn('mcp_servers.agent_hopper.command="/usr/bin/python3"', flags)
        self.assertIn('mcp_servers.agent_hopper.args=["-m", "agent_hopper", "mcp-delegate"]', flags)
        self.assertIn("mcp_servers.agent_hopper.tool_timeout_sec=1800", flags)
        self.assertIn('mcp_servers.agent_hopper.env={ PYTHONPATH = "/src" }', flags)
        for flag in flags:  # every value must be valid TOML
            key, _, value = flag.partition("=")
            tomllib.loads(f"v = {value}")


if __name__ == "__main__":
    unittest.main()
