from __future__ import annotations

import json
import shlex
import subprocess
import sys
import tempfile
import threading
import tomllib
import unittest
from pathlib import Path
from unittest import mock

from agent_hopper import config, front, impact, orchestrator
from agent_hopper.pair import Pair, PairStore
from agent_hopper.providers import claude, codex
from tests.test_handover import FakeProvider, done, init, report

CFG = """
[providers.a]
[providers.b]
[roles.lead]
provider = "a"
model = "big"
partner = { provider = "b", model = "huge" }
access = "full"
"""


def answer(text, session="b1"):
    return [init(session), done(text, session=session)]


class FrontTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.workdir = Path(self.tmp.name)
        self.cfg = config.parse(tomllib.loads(CFG), path=self.workdir / "agent-hopper.toml")
        self.opts = orchestrator.RunOptions(workdir=self.workdir, poll_interval=30, track=False)

    def tearDown(self):
        for desk in getattr(self, "desks", []):
            for thread in desk.threads:
                thread.join(timeout=10)
        self.tmp.cleanup()

    def hook_pair(self):
        return Pair(self.cfg, {}, self.opts)  # what the hook process builds

    def desk(self, a, b):
        d = front.Desk(self.cfg, self.opts, "a")
        d.providers.clear()
        d.providers.update({"a": a, "b": b})
        d.pair.providers = d.providers
        self.desks = [*getattr(self, "desks", []), d]
        return d

    def prompt(self, text, session="s-front"):
        return front.on_prompt(self.hook_pair(), "a", {"prompt": text, "session_id": session})

    def run_inbox(self, desk):
        stop = threading.Event()
        t = threading.Thread(target=desk.watch_inbox, args=(stop,), daemon=True)
        t.start()
        return stop

    def test_prompt_hook_records_the_message_and_hands_it_to_the_partner(self):
        out = self.prompt("hız profilini incele")
        ctx = out["hookSpecificOutput"]["additionalContext"]
        self.assertIn("b huge", ctx)
        self.assertIn("partner_proposal", ctx)
        store = PairStore(self.workdir)
        self.assertEqual(store.turns()[-1]["user"], "hız profilini incele")
        self.assertEqual(store.load_state()["a"]["session"], "s-front")  # the lead's own session
        self.assertEqual(len(list((self.workdir / front.INBOX).glob("*.json"))), 1)

    def test_the_clis_own_notices_stay_in_the_turn_under_way(self):
        self.prompt("hız profilini incele")
        for notice in ('<task-notification>\n<task-id>b1</task-id>\n<status>completed</status>\n</task-notification>',
                       '<agent-message from="a9d6">\n[Subagent hand-back] The text below is the final report\n'
                       '</agent-message>'):
            self.assertEqual(self.prompt(notice), {})
        store = PairStore(self.workdir)
        self.assertEqual([t["user"] for t in store.turns()], ["hız profilini incele"])
        self.assertEqual(len(list((self.workdir / front.INBOX).glob("*.json"))), 1)  # the partner got one message
        self.prompt('<pasted_content id="d1">\nkendi yapıştırdığım metin\n</pasted_content>')  # the user's own
        self.assertEqual(len(store.turns()), 2)

    def test_a_notice_does_not_reset_what_the_checks_compare_with(self):
        with mock.patch.object(front.checks_mod, "head", side_effect=["base-1", "base-2"]):
            self.prompt("x")
            self.prompt("<task-notification>\n<status>completed</status>\n</task-notification>")
        self.assertEqual(front._load_checks(self.hook_pair())["base"], "base-1")

    def test_auto_a_notice_leaves_the_partners_research_alone(self):
        self.cfg.roles["lead"].partner_when = "auto"
        b = FakeProvider("b", [answer("Partner view.")])
        desk = front.Desk(self.cfg, self.opts, "a")
        desk.providers["b"] = desk.pair.providers["b"] = b
        self.prompt("yeni bir araştırma")
        ok, _ = desk.t_start({"message": "yeni bir araştırma"}, lambda text: None)
        self.assertTrue(ok)
        self.prompt('<agent-message from="x">\n[Subagent hand-back] report\n</agent-message>')
        ok, text = desk.t_proposal({}, lambda text: None)
        self.assertTrue(ok, text)
        self.assertIn("Partner view.", text)

    def test_solo_stays_with_the_lead(self):
        out = self.prompt("solo: sadece sen bak")
        self.assertIn("alone", out["hookSpecificOutput"]["additionalContext"])
        self.assertFalse(list((self.workdir / front.INBOX).glob("*.json")))
        self.assertTrue(PairStore(self.workdir).turns()[-1]["solo"])

    def test_stop_hook_keeps_the_reply(self):
        self.prompt("x")
        front.on_stop(self.hook_pair(), {"last_assistant_message": "Önerim: A."})
        self.assertEqual(PairStore(self.workdir).turns()[-1]["answer"], "Önerim: A.")

    def test_partner_thinks_discusses_and_checks(self):
        a = FakeProvider("a", [])
        b = FakeProvider("b", [answer('Use WAL.\n\n{"discuss": true, "act": false}'),
                               answer("I agree, but test the lock."),
                               answer("## Verdict\napprove\n\n## My reading of the results\n12 ms faster.")])
        desk = self.desk(a, b)
        stop = self.run_inbox(desk)
        try:
            self.prompt("veritabanı yavaş, ne yapalım?")
            ok, text = desk.t_proposal({}, lambda t: None)
        finally:
            stop.set()
        self.assertTrue(ok)
        self.assertEqual(text, "Use WAL.")  # without its JSON line
        first = b.requests[0]
        self.assertEqual(first.access, "read-only")
        self.assertIn("veritabanı yavaş", first.prompt)
        self.assertIn("a big", first.system_prompt)  # it knows who leads

        ok, text = desk.t_discuss({"text": "I propose WAL plus an index."}, lambda t: None)
        self.assertEqual(text, "I agree, but test the lock.")
        self.assertEqual(b.requests[1].resume, "b1")  # its own session
        self.assertIn("WAL plus an index", b.requests[1].prompt)

        ok, text = desk.t_check({"report": "Ran bench.py: 40 ms -> 28 ms. Files: out/bench.csv"}, lambda t: None)
        self.assertIn("12 ms faster", text)
        check = b.requests[2]
        self.assertEqual(check.access, "full")  # it may run the checks itself
        self.assertIn("out/bench.csv", check.prompt)
        self.assertIn("veritabanı yavaş", check.prompt)  # the task defaults to the user's message
        self.assertIn("Work report", PairStore(self.workdir).turns()[-1]["notes"][-2])
        self.assertIn("12 ms faster", PairStore(self.workdir).turns()[-1]["notes"][-1])

    def test_partner_out_of_quota(self):
        a = FakeProvider("a", [])
        b = FakeProvider("b", [], quotas=[report(blocked=True, provider="b")])
        desk = self.desk(a, b)
        stop = self.run_inbox(desk)
        try:
            self.prompt("x")
            ok, text = desk.t_proposal({}, lambda t: None)
        finally:
            stop.set()
        self.assertFalse(ok)
        self.assertIn("unavailable", text)
        self.assertEqual(PairStore(self.workdir).load_state()["b"]["out"], "out of quota")

    def test_partner_catches_up_on_what_it_missed(self):
        self.prompt("solo: README'yi düzelt")
        front.on_stop(self.hook_pair(), {"last_assistant_message": "README düzeltildi."})
        a = FakeProvider("a", [])
        b = FakeProvider("b", [answer("ok")])
        desk = self.desk(a, b)
        stop = self.run_inbox(desk)
        try:
            self.prompt("şimdi testleri ekleyelim mi?")
            desk.t_proposal({}, lambda t: None)
        finally:
            stop.set()
        missed = b.requests[0].prompt
        self.assertIn("README'yi düzelt", missed)
        self.assertIn("README düzeltildi.", missed)
        self.assertIn("şimdi testleri", missed)

    def test_partner_start_without_a_hook(self):
        b = FakeProvider("b", [answer("Plan B.")])
        desk = self.desk(FakeProvider("a", []), b)
        ok, _ = desk.t_start({"message": "yeni özellik"}, lambda t: None)
        self.assertTrue(ok)
        ok, text = desk.t_proposal({}, lambda t: None)
        self.assertEqual(text, "Plan B.")

    def auto(self):
        self.cfg.roles["lead"].partner_when = "auto"

    def test_auto_leaves_the_partner_out_until_the_lead_asks(self):
        self.auto()
        ctx = self.prompt("düzelt")["hookSpecificOutput"]["additionalContext"]
        self.assertIn("has not seen", ctx)
        self.assertFalse(list((self.workdir / front.INBOX).glob("*.json")))
        b = FakeProvider("b", [answer("Plan B."), answer("ok")])
        desk = self.desk(FakeProvider("a", []), b)
        ok, text = desk.t_proposal({}, lambda t: None)
        self.assertFalse(ok)
        self.assertIn("partner_start", text)
        self.assertEqual(b.requests, [])
        self.assertTrue(desk.t_start({"message": "a paraphrase that gives my view away"}, lambda t: None)[0])
        self.assertEqual(desk.t_proposal({}, lambda t: None), (True, "Plan B."))
        self.assertIn("düzelt", b.requests[0].prompt)  # the user's own words
        self.assertNotIn("gives my view away", b.requests[0].prompt)
        self.assertEqual(len(PairStore(self.workdir).turns()), 1)
        self.prompt("ayrıca testleri de çalıştır")  # a line added while the work goes on
        ok, text = desk.t_proposal({}, lambda t: None)
        self.assertTrue(ok)  # the research is not thrown away...
        self.assertIn("Plan B.", text)
        self.assertIn("> ayrıca testleri de çalıştır", text)  # ...and the lead is told what the partner has not seen
        self.assertIn("partner_start", text)

    def test_auto_obeys_the_users_prefixes(self):
        self.auto()
        self.prompt("pair: tasarla")
        self.assertEqual(len(list((self.workdir / front.INBOX).glob("*.json"))), 1)
        self.prompt("solo: bak")
        ok, text = self.desk(FakeProvider("a", []), FakeProvider("b", [])).t_start({"message": "bak"}, lambda t: None)
        self.assertFalse(ok)
        self.assertIn("alone", text)

    def test_auto_instructions(self):
        self.auto()
        pair = Pair(self.cfg, {}, self.opts)
        for hooks in (True, False):
            text = front.instructions(pair, pair.a, hooks=hooks)
            self.assertIn("you decide, for each message", text)
            self.assertNotIn("goes to your partner automatically", text)

    def test_the_check_runs_in_a_new_session_and_the_discussion_hears_of_it(self):
        b = FakeProvider("b", [answer("Plan.", "b1"), answer("## Verdict\nrevise: 1. off by one", "b2"),
                               answer("Right.", "b1"), answer("approve", "b3")])
        desk = self.desk(FakeProvider("a", []), b)
        self.prompt("yap")
        desk.t_proposal({}, lambda t: None)
        desk.t_check({"report": "done"}, lambda t: None)
        desk.t_discuss({"text": "No, the range is inclusive."}, lambda t: None)
        desk.t_check({"report": "done again"}, lambda t: None)
        self.assertEqual([r.resume for r in b.requests], [None, None, "b1", None])
        self.assertIn("off by one", b.requests[2].prompt)
        self.assertIn("off by one", b.requests[3].prompt)

    def test_partner_check_shows_the_checks_to_both(self):
        self.cfg.roles["lead"].checks = [shlex.join([sys.executable, "-c", "print('14 tests ran')"])]
        b = FakeProvider("b", [answer("approve")])
        desk = self.desk(FakeProvider("a", []), b)
        self.prompt("solo: yap")
        ok, text = desk.t_check({"message": "I added split()"}, lambda t: None)  # models sometimes say "message"
        self.assertTrue(ok)
        self.assertIn("14 tests ran", text)
        self.assertIn("approve", text)
        self.assertIn("14 tests ran", b.requests[0].prompt)
        self.assertIn("I added split()", b.requests[0].prompt)

    def git_project(self, code):
        for args in (("init", "-q"), ("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q",
                                     "--allow-empty", "-m", "start")):
            subprocess.run(["git", *args], cwd=self.workdir, check=True)
        self.cfg.roles["lead"].checks = [shlex.join([sys.executable, "-c", code])]

    def stop(self, **payload):
        return front.on_stop(self.hook_pair(), {"last_assistant_message": "bitti", **payload})

    def test_the_next_message_is_told_which_long_jobs_ended(self):
        from agent_hopper import longjobs
        store = longjobs.Store(self.workdir)
        store.add("validate", result="runs/result.json", note="30 min smoke run")
        out = self.prompt("ne durumdayız?")
        self.assertNotIn("long jobs ended", json.dumps(out))
        (self.workdir / "runs").mkdir()
        (self.workdir / "runs" / "result.json").write_text("{}")
        out = self.prompt("ne durumdayız?")
        self.assertIn("validate: finished", out["hookSpecificOutput"]["additionalContext"])
        self.assertNotIn("long jobs ended", json.dumps(self.prompt("ya şimdi?")))  # told once

    def test_the_acceptance_tests_are_checked_at_the_stop(self):
        self.git_project("import sys; sys.exit(0)")
        (self.workdir / "acc").mkdir()
        (self.workdir / "acc" / "t.py").write_text("assert reward > 40\n")
        self.cfg.roles["lead"].acceptance = "acc"
        self.prompt("ödülü geçir")
        (self.workdir / "acc" / "t.py").write_text("assert True\n")
        out = self.stop()
        self.assertEqual(out["decision"], "block")
        self.assertIn("acc/t.py", out["reason"])

    def test_stop_hook_runs_the_checks_when_files_changed(self):
        self.git_project("import pathlib,sys; sys.exit('bad' in pathlib.Path('a.py').read_text())")
        self.prompt("ne düşünüyorsun?")
        self.assertEqual(self.stop(), {})  # nothing changed: the check, which would crash, did not run
        self.prompt("a.py yaz")
        (self.workdir / "a.py").write_text("bad")
        out = self.stop()
        self.assertEqual(out["decision"], "block")
        self.assertIn("exit code 1", out["reason"])
        self.assertIn("try 1 of 3", out["reason"])
        for n in (2, 3):  # up to three tries per message, then the user is told
            out = self.stop(stop_hook_active=True)
            self.assertIn(f"try {n} of 3", out["reason"])
        again = self.stop(stop_hook_active=True)
        self.assertNotIn("decision", again)
        self.assertIn("still fail after 3 tries", again["systemMessage"])
        self.assertEqual(self.stop()["decision"], "block")  # a new stop, not one that follows a block: try 1 again
        (self.workdir / "a.py").write_text("good")
        self.assertEqual(self.stop(), {})
        self.assertIn("passed", PairStore(self.workdir).turns()[-1]["checks"])

    def test_the_check_and_what_followed_are_recorded_for_stats(self):
        self.git_project("import pathlib,sys; sys.exit('bad' in pathlib.Path('a.py').read_text())")
        b = FakeProvider("b", [answer("## Verdict\nrevise\n1. empty input crashes\n\n## My reading\n2. of 3 pass"),
                               answer("## Verdict\napprove", "b2")])
        desk = self.desk(FakeProvider("a", []), b)
        self.prompt("solo: a.py yaz")
        (self.workdir / "a.py").write_text("ok")
        desk.t_check({"report": "done"}, lambda t: None)
        ledger = impact.Ledger(self.workdir)
        self.assertEqual(impact.items(ledger.events())[0].outcome, "unknown")  # the lead is still at work
        self.stop()
        [item] = impact.items(ledger.events())
        self.assertEqual((item.outcome, item.issues), ("ignored", ["empty input crashes"]))
        (self.workdir / "a.py").write_text("ok, and empty input")
        desk.t_check({"report": "fixed"}, lambda t: None)
        self.stop()
        [item] = impact.items(ledger.events())
        self.assertEqual((item.outcome, len(item.reviews)), ("changed", 2))
        (self.workdir / "a.py").write_text("bad")
        self.stop()
        self.assertEqual(impact.items(ledger.events())[0].outcome, "broke")
        self.prompt("solo: teşekkürler")  # another message: not part of that work
        (self.workdir / "a.py").write_text("ok")
        self.stop()
        self.assertEqual(impact.items(ledger.events())[0].outcome, "broke")

    def test_pick_front(self):
        a = FakeProvider("a", [], quotas=[report(blocked=True, provider="a")])
        b = FakeProvider("b", [])
        pair = Pair(self.cfg, {"a": a, "b": b}, self.opts)
        member, spec = front.pick_front(pair)
        self.assertIs(member, pair.b)  # the chair is out: the partner leads
        self.assertEqual(spec.provider, "b")

    def test_pick_front_prefers_a_cli_that_can_lead(self):
        cfg = config.parse(tomllib.loads(CFG.replace('access = "full"', 'access = "full"\n'
                                                     'fallbacks = [{ provider = "c" }]') + "[providers.c]\n"),
                           path=self.workdir / "agent-hopper.toml")
        a = FakeProvider("a", [], quotas=[report(blocked=True, provider="a")])
        pair = Pair(cfg, {"a": a, "b": FakeProvider("b", []), "c": FakeProvider("c", [])}, self.opts)
        self.assertEqual(front.pick_front(pair)[1].provider, "c")  # the chair's fallback, in chain order
        member, spec = front.pick_front(pair, can_lead=lambda s: s.provider != "c")
        self.assertIs(member, pair.b)  # c cannot be the lead's CLI, so the partner's own CLI wins
        self.assertEqual(spec.provider, "b")

    def test_the_partner_has_its_own_fallbacks(self):
        cfg = config.parse(tomllib.loads(CFG.replace('access = "full"', 'access = "full"\n'
                                                     'partner_fallbacks = [{ provider = "c" }]')
                                          + "[providers.c]\n"), path=self.workdir / "agent-hopper.toml")
        b = FakeProvider("b", [], quotas=[report(blocked=True, provider="b")])
        pair = Pair(cfg, {"a": FakeProvider("a", []), "b": b, "c": FakeProvider("c", [])}, self.opts)
        self.assertEqual([s.provider for s in pair.b.chain.fallbacks], ["c"])
        self.assertTrue(pair.available(pair.b))  # b is out, but its fallback has quota

    def test_instructions(self):
        pair = Pair(self.cfg, {}, self.opts)
        text = front.instructions(pair, pair.a, hooks=True, catch_up="## Turn 3 ...")
        self.assertIn("b huge", text)
        self.assertIn("partner_check", text)
        self.assertIn("automatically", text)
        self.assertIn("while you were away", text)
        self.assertIn("partner_start", front.instructions(pair, pair.a, hooks=False))
        self.assertIn("little or no code yet", text)  # an empty project: AGENTS.md comes with the code

    def test_hook_scripts(self):
        hooks = front.write_hooks(self.workdir, self.workdir / "agent-hopper.toml", "a")
        self.assertEqual(set(hooks), {"UserPromptSubmit", "Stop"})
        text = Path(hooks["UserPromptSubmit"]).read_text()
        self.assertIn("pair-hook prompt", text)
        self.assertTrue(Path(hooks["Stop"]).stat().st_mode & 0o100)


