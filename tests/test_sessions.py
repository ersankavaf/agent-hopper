from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import unittest
from pathlib import Path
from unittest import mock

from agent_hopper import chat as chat_mod
from agent_hopper import cli, config, delegate, mcpserver, orchestrator, reception, status
from agent_hopper import run as run_mod
from agent_hopper.providers import claude, codex
from agent_hopper.sessions import SessionStore

from tests.test_handover import FakeProvider, done, init, say
from tests.test_reception import CFG, cfg


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.workdir = Path(self.tmp.name)
        self.store = SessionStore(self.workdir)
        run_mod.SHUTDOWN.clear()

    def tearDown(self):
        run_mod.SHUTDOWN.clear()  # never leak a shutdown into other tests
        self.tmp.cleanup()

    def opts(self):
        return orchestrator.RunOptions(workdir=self.workdir, poll_interval=30)


class StoreTests(Base):
    def test_agents_and_receptionist(self):
        self.store.set_receptionist("claude", "r1")
        lead = cfg().roles["lead"]
        self.store.set_agent("roles", "lead", provider="codex", agent="codex gpt-6.3-astra", session_id="L1",
                             task="build")
        self.assertEqual(self.store.receptionist()["session_id"], "r1")
        self.assertEqual(self.store.resume_for("roles", lead), (lead.primary, "L1"))
        self.store.set_agent("roles", "lead", provider="codex", agent="codex x", session_id="L2")
        self.assertIsNone(self.store.resume_for("roles", lead))  # not one of the role's agents any more
        self.store.set_agent("roles", "lead", provider="codex", agent="codex x", session_id=None)
        self.assertIsNone(self.store.agent("roles", "lead"))

    def test_writers_in_parallel_keep_every_entry(self):
        def write(i):
            self.store.set_agent("subtasks", f"r{i}", provider="p", agent="a", session_id=f"s{i}")

        threads = [threading.Thread(target=write, args=(i,)) for i in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(self.store.load()["subtasks"]), 20)


class RoleSessionTests(Base):
    def run_simple(self, provider, task="cut", resume=None):
        return orchestrator.run_role(cfg(self.workdir / "agent-hopper.toml"), "simple", task,
                                     providers={"claude": provider, "codex": FakeProvider("codex", [])},
                                     opts=self.opts(), on_event=lambda *a: None, on_notice=lambda t: None,
                                     resume=resume)

    def test_session_is_recorded_and_kept_after_the_job(self):
        self.run_simple(FakeProvider("claude", [[init("s1"), done("ok", session="s1")]]))
        entry = self.store.agent("roles", "simple")
        self.assertEqual((entry["session_id"], entry["provider"], entry["task"]), ("s1", "claude", "cut"))

    def test_closing_stops_the_agent_and_keeps_its_session(self):
        provider = FakeProvider("claude", [[init("s7"), say("working")]], sleep_after={0: 30})
        result = {}
        job = threading.Thread(target=lambda: result.update(r=self.run_simple(provider)))
        job.start()
        for _ in range(100):  # wait until the agent reported its session
            if self.store.agent("roles", "simple"):
                break
            time.sleep(0.05)
        started = time.monotonic()
        run_mod.shut_down()
        job.join(15)
        self.assertLess(time.monotonic() - started, 10)  # cancelled, not waited for
        _, reviewed = result["r"]
        self.assertFalse(reviewed.chain.ok)
        [entry] = status.JobBoard(self.workdir).jobs()
        self.assertEqual(entry["state"], "interrupted")
        self.assertEqual(entry["session_id"], "s7")
        self.assertEqual(self.store.resume_for("roles", cfg().roles["simple"])[1], "s7")  # resumable

    def test_nothing_new_starts_while_closing(self):
        run_mod.shut_down()
        provider = FakeProvider("claude", [[init("s1"), done("ok")]])
        _, reviewed = self.run_simple(provider)
        self.assertFalse(reviewed.chain.ok)
        self.assertIn("interrupted", reviewed.chain.final.error)


