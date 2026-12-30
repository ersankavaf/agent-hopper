from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

from agent_hopper.config import AgentSpec, HandoverRules, RoleConfig
from agent_hopper.handover import (
    OK,
    SWITCH,
    WRAP_UP,
    WRAP_UP_PROMPT,
    Activity,
    Handoff,
    HandoverRunner,
    decide,
    prompt_from_handoff_file,
)
from agent_hopper.providers import claude
from agent_hopper.providers.base import Provider
from agent_hopper.quota import FIVE_HOUR, WEEKLY, QuotaReport, QuotaWindow
from agent_hopper.run import TOOL_CALL, TOOL_RESULT, AgentEvent, JsonlAgentRun, shorten

RULES = HandoverRules(wrap_up_remaining=0.05, switch_remaining=0.03)


def report(used5=0.1, used7=0.1, blocked=False, provider="p"):
    return QuotaReport(provider, windows=[QuotaWindow(FIVE_HOUR, "5h", used5), QuotaWindow(WEEKLY, "weekly", used7)],
                       blocked=blocked)


def init(session="s1"):
    return {"type": "system", "subtype": "init", "session_id": session, "model": "m"}


def quota_line(used):
    return {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "unifiedWindows": {
        "five_hour": {"utilization": used, "status": "allowed"}}}}


