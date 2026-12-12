"""Qwen Code plugin. The auth-error line is real output of qwen 0.29.10 before
sign-in; the other lines follow its Claude-compatible stream-json shape."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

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

    def test_bridge_calls_show_the_real_tool(self):
        events, _ = parse([{"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t9",
            "name": "tool_call", "input": {"name": "mcp__agent_hopper__delegate",
                                           "arguments": {"role": "simple", "task": "make b.txt"}}}]}}])
        self.assertEqual(events[0].kind, TOOL_CALL)
        self.assertEqual(events[0].data["name"], "mcp__agent_hopper__delegate")
        self.assertEqual(events[0].data["input"]["role"], "simple")
        events, _ = parse([{"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t8",
            "name": "tool_call", "input": {"name": "write_file", "arguments": {"file_path": "/w/b.txt"}}}]}}])
        activity = Activity()
        activity.add(events[0])
        self.assertEqual(activity.files, ["/w/b.txt"])  # writes through the bridge are tracked too

    def test_api_error_is_reported_once(self):
        err = "[API Error: 404 This model is unavailable for free.]"
        events, res = parse([{"type": "assistant", "message": {"content": [{"type": "text", "text": err}]}},
                             {**NO_AUTH, "error": {"message": err}}])
        self.assertEqual([e.kind for e in events], [ERROR])
        self.assertFalse(res.quota_exhausted)  # a missing model is not a quota problem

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


OPENROUTER_SETTINGS = {  # shape of a real ~/.qwen/settings.json (OpenRouter sign-in), key removed
    "env": {"OPENROUTER_API_KEY": "x"},
    "modelProviders": {"openai": [
        {"id": "z-ai/glm-4.5-air:free", "name": "[OpenRouter] z-ai/glm-4.5-air:free",
         "baseUrl": "https://openrouter.ai/api/v1", "envKey": "OPENROUTER_API_KEY"},
        {"id": "openai/gpt-oss-120b:free", "name": "[OpenRouter] openai/gpt-oss-120b:free"}]},
    "security": {"auth": {"selectedType": "openai"}},
    "model": {"name": "z-ai/glm-4.5-air:free"},
}


class ProviderTests(unittest.TestCase):
    def provider(self, settings):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        if settings is not None:
            Path(tmp.name, "settings.json").write_text(json.dumps(settings))
        return qwen.QwenProvider(home=Path(tmp.name))

    def test_registered(self):
        self.assertIs(registry.get("qwen"), qwen.QwenProvider)
        self.assertFalse(self.provider({}).read_quota().ok)  # quota is not reported: reads as unknown

    def test_models_come_from_the_users_settings(self):
        p = self.provider(OPENROUTER_SETTINGS)
        self.assertEqual([m.id for m in p.list_models()], ["z-ai/glm-4.5-air:free", "openai/gpt-oss-120b:free"])
        self.assertEqual(p.recommend("lead").model, "z-ai/glm-4.5-air:free")
        self.assertEqual(p.check_agent("openai/gpt-oss-120b:free", None), [])
        bad = p.check_agent("qwen4-max", "high")
        self.assertEqual([c.level for c in bad], ["error", "warning"])  # silently ignored model; effort ignored
        self.assertIn("silently", bad[0].message)

    def test_qwen_account_uses_the_built_in_list(self):
        p = self.provider({"security": {"auth": {"selectedType": "qwen-oauth"}}})
        self.assertEqual(p.recommend("lead").model, "qwen4-max")
        self.assertEqual([c.level for c in p.check_agent("qwen9-ultra", None)], ["warning"])

    def test_not_signed_in(self):
        self.assertIn("not signed in", self.provider(None).check_agent(None, None)[0].message)


if __name__ == "__main__":
    unittest.main()