class ReceptionResumeTests(Base):
    def test_a_new_server_continues_the_role_session(self):
        c = cfg(self.workdir / "agent-hopper.toml")
        first = reception.Reception(c, self.opts())
        first.providers = {"claude": FakeProvider("claude", [[init("s1"), done("cut", session="s1")]]),
                           "codex": FakeProvider("codex", [])}
        first.dispatch({"role": "simple", "task": "cut intro"}, lambda t: None)
        again = reception.Reception(c, self.opts())  # agent-hopper was closed and opened again
        simple = FakeProvider("claude", [[init("s1"), done("resized", session="s1")]])
        again.providers = {"claude": simple, "codex": FakeProvider("codex", [])}
        again.dispatch({"role": "simple", "task": "now resize it", "continue": True}, lambda t: None)
        self.assertEqual(simple.requests[0].resume, "s1")

    def test_a_fallback_keeps_its_session_until_the_primary_is_back(self):
        from tests.test_handover import report
        text = CFG.replace('model = "gpt-6.3-astra"', 'model = "gpt-6.3-astra"\n'
                           'fallbacks = [{ provider = "claude", model = "opus", effort = "high" }]')
        c = config.parse(tomllib.loads(text), path=self.workdir / "agent-hopper.toml")
        r = reception.Reception(c, self.opts())
        out, back = report(blocked=True, provider="codex"), report(provider="codex")
        astra = FakeProvider("codex", [[init("astra-1"), done("astra again", session="astra-1")]],
                             quotas=[out, out, back])
        opus = FakeProvider("claude", [[init("opus-1"), done("designed", session="opus-1")],
                                       [init("opus-1"), done("refined", session="opus-1")]])
        r.providers = {"codex": astra, "claude": opus}
        r.dispatch({"role": "lead", "task": "design the walker balance"}, lambda t: None)
        self.assertEqual(self.store.agent("roles", "lead")["agent"], "claude opus effort=high")
        r.dispatch({"role": "lead", "task": "also add a stumble", "continue": True}, lambda t: None)
        self.assertEqual(opus.requests[1].resume, "opus-1")  # Opus goes on in its own session
        ok, reply = r.dispatch({"role": "lead", "task": "and a get-up animation", "continue": True}, lambda t: None)
        self.assertIn("astra again", reply)  # Astra's quota is back: it takes over again
        self.assertIsNone(astra.requests[0].resume)
        self.assertIn("claude opus effort=high did in a session you cannot see", astra.requests[0].prompt)
        self.assertEqual(self.store.agent("roles", "lead")["agent"], "codex gpt-6.3-astra")

    def test_a_cut_off_job_sent_again_resumes_its_session(self):
        c = cfg(self.workdir / "agent-hopper.toml")
        cut = status.JobBoard(self.workdir).start("simple", "Run sleep 45, then create b.txt")
        cut.data.update(agent="claude haiku", session_id="cut-1")
        cut.finish("interrupted")
        r = reception.Reception(c, self.opts())
        simple = FakeProvider("claude", [[init("cut-1"), done("b.txt created", session="cut-1")],
                                         [init("n2"), done("other", session="n2")]])
        r.providers = {"claude": simple, "codex": FakeProvider("codex", [])}
        r.dispatch({"role": "simple", "task": "Run  sleep 45, then create b.txt."}, lambda t: None)
        self.assertEqual(simple.requests[0].resume, "cut-1")  # without continue: true
        self.assertTrue(simple.requests[0].prompt.startswith("agent-hopper was closed while you were working"))
        r.dispatch({"role": "simple", "task": "Run sleep 45, then create b.txt"}, lambda t: None)
        self.assertIsNone(simple.requests[1].resume)  # the job finished: sending it again starts over

    def test_a_different_task_does_not_resume_the_cut_off_job(self):
        cut = status.JobBoard(self.workdir).start("simple", "Run sleep 45, then create b.txt")
        cut.data.update(agent="claude haiku", session_id="cut-1")
        cut.finish("interrupted")
        from agent_hopper.sessions import cut_off_session
        simple = cfg().roles["simple"]
        self.assertIsNone(cut_off_session(self.workdir, simple, "Resize intro.mp4 to 720p", subtask=False))
        self.assertIsNone(cut_off_session(self.workdir, cfg().roles["lead"], "Run sleep 45, then create b.txt",
                                          subtask=False))
        self.assertEqual(cut_off_session(self.workdir, simple, "Run sleep 45, then create b.txt", subtask=False),
                         (simple.primary, "cut-1"))

    def test_resume_notes_name_the_cut_off_job(self):
        job = status.JobBoard(self.workdir).start("lead", "stabilise the walker")
        sub = status.JobBoard(self.workdir).start("simple", "cut clip", parent=job.data["id"])
        job.finish("interrupted")
        sub.finish("interrupted")
        self.store.set_agent("roles", "lead", provider="codex", agent="codex x", session_id="L1")
        notes = reception.resume_notes(cfg(), self.workdir)
        self.assertIn('- lead: "stabilise the walker" (its subtasks cut off: simple)', notes)
        self.assertIn("continue: true", notes)
        self.assertIn("Roles whose last session can be continued (continue: true): lead.", notes)


