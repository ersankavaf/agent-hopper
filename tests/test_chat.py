from __future__ import annotations

import io
import json
import tempfile
import tomllib
import unittest
from pathlib import Path

from agent_hopper import config, orchestrator
from agent_hopper.chat import Chat, parse_decision
from tests.test_handover import FakeProvider, done, init

CFG = """
[providers.rec]
[providers.work]
[roles.receptionist]
provider = "rec"
[roles.lead]
provider = "work"
[roles.simple]
provider = "work"
access = "full"
"""


def reply(text, session="r1"):
    return [init(session), done(json.dumps({"action": "reply", "text": text}), session=session)]


def route(role, task, cont=False, session="r1"):
    return [init(session), done(json.dumps({"action": "route", "role": role, "task": task, "continue": cont,
                                            "reason": "test"}), session=session)]


class ParseTests(unittest.TestCase):
    def test_parse(self):
        roles = ["lead", "simple"]
        self.assertEqual(parse_decision('{"action":"reply","text":"hi"}', roles).text, "hi")
        d = parse_decision('ok ```json\n{"action":"route","role":"simple","task":"cut video","continue":true}\n```', roles)
        self.assertEqual((d.action, d.role, d.task, d.continue_previous), ("route", "simple", "cut video", True))
        self.assertIsNone(parse_decision('{"action":"route","role":"boss","task":"x"}', roles))
        self.assertIsNone(parse_decision('{"action":"route","role":"lead","task":""}', roles))
        self.assertIsNone(parse_decision("just text", roles))


class ChatTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.workdir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def chat(self, rec_scripts, work_scripts, cfg_text=CFG, lines=()):
        cfg = config.parse(tomllib.loads(cfg_text), path=self.workdir / "agent-hopper.toml")
        self.rec = FakeProvider("rec", rec_scripts)
        self.work = FakeProvider("work", work_scripts)
        self.out, self.err = io.StringIO(), io.StringIO()
        feed = iter(lines)

        def read_line(prompt):
            try:
                return next(feed)
            except StopIteration:
                raise EOFError from None

        opts = orchestrator.RunOptions(workdir=self.workdir, poll_interval=30)
        return Chat(cfg, {"rec": self.rec, "work": self.work}, opts, read_line=read_line, out=self.out, err=self.err)

    def test_reply_and_memory(self):
        chat = self.chat([reply("Merhaba!"), reply("Henüz iş yok.")], [])
        chat.handle("merhaba")
        chat.handle("ne yaptık?")
        self.assertIn("Merhaba!", self.out.getvalue())
        self.assertEqual(self.rec.requests[0].access, "read-only")
        self.assertIsNone(self.rec.requests[0].resume)
        self.assertEqual(self.rec.requests[1].resume, "r1")  # the receptionist remembers the chat
        self.assertIn("receptionist: Merhaba!", self.rec.requests[1].prompt)  # and sees recent activity
        self.assertEqual(self.work.requests, [])

    def test_route_then_follow_up_continues_the_session(self):
        chat = self.chat(
            [route("simple", "Cut the first 10s of intro.mp4"), route("simple", "Also make it 720p", cont=True)],
            [[init("s1"), done("cut done", session="s1")], [init("s1"), done("resized", session="s1")]])
        chat.handle("intro.mp4'in ilk 10 saniyesini kes")
        chat.handle("bir de 720p yap")
        first, second = self.work.requests
        self.assertEqual(first.prompt, "Cut the first 10s of intro.mp4")
        self.assertEqual(first.access, "full")  # the simple role's own access from the config
        self.assertIsNone(first.resume)
        self.assertEqual(second.resume, "s1")  # continue=true resumes the same agent
        self.assertIn("cut done", self.out.getvalue())
        self.assertIn("receptionist → simple", self.err.getvalue())
        self.assertIn("job → simple", self.rec.requests[1].prompt)  # the job result is in the history

    def test_commands(self):
        chat = self.chat([], [[init(), done("lead did it")]])
        self.assertTrue(chat.handle("/role lead"))
        chat.handle("refactor x")
        self.assertEqual(self.rec.requests, [])  # forced role skips the receptionist
        self.assertEqual(self.work.requests[0].prompt, "refactor x")
        chat.handle("/access read-only")
        self.assertEqual(chat.state.access, "read-only")
        chat.handle("/role auto")
        self.assertIsNone(chat.state.forced_role)
        chat.state.role_sessions["lead"] = "x"
        chat.handle("/clear")
        self.assertEqual(chat.state.role_sessions, {})
        self.assertEqual(chat.state.access, "read-only")  # /clear keeps the settings
        chat.handle("/nope")
        self.assertIn("unknown command", self.err.getvalue())
        chat.handle("/help")
        self.assertIn("/quota", self.out.getvalue())
        self.assertFalse(chat.handle("/exit"))

    def test_access_ceiling_applies_to_jobs(self):
        chat = self.chat([route("simple", "rm temp files")], [[init(), done("ok")]])
        chat.handle("/access read-only")
        chat.handle("geçici dosyaları sil")
        self.assertEqual(self.work.requests[0].access, "read-only")  # full is capped

    def test_plain_text_answer_is_a_reply(self):
        chat = self.chat([[init(), done("Ben resepsiyonistim.")]], [])
        chat.handle("sen kimsin")
        self.assertIn("Ben resepsiyonistim.", self.out.getvalue())

    def test_without_receptionist_everything_goes_to_lead(self):
        cfg = CFG.replace('[roles.receptionist]\nprovider = "rec"\n', "")
        chat = self.chat([], [[init(), done("first")], [init(), done("second")]], cfg_text=cfg)
        chat.handle("do a")
        chat.handle("do b")
        self.assertEqual(self.work.requests[0].prompt, "do a")
        self.assertIn("Context from earlier", self.work.requests[1].prompt)  # history travels with the task

    def test_loop_ends_on_eof(self):
        chat = self.chat([reply("hi")], [], lines=["merhaba"])
        self.assertEqual(chat.loop(), 0)
        self.assertIn("agent-hopper", self.out.getvalue())
        self.assertIn("hi", self.out.getvalue())


if __name__ == "__main__":
    unittest.main()