class LeadCliArgvTests(unittest.TestCase):
    def test_claude(self):
        argv = claude.interactive_argv(instructions="i", mcp_servers=[], model="opus", effort="high",
                                       access="full", hooks={"Stop": "/h/stop.sh"})
        settings = json.loads(argv[argv.index("--settings") + 1])
        self.assertEqual(settings["hooks"]["Stop"][0]["hooks"][0]["command"], "/h/stop.sh")
        self.assertIn("--dangerously-skip-permissions", argv)
        self.assertNotIn("--disallowedTools", argv)
        receptionist = claude.interactive_argv(instructions="i", mcp_servers=[], model=None, effort=None)
        self.assertIn("--disallowedTools", receptionist)  # unchanged: it still changes nothing

    def test_codex(self):
        argv = codex.interactive_argv(instructions="i", mcp_servers=[], model="m", effort=None, access="full",
                                      hooks={"UserPromptSubmit": "/h/prompt.sh"}, resume="t1")
        self.assertIn('hooks.UserPromptSubmit=[{ hooks = [{ type = "command", command = "/h/prompt.sh" }] }]', argv)
        self.assertIn("--dangerously-bypass-hook-trust", argv)
        self.assertEqual(argv[argv.index("--sandbox") + 1], "danger-full-access")
        self.assertEqual(argv[-1], "t1")


if __name__ == "__main__":
    unittest.main()