def write_call(path):
    return {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": "t1", "name": "Write", "input": {"file_path": path}}]}}


def say(text):
    return {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}


def done(text="done", ok=True, session="s1"):
    return {"type": "result", "subtype": "success" if ok else "error_during_execution", "is_error": not ok,
            "result": text, "session_id": session}


class FakeProvider(Provider):
    """Runs canned Claude-format streams in a real child process."""

    display_name = "Fake"

    def __init__(self, name, scripts, quotas=None, sleep_after=None):
        super().__init__()
        self.name = name
        self.scripts = list(scripts)  # one list of lines per run() call
        self.quotas = list(quotas or [report(provider=name)])
        self.sleep_after = sleep_after or {}  # run index -> seconds to sleep after the lines
        self.requests = []

    def read_quota(self, *, allow_spend=False):
        return self.quotas.pop(0) if len(self.quotas) > 1 else self.quotas[0]

    def run(self, request):
        index = len(self.requests)
        self.requests.append(request)
        lines = self.scripts[index]
        pause = self.sleep_after.get(index, 0)
        code = ("import json,time\n"
                f"for l in {json.dumps([json.dumps(x) for x in lines])}:\n"
                "    print(l, flush=True); time.sleep(0.02)\n"
                f"time.sleep({pause})\n")
        return JsonlAgentRun(self.name, [sys.executable, "-c", code], claude.parse_stream_line,
                             cwd=request.workdir, timeout=request.timeout)


def role(*providers):
    specs = [AgentSpec(p, "m", "low") for p in providers]
    return RoleConfig("lead", specs[0], specs[1:])


class DecideTests(unittest.TestCase):
    def test_levels(self):
        self.assertEqual(decide(report(0.5), RULES).level, OK)
        self.assertEqual(decide(report(0.96), RULES).level, WRAP_UP)  # 4% left
        self.assertEqual(decide(report(0.98), RULES).level, SWITCH)   # 2% left
        self.assertEqual(decide(report(blocked=True), RULES).level, SWITCH)
        self.assertEqual(decide(None, RULES).level, OK)
        self.assertEqual(decide(QuotaReport("p", error="x"), RULES).level, OK)

    def test_fullest_watched_window_decides(self):
        d = decide(report(0.1, 0.97), RULES)
        self.assertEqual((d.level, d.window), (SWITCH, WEEKLY))
        only_5h = HandoverRules(0.05, 0.03, windows=["five_hour"])
        self.assertEqual(decide(report(0.1, 0.97), only_5h).level, OK)


class HandoffTests(unittest.TestCase):
    def test_activity_and_mechanical_note(self):
        a = Activity()
        a.add(AgentEvent(TOOL_CALL, "Write /w/a.py", {"name": "Write", "input": {"file_path": "/w/a.py"}}))
        a.add(AgentEvent(TOOL_RESULT, "update b.md", {"name": "file_change", "changes": [{"path": "b.md"}]}))
        h = Handoff("build it", "lead", AgentSpec("claude", "opus"), AgentSpec("codex"), "2% left", None, a)
        self.assertEqual(a.files, ["/w/a.py", "b.md"])
        self.assertIn("/w/a.py", h.effective_note)
        self.assertIn("no quota left", h.effective_note)

    def test_commands_and_the_last_check_are_recorded(self):
        a = Activity()
        for i, (cmd, ok, code, out) in enumerate([("python3 -m unittest", False, 1, "x" * 5000 + "\nFAILED (failures=2)"),
                                                  ("ls", True, 0, "a.py")]):
            a.add(AgentEvent(TOOL_CALL, cmd, {"name": "shell", "input": {"command": cmd}, "id": f"c{i}"}))
            a.add(AgentEvent(TOOL_RESULT, shorten(out), {"id": f"c{i}", "ok": ok, "exit_code": code}))
        a.add(AgentEvent(TOOL_CALL, "sleep", {"name": "Bash", "input": {"command": "sleep 9"}, "id": "c9"}))
        note = Handoff("t", "lead", AgentSpec("a"), None, "", "my note", a, git_status=" M a.py",
                       git_head="abc123 Start").full_note
        self.assertTrue(note.startswith("my note"))
        self.assertIn("The last check it ran, `python3 -m unittest`: failed (exit code 1)", note)
        self.assertIn("FAILED (failures=2)", note)  # the end of a long output is where the result is
        self.assertIn("`sleep 9`: no result seen", note)
        self.assertIn(" M a.py", note)
        self.assertIn("abc123 Start", note)

    def test_changes_without_a_check_are_named(self):
        a = Activity()
        a.add(AgentEvent(TOOL_CALL, "", {"name": "Write", "input": {"file_path": "a.py"}}))
        self.assertIn("No test or other check was seen", Handoff("t", "l", AgentSpec("a"), None, "", "n", a).full_note)

    def test_saved_file_round_trips_into_a_prompt(self):
        h = Handoff("Add a login page.", "lead", AgentSpec("claude", "opus"), None, "4% left",
                    "## Goal\nlogin\n## Next immediate step\nwrite the form", Activity(), "s9")
        with tempfile.TemporaryDirectory() as d:
            path = h.save(Path(d))
            self.assertTrue(path.is_relative_to(Path(d) / ".agent-hopper" / "handoffs"))
            text = path.read_text()
        self.assertIn("session `s9`", text)
        prompt = prompt_from_handoff_file(text)
        self.assertIn("Add a login page.", prompt)
        self.assertIn("write the form", prompt)
        self.assertIn("claude opus", prompt)


class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.workdir = Path(self.tmp.name)
        self.notices = []

    def tearDown(self):
        self.tmp.cleanup()

    def runner(self, providers, names=None, **kw):
        kw.setdefault("poll_interval", 30)
        return HandoverRunner(role(*(names or providers)), RULES, providers, workdir=self.workdir,
                              on_notice=self.notices.append, **kw)

    def test_no_handover_when_quota_is_fine(self):
        a = FakeProvider("a", [[init(), quota_line(0.2), done("all good")]])
        chain = self.runner({"a": a, "b": FakeProvider("b", [])}, ["a", "b"]).run("task")
        self.assertTrue(chain.ok)
        self.assertEqual(chain.final_text, "all good")
        self.assertEqual(chain.handoffs, [])

    def test_wrap_up_asks_for_a_note_then_switches(self):
        a = FakeProvider("a", [
            [init("sa"), write_call(str(self.workdir / "x.py")), quota_line(0.96), say("still going")],
            [init("sa"), done("## Goal\nship it\n## Next immediate step\nadd tests", session="sa")],
        ], sleep_after={0: 30})  # would keep running for 30s if not stopped
        b = FakeProvider("b", [[init("sb"), done("finished by b", session="sb")]])
        chain = self.runner({"a": a, "b": b}, ["a", "b"]).run("Build the thing")

        self.assertTrue(chain.ok)
        self.assertEqual(chain.final_text, "finished by b")
        self.assertEqual(chain.attempts[0].stopped.level, WRAP_UP)
        self.assertLess(chain.attempts[0].result.duration_s, 10)  # was cancelled, not waited out
        note_req = a.requests[1]
        self.assertEqual((note_req.resume, note_req.access, note_req.prompt), ("sa", "read-only", WRAP_UP_PROMPT))
        self.assertIn("add tests", b.requests[0].prompt)
        self.assertIn("Build the thing", b.requests[0].prompt)
        text = chain.handoffs[0].read_text()
        self.assertIn("add tests", text)
        self.assertIn(str(self.workdir / "x.py"), text)  # recorded even though the note omits it
        self.assertIn(str(self.workdir / "x.py"), b.requests[0].prompt)  # and the next agent reads it too

    def test_switch_zone_builds_the_note_without_asking(self):
        a = FakeProvider("a", [[init(), write_call("/w/y.py"), quota_line(0.99), say("x")]], sleep_after={0: 30})
        b = FakeProvider("b", [[init("sb"), done("ok")]])
        chain = self.runner({"a": a, "b": b}, ["a", "b"]).run("task")
        self.assertTrue(chain.ok)
        self.assertEqual(len(a.requests), 1)  # no note request
        self.assertIn("/w/y.py", b.requests[0].prompt)
        self.assertIn("no quota left", b.requests[0].prompt)

    def test_low_quota_before_start_skips_the_agent(self):
        a = FakeProvider("a", [], quotas=[report(blocked=True, provider="a")])
        b = FakeProvider("b", [[init(), done("b did it")]])
        chain = self.runner({"a": a, "b": b}, ["a", "b"]).run("task")
        self.assertTrue(chain.ok)
        self.assertEqual(a.requests, [])
        self.assertIsNotNone(chain.attempts[0].skipped)
        self.assertEqual(b.requests[0].prompt, "task")  # nothing to hand over

    def test_fallbacks_fill_in_until_the_primary_has_quota_again(self):
        # a is out for the first task, so b takes it; the next task goes to a again.
        a = FakeProvider("a", [[init("sa"), done("a is back")]],
                         quotas=[report(blocked=True, provider="a"), report(blocked=True, provider="a"),
                                 report(provider="a")])
        b = FakeProvider("b", [[init("sb"), done("b one")], [init("sb2"), done("b two")]])
        c = FakeProvider("c", [])
        runner = self.runner({"a": a, "b": b, "c": c}, ["a", "b", "c"])
        self.assertEqual(runner.run("one").final_text, "b one")
        self.assertEqual(runner.run("two").final_text, "b two")
        self.assertEqual(runner.run("three").final_text, "a is back")
        self.assertEqual((len(a.requests), len(b.requests), c.requests), (1, 2, []))
        self.assertTrue(any("its fallback b" in n for n in self.notices))

    def test_any_fallback_in_the_list_can_take_over(self):
        out = [report(blocked=True, provider=n) for n in "ab"]
        a, b = FakeProvider("a", [], quotas=[out[0]]), FakeProvider("b", [], quotas=[out[1]])
        c = FakeProvider("c", [[init(), done("third in line")]])
        chain = self.runner({"a": a, "b": b, "c": c}, ["a", "b", "c"]).run("task")
        self.assertEqual(chain.final_text, "third in line")

    def test_a_follow_up_resumes_the_fallback_that_did_the_work(self):
        a = FakeProvider("a", [], quotas=[report(blocked=True, provider="a")])
        b = FakeProvider("b", [[init("sb"), done("fixed")]])
        sessions = []
        runner = self.runner({"a": a, "b": b}, ["a", "b"], on_session=lambda spec, sid: sessions.append((spec, sid)))
        chain = runner.run("fix it too", resume=(AgentSpec("b", "m", "low"), "sb"))
        self.assertTrue(chain.ok)
        self.assertEqual((b.requests[0].resume, b.requests[0].prompt), ("sb", "fix it too"))
        self.assertEqual(sessions, [(AgentSpec("b", "m", "low"), "sb")])

    def test_another_agent_gets_a_note_instead_of_the_session(self):
        # b did the earlier work; a has quota again and cannot open b's session.
        a = FakeProvider("a", [[init("sa"), done("ok")]])
        b = FakeProvider("b", [])
        chain = self.runner({"a": a, "b": b}, ["a", "b"]).run("fix it too", resume=(AgentSpec("b", "m", "low"), "sb"))
        self.assertTrue(chain.ok)
        self.assertIsNone(a.requests[0].resume)
        self.assertIn("b m effort=low did in a session you cannot see", a.requests[0].prompt)
        self.assertIn("has quota again", a.requests[0].prompt)
        self.assertTrue(a.requests[0].prompt.endswith("fix it too"))
        # and the other way round: the session's owner is out of quota
        a2 = FakeProvider("a", [], quotas=[report(blocked=True, provider="a")])
        b2 = FakeProvider("b", [[init("sb"), done("ok")]])
        self.runner({"a": a2, "b": b2}, ["a", "b"]).run("go on", resume="sa")
        self.assertIsNone(b2.requests[0].resume)
        self.assertIn("it is not available now", b2.requests[0].prompt)

    def test_exhausted_at_the_end_hands_over(self):
        a = FakeProvider("a", [[init(), done("Claude usage limit reached.", ok=False)]])
        b = FakeProvider("b", [[init(), done("ok")]])
        chain = self.runner({"a": a, "b": b}, ["a", "b"]).run("task")
        self.assertTrue(chain.ok)
        self.assertEqual(len(chain.handoffs), 1)

    def test_real_failure_does_not_hand_over(self):
        a = FakeProvider("a", [[init(), done("syntax error in your request", ok=False)]])
        b = FakeProvider("b", [])
        chain = self.runner({"a": a, "b": b}, ["a", "b"]).run("task")
        self.assertFalse(chain.ok)
        self.assertFalse(chain.out_of_quota)
        self.assertEqual(b.requests, [])

    def test_polls_quota_for_providers_that_do_not_stream_it(self):
        a = FakeProvider("a", [[init(), say("working")], [init(), done("note")]],
                         quotas=[report(0.5, provider="a"), report(0.96, provider="a")], sleep_after={0: 30})
        b = FakeProvider("b", [[init(), done("ok")]])
        chain = self.runner({"a": a, "b": b}, ["a", "b"], poll_interval=0.3).run("task")
        self.assertTrue(chain.ok)
        self.assertEqual(chain.attempts[0].stopped.level, WRAP_UP)

    def test_everyone_out_of_quota(self):
        a = FakeProvider("a", [[init(), done("usage limit reached", ok=False)]])
        b = FakeProvider("b", [[init(), done("usage limit reached", ok=False)]])
        chain = self.runner({"a": a, "b": b}, ["a", "b"]).run("task")
        self.assertFalse(chain.ok)
        self.assertTrue(chain.out_of_quota)
        self.assertEqual(len(chain.handoffs), 2)
        self.assertIn("--from-handoff", self.notices[-1])


if __name__ == "__main__":
    unittest.main()
