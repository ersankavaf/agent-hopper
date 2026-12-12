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
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from agent_hopper import cli, mcpserver, orchestrator, reception, status
from agent_hopper.providers import claude, codex
from agent_hopper.providers.base import StatusLine
from agent_hopper.quota import QuotaReport, QuotaWindow

from tests.test_handover import FakeProvider, done, init
from tests.test_reception import cfg

SRC = str(Path(__file__).resolve().parent.parent / "src")


class TempDir(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.workdir = Path(self.tmp.name)
        self.quota_path = self.workdir / "quota.json"

    def tearDown(self):
        self.tmp.cleanup()


class JobBoardTests(TempDir):
    def test_lifecycle_and_throttled_updates_reach_the_file(self):
        board = status.JobBoard(self.workdir)
        job = board.start("lead", "make   it\nstable")
        job.update(agent="codex gpt-6.3-astra (high)", step="💻 shell rg mean")  # within the throttle window
        time.sleep(0.8)  # the timer writes the skipped update
        [data] = board.jobs()
        self.assertEqual((data["role"], data["state"], data["task"]), ("lead", "running", "make it stable"))
        self.assertEqual(data["agent"], "codex gpt-6.3-astra (high)")
        self.assertEqual(data["step"], "💻 shell rg mean")
        job.finish("done")
        self.assertEqual(board.jobs()[0]["state"], "done")

    def test_a_running_job_of_a_dead_process_is_stopped(self):
        board = status.JobBoard(self.workdir)
        job = board.start("mid", "x")
        dead = subprocess.run([sys.executable, "-c", "import os; print(os.getpid())"], capture_output=True, text=True)
        job.data["pid"] = int(dead.stdout)
        job.finish("running")  # write the dead pid
        self.assertEqual(board.jobs()[0]["state"], "stopped")

    def test_old_finished_jobs_are_pruned(self):
        board = status.JobBoard(self.workdir)
        for i in range(status.KEEP_FINISHED + 4):
            job = board.start("simple", f"job {i}")
            job.data["started"] = i
            job.finish("done")
        board.start("simple", "one more")
        self.assertLessEqual(len(board.jobs()), status.KEEP_FINISHED + 1)


class QuotaCacheTests(TempDir):
    def test_save_keeps_the_last_good_reading_over_an_error(self):
        good = QuotaReport("claude", windows=[QuotaWindow("five_hour", "5h session", 0.3)])
        status.save_quota([good], self.quota_path)
        status.save_quota([QuotaReport("claude", error="timeout"), QuotaReport("qwen", error="no quota")],
                          self.quota_path)
        data = status.load_quota(self.quota_path)
        self.assertEqual(data["claude"]["windows"][0]["used"], 0.3)
        self.assertEqual(data["qwen"]["error"], "no quota")

    def test_live_limits(self):
        self.assertEqual([w["used"] for w in status.live_claude(
            {"rate_limits": {"five_hour": {"used_percentage": 34}, "seven_day": {"used_percentage": 55}}})],
            [0.34, 0.55])
        self.assertIsNone(status.live_claude({}))
        snap = {"account": {"rate_limits": [{"limit_id": "codex", "primary_limit": {"used_percent": 13.0,
                                                                                    "window_minutes": 300},
                                             "secondary_limit": {"used_percent": 18.0,
                                                                 "window_minutes": 10080}}]}}
        self.assertEqual([(w["id"], w["used"]) for w in status.live_codex(snap)],
                         [("five_hour", 0.13), ("weekly", 0.18)])
        self.assertIsNone(status.live_codex({}))

    def test_refresh_thread_writes_the_cache(self):
        provider = FakeProvider("claude", [])
        provider.read_quota = lambda **kw: QuotaReport("claude", windows=[QuotaWindow("weekly", "wk", 0.5)])
        stop = threading.Event()
        with mock.patch.object(status, "QUOTA_CACHE", self.quota_path), \
                mock.patch.object(status.save_quota, "__defaults__", (self.quota_path,)):
            thread = status.refresh_quota_forever({"claude": provider}, interval=60, stop=stop)
            for _ in range(50):
                if self.quota_path.exists():
                    break
                time.sleep(0.05)
            stop.set()
            thread.join(2)
        self.assertEqual(status.load_quota(self.quota_path)["claude"]["windows"][0]["used"], 0.5)


class BuildTests(TempDir):
    def text(self, **kw):
        built = status.build(cfg(), self.workdir, quota_path=self.quota_path, **kw)
        return status.to_ansi(built, color=False).splitlines()

    def test_team_quota_and_no_jobs(self):
        status.save_quota([QuotaReport("codex", windows=[QuotaWindow("five_hour", "5h", 0.1),
                                                         QuotaWindow("weekly", "weekly", 0.2)])], self.quota_path)
        lines = self.text(live={"claude": [{"id": "five_hour", "label": "5h", "used": 0.97}]})
        self.assertEqual(lines[0], "🐇 agent-hopper  💁 haiku  🧠 gpt-6.3-astra  ⚡ haiku")
        self.assertIn("claude 5h 97%", lines[1])  # live limits from the CLI win
        self.assertIn("codex 5h 10% wk 20%", lines[1])
        self.assertIn("no jobs yet", lines[2])

    def test_running_job_with_a_delegated_subtask(self):
        board = status.JobBoard(self.workdir)
        lead = board.start("lead", "stabilise the walker")
        lead.data.update(agent="codex gpt-6.3-astra (high)", step="🤝 delegate → simple: cut the clip")
        lead.finish("running")
        sub = board.start("simple", "cut the clip", parent=lead.data["id"])
        sub.data.update(agent="claude haiku (low)", step="💻 Bash ffmpeg -t 1 clip.mp4")
        sub.finish("running")
        lines = self.text()
        self.assertTrue(lines[2].startswith("⏳ 🧠 lead · codex gpt-6.3-astra (high) · "))
        self.assertIn("🤝 delegate → simple: cut the clip", lines[2])
        self.assertTrue(lines[3].startswith("   ↳ ⏳ ⚡ simple · claude haiku (low)"))
        self.assertIn("ffmpeg", lines[3])

    def test_last_finished_job(self):
        job = status.JobBoard(self.workdir).start("simple", "cut the clip")
        job.finish("done")
        self.assertIn("✅ ⚡ simple · done 0s ago · cut the clip", self.text()[2])

    def test_codex_tree(self):
        tree = status.to_codex_tree(status.build(cfg(), self.workdir, quota_path=self.quota_path))
        self.assertEqual(tree["type"], "col")
        self.assertEqual(len(tree["children"]), 3)
        first = tree["children"][0]["children"][0]
        self.assertEqual(first["props"]["color"], "#ff87ff")
        self.assertLess(len(json.dumps(tree)), 64 * 1024)


class McpServerTests(unittest.TestCase):
    def test_resource_reads_are_answered_while_a_tool_call_runs(self):
        release = threading.Event()

        def slow(args, progress):
            release.wait(5)
            return True, "job done"

        tool = mcpserver.Tool({"name": "work", "description": "", "inputSchema": {"type": "object"}}, slow)
        res = mcpserver.Resource("ui://x/status", "status", lambda params: json.dumps({"seen": params.get("_meta")}))
        r_in, w_in = os.pipe()
        r_out, w_out = os.pipe()
        stdin, stdout = os.fdopen(r_in), os.fdopen(w_out, "w")
        server = threading.Thread(target=mcpserver.serve, args=([tool],),
                                  kwargs={"stdin": stdin, "stdout": stdout, "resources": [res]}, daemon=True)
        server.start()
        writer, reader = os.fdopen(w_in, "w"), os.fdopen(r_out)
        try:
            def send(msg):
                writer.write(json.dumps({"jsonrpc": "2.0", **msg}) + "\n")
                writer.flush()

            send({"id": 1, "method": "tools/call", "params": {"name": "work", "arguments": {}}})
            send({"id": 2, "method": "resources/read", "params": {"uri": "ui://x/status", "_meta": {"a": 1}}})
            first = json.loads(reader.readline())
            self.assertEqual(first["id"], 2)  # answered before the slow call finished
            self.assertEqual(json.loads(first["result"]["contents"][0]["text"]), {"seen": {"a": 1}})
            release.set()
            second = json.loads(reader.readline())
            self.assertEqual((second["id"], second["result"]["content"][0]["text"]), (1, "job done"))
        finally:
            release.set()
            writer.close()
            server.join(5)
            stdout.close()
            reader.close()
            stdin.close()


class ReceptionStatusTests(TempDir):
    def test_status_tool_and_resource_for_codex(self):
        r = reception.Reception(cfg(), orchestrator.RunOptions(workdir=self.workdir), statusline=True)
        r.providers = {}
        lines = [{"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                 {"jsonrpc": "2.0", "id": 2, "method": "resources/read",
                  "params": {"uri": reception.STATUS_URI, "_meta": {"com.openai/codex-statusline-state": {
                      "account": {"rate_limits": [{"limit_id": "codex", "primary_limit": {
                          "used_percent": 42.0, "window_minutes": 300}}]}}}}}]
        out = io.StringIO()
        r.serve(refresh_quota=False, stdin=io.StringIO("".join(json.dumps(l) + "\n" for l in lines)), stdout=out)
        tools, read = [json.loads(l) for l in out.getvalue().splitlines()]
        entry = next(t for t in tools["result"]["tools"] if t["name"] == "statusline")
        self.assertEqual(entry["_meta"]["openai/ui"]["entrypoints"][0]["resourceUri"], reception.STATUS_URI)
        tree = json.loads(read["result"]["contents"][0]["text"])
        flat = json.dumps(tree, ensure_ascii=False)
        self.assertIn("42%", flat)  # Codex's own limits, live

    def test_dispatch_puts_the_job_on_the_board(self):
        r = reception.Reception(cfg(self.workdir / "agent-hopper.toml"),
                                orchestrator.RunOptions(workdir=self.workdir, poll_interval=30))
        r.providers = {"claude": FakeProvider("claude", [[init("s1"), done("ok", session="s1")]]),
                       "codex": FakeProvider("codex", [])}
        ok, _ = r.dispatch({"role": "simple", "task": "trim intro.mp4"}, lambda t: None)
        self.assertTrue(ok)
        [job] = status.JobBoard(self.workdir).jobs()
        self.assertEqual((job["role"], job["state"], job["task"]), ("simple", "done", "trim intro.mp4"))
        self.assertTrue(job["agent"].startswith("claude haiku"))


class InteractiveStatusTests(unittest.TestCase):
    STATUS = StatusLine(command="agent-hopper statusline", mcp_server="agent_hopper", mcp_tool="statusline")

    def test_claude_gets_a_session_status_line(self):
        argv = claude.ClaudeProvider().interactive_command(instructions="x", mcp_servers=[], status=self.STATUS).argv
        settings = json.loads(argv[argv.index("--settings") + 1])
        self.assertEqual(settings["statusLine"], {"type": "command", "command": "agent-hopper statusline",
                                                  "refreshInterval": 2})
        self.assertNotIn("--settings", claude.ClaudeProvider().interactive_command(
            instructions="x", mcp_servers=[]).argv)

    def test_codex_gets_the_mcp_status_line(self):
        argv = codex.CodexProvider().interactive_command(instructions="x", mcp_servers=[], status=self.STATUS).argv
        flags = [argv[i + 1] for i, a in enumerate(argv) if a == "-c"]
        self.assertIn("features.tui_extensions_statusline=true", flags)
        provider = next(f for f in flags if f.startswith("tui.status_line_provider="))
        self.assertEqual(tomllib.loads("v = " + provider.split("=", 1)[1])["v"],
                         {"server": "agent_hopper", "tool": "statusline"})

    def test_statusline_command_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "agent-hopper.toml"
            from tests.test_reception import CFG
            cfg_path.write_text(CFG)
            command = cli._statusline_command(cfg_path, Path(tmp))
            stdin = json.dumps({"rate_limits": {"five_hour": {"used_percentage": 12}}})
            res = subprocess.run(command, shell=True, input=stdin, capture_output=True, text=True, timeout=30,
                                 env={**os.environ, "NO_COLOR": "1", "XDG_CACHE_HOME": tmp})
            self.assertEqual(res.returncode, 0, res.stderr)
            lines = res.stdout.splitlines()
            self.assertTrue(lines[0].startswith("🐇 agent-hopper"))
            self.assertIn("claude 5h 12%", lines[1])


if __name__ == "__main__":
    unittest.main()