class DelegateResumeTests(Base):
    def test_continue_resumes_the_previous_subtask(self):
        c = cfg(self.workdir / "agent-hopper.toml")
        fakes = [FakeProvider("claude", [[init("sub1"), done("cut", session="sub1")]]),
                 FakeProvider("claude", [[init("sub1"), done("fixed", session="sub1")]]),
                 FakeProvider("claude", [[init("sub2"), done("fresh", session="sub2")]])]
        queue = list(fakes)
        with mock.patch("agent_hopper.registry.get", side_effect=lambda name: lambda: queue[0]):
            run = delegate.make_subtask_runner(c, self.workdir, None)
            run("simple", "cut the clip")
            queue.pop(0)
            run("simple", "fix the clip", True)
            queue.pop(0)
            run("simple", "something else")
        self.assertEqual([f.requests[0].resume for f in fakes], [None, "sub1", None])
        self.assertEqual(self.store.resume_for("subtasks", c.roles["simple"])[1], "sub2")

    def test_continue_flag_reaches_the_runner(self):
        calls = []

        def runner(role, task, continue_previous=False):
            calls.append(continue_previous)
            return True, "ok"

        lines = [{"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                  "params": {"name": "delegate", "arguments": {"role": "simple", "task": "x", "continue": True}}}]
        delegate.serve(cfg(), runner, stdin=io.StringIO("".join(json.dumps(l) + "\n" for l in lines)),
                       stdout=io.StringIO())
        self.assertEqual(calls, [True])
        self.assertIn("continue", delegate.tool_definition(cfg())["inputSchema"]["properties"])


class McpCloseTests(unittest.TestCase):
    def test_on_close_runs_when_the_client_leaves_during_a_call(self):
        stop = threading.Event()
        closed = []

        def slow(args, progress):
            stop.wait(10)
            return True, "late"

        tool = mcpserver.Tool({"name": "work", "description": "", "inputSchema": {"type": "object"}}, slow)
        line = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "work"}})
        mcpserver.serve([tool], stdin=io.StringIO(line + "\n"), stdout=io.StringIO(),
                        on_close=lambda: (closed.append(1), stop.set()))
        self.assertEqual(closed, [1])


class InteractiveResumeTests(unittest.TestCase):
    def test_claude(self):
        p = claude.ClaudeProvider()
        argv = p.interactive_command(instructions="x", mcp_servers=[], resume="abc").argv
        self.assertEqual(argv[argv.index("--resume") + 1], "abc")
        argv = p.interactive_command(instructions="x", mcp_servers=[], session_id="new-id").argv
        self.assertEqual(argv[argv.index("--session-id") + 1], "new-id")
        self.assertNotIn("--resume", argv)

    def test_codex(self):
        p = codex.CodexProvider()
        argv = p.interactive_command(instructions="x", mcp_servers=[], model="m", resume="t-1").argv
        self.assertEqual(argv[:2], ["codex", "resume"])
        self.assertEqual(argv[-1], "t-1")
        self.assertEqual(argv[argv.index("--sandbox") + 1], "read-only")
        self.assertEqual(p.interactive_command(instructions="x", mcp_servers=[], resume="last").argv[-1], "--last")
        self.assertEqual(p.interactive_command(instructions="x", mcp_servers=[]).argv[0:2], ["codex", "-c"])


class CliResumeTests(Base):
    def launch(self, *flags):
        cfg_path = self.workdir / "agent-hopper.toml"
        cfg_path.write_text(CFG)
        captured = {}

        def fake_exec(file, argv, env):
            captured["argv"] = argv
            raise SystemExit(0)

        with mock.patch.object(cli.os, "execvpe", fake_exec), mock.patch.object(cli.os, "chdir"), \
                mock.patch.object(claude.ClaudeProvider, "is_installed", lambda self: True), \
                mock.patch("sys.stderr", io.StringIO()):
            with self.assertRaises(SystemExit):
                cli.main(["--config", str(cfg_path), *flags])
        return captured["argv"]

    def test_new_session_gets_an_id_and_continue_reopens_it(self):
        with mock.patch.object(cli, "Path", wraps=Path):
            os.chdir(self.workdir)
            try:
                argv = self.launch()
                new_id = argv[argv.index("--session-id") + 1]
                self.assertEqual(self.store.receptionist(), {**self.store.receptionist(), "session_id": new_id,
                                                             "provider": "claude"})
                status.JobBoard(self.workdir).start("simple", "cut the clip").finish("interrupted")
                argv = self.launch("-c")
            finally:
                os.chdir(Path(__file__).resolve().parent.parent)
        self.assertEqual(argv[argv.index("--resume") + 1], new_id)
        prompt = argv[argv.index("--append-system-prompt") + 1]
        self.assertIn("This session was resumed", prompt)
        self.assertIn('- simple: "cut the clip"', prompt)

    def test_statusline_records_the_session_claude_reports(self):
        cfg_path = self.workdir / "agent-hopper.toml"
        cfg_path.write_text(CFG)
        command = cli._statusline_command(cfg_path, self.workdir)
        subprocess.run(command, shell=True, input=json.dumps({"session_id": "after-clear"}), text=True,
                       capture_output=True, timeout=30, env={**os.environ, "XDG_CACHE_HOME": self.tmp.name})
        self.assertEqual(self.store.receptionist()["session_id"], "after-clear")


class ChatResumeTests(Base):
    def test_save_and_restore(self):
        c = cfg(self.workdir / "agent-hopper.toml")
        first = chat_mod.Chat(c, {}, self.opts(), out=io.StringIO(), err=io.StringIO())
        first.state.history = ["user: hi\nreceptionist: hello"]
        first.state.role_sessions = {"simple": "s1"}
        first.state.last_role = "simple"
        first.save()
        again = chat_mod.Chat(c, {}, self.opts(), out=io.StringIO(), err=io.StringIO())
        self.assertTrue(again.restore())
        self.assertEqual((again.state.history, again.state.role_sessions, again.state.last_role),
                         (["user: hi\nreceptionist: hello"], {"simple": "s1"}, "simple"))


if __name__ == "__main__":
    unittest.main()
