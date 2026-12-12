from __future__ import annotations

import io
import json
import os
import subprocess
import tempfile
import tomllib
import unittest
from pathlib import Path

from agent_hopper import config, mcpserver, orchestrator, reception
from agent_hopper.proc import JsonRpcStdioClient
from agent_hopper.providers import claude, codex, qwen

from tests.test_handover import FakeProvider, done, init

CFG = """
[providers.claude]
[providers.codex]
[roles.receptionist]
provider = "claude"
model = "haiku"
[roles.lead]
provider = "codex"
model = "gpt-6.3-astra"
[roles.simple]
provider = "claude"
model = "haiku"
access = "full"
"""


def cfg(path=None):
    return config.parse(tomllib.loads(CFG), path=path)


class InstructionsTests(unittest.TestCase):
    def test_team_and_rules(self):
        text = reception.instructions(cfg())
        self.assertIn("Do not edit files or run commands yourself", text)
        self.assertIn("- simple:", text)
        self.assertIn("runs shell commands such as ffmpeg", text)  # simple has full access
        self.assertIn("continue", text)
        defs = reception.tool_definitions(cfg())
        self.assertEqual(defs["dispatch"]["inputSchema"]["properties"]["role"]["enum"], ["lead", "simple"])


class DispatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.workdir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def reception(self, scripts):
        r = reception.Reception(cfg(self.workdir / "agent-hopper.toml"),
                                orchestrator.RunOptions(workdir=self.workdir, poll_interval=30))
        self.simple = FakeProvider("claude", scripts)
        r.providers = {"claude": self.simple, "codex": FakeProvider("codex", [])}
        return r

    def test_dispatch_and_follow_up(self):
        r = self.reception([[init("s1"), done("trimmed intro.mp4", session="s1")],
                            [init("s1"), done("resized", session="s1")]])
        progress = []
        ok, text = r.dispatch({"role": "simple", "task": "trim intro.mp4"}, progress.append)
        self.assertTrue(ok)
        self.assertIn("trimmed intro.mp4", text)
        self.assertIn("simple job done", text)
        self.assertEqual(self.simple.requests[0].access, "full")
        self.assertTrue(any("simple access: full" in p for p in progress))
        logs = list((self.workdir / ".agent-hopper" / "logs").glob("*-simple.log"))
        self.assertEqual(len(logs), 1)
        self.assertIn("trim intro.mp4", logs[0].read_text())
        ok, _ = r.dispatch({"role": "simple", "task": "make it 720p", "continue": True}, progress.append)
        self.assertEqual(self.simple.requests[1].resume, "s1")

    def test_bad_arguments(self):
        r = self.reception([])
        self.assertFalse(r.dispatch({"role": "boss", "task": "x"}, lambda t: None)[0])
        self.assertFalse(r.dispatch({"role": "simple", "task": " "}, lambda t: None)[0])


class ProgressTests(unittest.TestCase):
    def test_progress_notifications(self):
        def slow(args, progress):
            progress("step 1")
            progress("step 2")
            return True, "done"

        out = io.StringIO()
        tool = mcpserver.Tool({"name": "work", "description": "", "inputSchema": {"type": "object"}}, slow)
        lines = [{"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                  "params": {"name": "work", "arguments": {}, "_meta": {"progressToken": "p1"}}},
                 {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "work", "arguments": {}}}]
        mcpserver.serve([tool], stdin=io.StringIO("".join(json.dumps(l) + "\n" for l in lines)), stdout=out)
        msgs = [json.loads(l) for l in out.getvalue().splitlines()]
        notes = [m for m in msgs if m.get("method") == "notifications/progress"]
        self.assertEqual([n["params"]["message"] for n in notes], ["step 1", "step 2"])  # only with a token
        self.assertEqual(notes[0]["params"]["progressToken"], "p1")
        self.assertEqual([m["id"] for m in msgs if "id" in m], [1, 2])


class InteractiveCommandTests(unittest.TestCase):
    SERVER = reception.server_spec(Path("/c/agent-hopper.toml"), Path("/w"))

    def test_claude(self):
        cmd = claude.ClaudeProvider().interactive_command(instructions="be the receptionist",
                                                          mcp_servers=[self.SERVER], model="haiku", effort="low")
        argv = cmd.argv
        self.assertEqual(argv[0], "claude")
        self.assertNotIn("-p", argv)  # interactive: the normal terminal UI
        self.assertEqual(argv[argv.index("--append-system-prompt") + 1], "be the receptionist")
        self.assertIn("mcp__agent_hopper__dispatch", argv[argv.index("--allowedTools") + 1])
        self.assertIn("Bash", argv[argv.index("--disallowedTools") + 1])
        server_args = json.loads(argv[argv.index("--mcp-config") + 1])["mcpServers"]["agent_hopper"]["args"]
        self.assertEqual(server_args[-3:], ["mcp-receptionist", "--cwd", "/w"])
        self.assertEqual(cmd.env["MCP_TOOL_TIMEOUT"], str(6 * 3600 * 1000))

    def test_codex(self):
        cmd = codex.CodexProvider().interactive_command(instructions='say "hi"\nthen work', mcp_servers=[self.SERVER],
                                                        model="gpt-6.3-astra", effort="low")
        argv = cmd.argv
        self.assertEqual(argv[:3], ["codex", "--model", "gpt-6.3-astra"])
        self.assertNotIn("exec", argv)
        flags = [argv[i + 1] for i, a in enumerate(argv) if a == "-c"]
        instr = next(f for f in flags if f.startswith("developer_instructions="))
        self.assertEqual(tomllib.loads("v = " + instr.split("=", 1)[1])["v"], 'say "hi"\nthen work')
        self.assertIn("mcp_servers.agent_hopper.tool_timeout_sec=21600", flags)
        self.assertIn('mcp_servers.agent_hopper.default_tools_approval_mode="approve"', flags)
        self.assertEqual(argv[argv.index("--sandbox") + 1], "read-only")

    def test_qwen(self):
        argv = qwen.QwenProvider().interactive_command(instructions="x", mcp_servers=[self.SERVER]).argv
        self.assertEqual(argv[:3], ["qwen", "--append-system-prompt", "x"])
        allowed = [argv[i + 1] for i, a in enumerate(argv) if a == "--allowed-tools"]
        self.assertEqual(allowed, ["mcp__agent_hopper__dispatch", "mcp__agent_hopper__quota"])

    def test_providers_without_support(self):
        from agent_hopper.providers.antigravity import AntigravityProvider
        from agent_hopper.providers.muse import MuseProvider
        for p in (AntigravityProvider(), MuseProvider()):
            self.assertIsNone(p.interactive_command(instructions="x", mcp_servers=[]))


class ServerProcessTests(unittest.TestCase):
    def test_real_server_lists_tools(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d, "agent-hopper.toml")
            path.write_text(CFG)
            spec = reception.server_spec(path, Path(d))
            env = {**os.environ, **dict(spec.env)}
            with JsonRpcStdioClient([spec.command, *spec.args], cwd=d,
                                    popen=lambda *a, **k: subprocess.Popen(*a, env=env, **k)) as client:
                client.request("initialize", {"protocolVersion": "2025-06-18"})
                tools = client.request("tools/list")["tools"]
        self.assertEqual([t["name"] for t in tools], ["dispatch", "quota"])


if __name__ == "__main__":
    unittest.main()
