"""Qwen Code plugin. The auth-error line is real output of qwen 0.29.10 before
sign-in; the other lines follow its Claude-compatible stream-json shape."""

from __future__ import annotations

import json
import unittest

from agent_hopper import registry
from agent_hopper.handover import Activity
from agent_hopper.providers import qwen
from agent_hopper.run import ERROR, MESSAGE, SESSION, TOOL_CALL, McpServer, RunRequest, RunState

NO_AUTH = {"type": "result", "subtype": "error_during_execution", "session_id": "b384b6e3", "is_error": True,
           "num_turns": 0, "usage": {"input_tokens": 0, "output_tokens": 0}, "permission_denials": [],
           "error": {"message": "No auth type is selected. Please configure an auth type (e.g. via settings "
                                "or `--auth-type`) before running in non-interactive mode."}}

SUCCESS = [
    {"type": "system", "subtype": "init", "session_id": "q1", "model": "qwen4-max"},
    {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": "t1", "name": "write_file", "input": {"file_path": "/w/a.py", "content": "x"}}]}},
    {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]}},
    {"type": "assistant", "message": {"content": [{"type": "text", "text": "Wrote a.py."}]}},
    {"type": "result", "subtype": "success", "is_error": False, "result": "Wrote a.py.", "session_id": "q1"},
]


def parse(events):
    state = RunState("qwen")
    out = [e for raw in events for e in qwen.parse_stream_line(raw, state)]
    return out, state.result


class ParseTests(unittest.TestCase):
    def test_success_and_file_tracking(self):
        events, res = parse(SUCCESS)
        self.assertEqual([e.kind for e in events][:2], [SESSION, TOOL_CALL])
        self.assertTrue(res.ok)
        self.assertEqual(res.final_text, "Wrote a.py.")
        activity = Activity()
        for e in events:
            activity.add(e)
        self.assertEqual(activity.files, ["/w/a.py"])  # Qwen's write_file counts as a write

    def test_error_message_is_read_from_error_field(self):
        events, res = parse([NO_AUTH])
        self.assertFalse(res.ok)
        self.assertIn("No auth type is selected", res.error)
        self.assertFalse(res.quota_exhausted)  # not signed in is not a quota problem
        self.assertEqual(events[-1].kind, ERROR)

    def test_quota_error(self):
        _, res = parse([{**NO_AUTH, "error": {"message": "Error 429: Free allocated quota exceeded."}}])
        self.assertTrue(res.quota_exhausted)


class CommandTests(unittest.TestCase):
    def test_prompt_first_and_access(self):
        cmd = qwen.build_run_command(RunRequest("-fix it", model="qwen4-max", resume="q1",
                                                system_prompt="be brief", access="read-only"))
        self.assertEqual(cmd[:2], ["qwen", " -fix it"])  # before list options, and not read as a flag
        self.assertEqual(cmd[cmd.index("--approval-mode") + 1], "default")
        allowed = [cmd[i + 1] for i, a in enumerate(cmd) if a == "--allowed-tools"]
        self.assertEqual(allowed, list(qwen.READ_TOOLS))
        for flag, value in (("--model", "qwen4-max"), ("--resume", "q1"), ("--append-system-prompt", "be brief"),
                            ("--output-format", "stream-json")):
            self.assertEqual(cmd[cmd.index(flag) + 1], value)
        self.assertEqual(qwen.build_run_command(RunRequest("x", access="workspace-write"))[5], "auto-edit")
        full = qwen.build_run_command(RunRequest("x", access="full"))
        self.assertEqual(full[full.index("--approval-mode") + 1], "yolo")
        self.assertNotIn("--allowed-tools", full)

    def test_mcp_servers(self):
        server = McpServer("agent_hopper", "/py", ("-m", "agent_hopper"), (("A", "1"),), ("delegate",), 1800)
        cmd = qwen.build_run_command(RunRequest("x", mcp_servers=[server]))
        conf = json.loads(cmd[cmd.index("--mcp-config") + 1])["mcpServers"]["agent_hopper"]
        self.assertEqual((conf["timeout"], conf["trust"], conf["env"]), (1_800_000, True, {"A": "1"}))
        self.assertIn("mcp__agent_hopper__delegate", [cmd[i + 1] for i, a in enumerate(cmd) if a == "--allowed-tools"])


class ProviderTests(unittest.TestCase):
    def test_registered_and_checks(self):
        self.assertIs(registry.get("qwen"), qwen.QwenProvider)
        p = qwen.QwenProvider()
        self.assertEqual(p.recommend("lead").model, "qwen4-max")
        levels = [c.level for c in p.check_agent("qwen4-max", "high")]
        self.assertEqual(levels, ["warning"])  # effort ignored, not an error
        self.assertEqual([c.level for c in p.check_agent("qwen9-ultra", None)], ["warning"])
        self.assertFalse(p.read_quota().ok)  # quota is not reported, so it reads as unknown


if __name__ == "__main__":
    unittest.main()
