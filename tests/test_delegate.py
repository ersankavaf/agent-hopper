from __future__ import annotations

import io
import json
import os
import tempfile
import threading
import tomllib
import unittest
from pathlib import Path

from agent_hopper import config, delegate, mcpserver, router
from agent_hopper import run as run_mod
from agent_hopper.proc import JsonRpcStdioClient
from tests.test_handover import FakeProvider, done, init, say

CFG_TEXT = """
[providers.claude]
[providers.codex]
[roles.receptionist]
provider = "claude"
model = "haiku"
[roles.lead]
provider = "claude"
model = "opus"
[roles.mid]
provider = "claude"
model = "sonnet"
[roles.simple]
provider = "codex"
model = "gpt-6-luna"
"""
CFG = config.parse(tomllib.loads(CFG_TEXT))


def rpc(*messages):
    return "".join(json.dumps(m) + "\n" for m in messages)


class ServerTests(unittest.TestCase):
    def tearDown(self):
        # The server stops running agents (run.shut_down) when stdin closes
        # while a call is still running, which depends on timing. Never let
        # that leak into other tests.
        run_mod.SHUTDOWN.clear()

    def serve(self, *messages, runner=None):
        out = io.StringIO()
        calls = []

        def fake(role, task):
            calls.append((role, task))
            return True, f"{role} did: {task}"

        delegate.serve(CFG, runner or fake, stdin=io.StringIO(rpc(*messages)), stdout=out)
        replies = [json.loads(line) for line in out.getvalue().splitlines()]
        return {r["id"]: r for r in replies}, calls

    def test_protocol(self):
        replies, calls = self.serve(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
             "params": {"name": "delegate", "arguments": {"role": "simple", "task": "rename x to y"}}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
             "params": {"name": "delegate", "arguments": {"role": "lead", "task": "x"}}},
            {"jsonrpc": "2.0", "id": 5, "method": "nope"},
        )
        self.assertEqual(replies[1]["result"]["protocolVersion"], "2025-03-26")
        tool = replies[2]["result"]["tools"][0]
        self.assertEqual(tool["name"], "delegate")
        self.assertEqual(tool["inputSchema"]["properties"]["role"]["enum"], ["mid", "simple"])
        self.assertFalse(replies[3]["result"]["isError"])
        self.assertIn("simple did: rename x to y", replies[3]["result"]["content"][0]["text"])
        self.assertTrue(replies[4]["result"]["isError"])  # lead is not delegable
        self.assertEqual(replies[5]["error"]["code"], -32601)
        self.assertEqual(calls, [("simple", "rename x to y")])

    def test_closing_stdin_mid_call_stops_the_running_calls(self):
        started, release, closed = threading.Event(), threading.Event(), []

        def slow(arguments, progress):
            started.set()
            release.wait(5)
            return "done"

        class Stdin(io.StringIO):  # the client closes stdin only once the call has started
            def __iter__(self):
                yield rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                           "params": {"name": "work", "arguments": {}}})
                started.wait(5)

        tool = mcpserver.Tool({"name": "work", "description": "", "inputSchema": {"type": "object"}}, slow)
        mcpserver.serve([tool], stdin=Stdin(), stdout=io.StringIO(),
                        on_close=lambda: (closed.append(True), release.set()))
        self.assertEqual(closed, [True])

    def test_nested_server_offers_no_tools(self):
        out = io.StringIO()
        delegate.serve(CFG, lambda r, t: (True, "x"), nested=True, stdout=out, stdin=io.StringIO(rpc(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
             "params": {"name": "delegate", "arguments": {"role": "simple", "task": "t"}}})))
        replies = {r["id"]: r for r in map(json.loads, out.getvalue().splitlines())}
        self.assertEqual(replies[1]["result"]["tools"], [])
        self.assertTrue(replies[2]["result"]["isError"])

    def test_runner_crash_is_reported_not_raised(self):
        def boom(role, task):
            raise RuntimeError("disk full")

        replies, _ = self.serve({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                 "params": {"name": "delegate", "arguments": {"role": "mid", "task": "t"}}},
                                runner=boom)
        self.assertTrue(replies[1]["result"]["isError"])
        self.assertIn("disk full", replies[1]["result"]["content"][0]["text"])

    def test_real_server_process(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d, "agent-hopper.toml")
            path.write_text(CFG_TEXT)
            spec = delegate.server_spec(path, Path(d), "read-only")
            env = {k: v for k, v in os.environ.items() if k != delegate.SUBTASK_ENV}
            env.update(dict(spec.env))
            with JsonRpcStdioClient([spec.command, *spec.args], cwd=d, popen=lambda *a, **k: __import__(
                    "subprocess").Popen(*a, env=env, **k)) as client:
                client.request("initialize", {"protocolVersion": "2025-06-18"})
                client.notify("notifications/initialized")
                tools = client.request("tools/list")["tools"]
        self.assertEqual(tools[0]["name"], "delegate")
        self.assertIn("gpt-6-luna", tools[0]["description"])

    def test_lead_instructions_name_the_roles(self):
        text = delegate.delegator_instructions(CFG, "lead")
        self.assertIn("mid:", text)
        self.assertIn("codex gpt-6-luna", text)


class RouterTests(unittest.TestCase):
    def test_parse_route(self):
        allowed = ["lead", "mid", "simple"]
        self.assertEqual(router.parse_route('{"role": "simple", "reason": "a rename"}', allowed),
                         ("simple", "a rename"))
        self.assertEqual(router.parse_route('Sure!\n```json\n{"role":"MID","reason":"x"}\n```', allowed),
                         ("mid", "x"))
        self.assertIsNone(router.parse_route('{"role": "boss"}', allowed))
        self.assertIsNone(router.parse_route("lead, I think", allowed))

    def route(self, cfg, receptionist_lines):
        receptionist = FakeProvider("claude", [receptionist_lines])
        with tempfile.TemporaryDirectory() as d:
            return router.route(cfg, "rename variable x to y in a.py", {"claude": receptionist,
                                                                          "codex": FakeProvider("codex", [])},
                                workdir=Path(d)), receptionist

    def test_receptionist_picks_a_role(self):
        r, receptionist = self.route(CFG, [init(), done('{"role": "simple", "reason": "one rename"}')])
        self.assertEqual((r.role, r.by_receptionist), ("simple", True))
        req = receptionist.requests[0]
        self.assertEqual(req.access, "read-only")
        self.assertIn("rename variable x", req.prompt)
        self.assertIn("simple:", req.prompt)

    def test_unclear_answer_goes_to_lead(self):
        r, _ = self.route(CFG, [init(), say("hmm"), done("I would pick the cheap one")])
        self.assertEqual((r.role, r.by_receptionist), ("lead", False))

    def test_no_receptionist_means_lead(self):
        cfg = config.parse(tomllib.loads(CFG_TEXT.replace("[roles.receptionist]", "[roles.x_unused]")
                                         .replace("[roles.x_unused]\nprovider = \"claude\"\nmodel = \"haiku\"\n", "")))
        r, receptionist = self.route(cfg, [])
        self.assertEqual(r.role, "lead")
        self.assertEqual(receptionist.requests, [])


if __name__ == "__main__":
    unittest.main()
