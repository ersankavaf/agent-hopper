from __future__ import annotations

import io
import json
import shlex
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

from agent_hopper import config, impact, orchestrator
from agent_hopper.chat import Chat
from agent_hopper.pair import Pair, PairStore, split_meta
from tests.test_handover import FakeProvider, done, init, report

CFG = """
[providers.a]
[providers.b]
[roles.lead]
provider = "a"
model = "big"
partner = { provider = "b", model = "huge" }
critic_rounds = 1
"""


def reply(text, meta, session):
    return [init(session), done(f"{text}\n\n{json.dumps(meta)}", session=session)]


class SplitTests(unittest.TestCase):
    def test_split(self):
        body, meta = split_meta('Do X.\n\n```json\n{"discuss": true, "act": false}\n```', {"discuss"})
        self.assertEqual(body, "Do X.")
        self.assertEqual(meta, {"discuss": True, "act": False})
        body, meta = split_meta('Use {"a": 1} here.\n{"agree": true}', {"agree"})
        self.assertEqual((body, meta), ('Use {"a": 1} here.', {"agree": True}))
        self.assertEqual(split_meta("plain", {"agree"}), ("plain", {}))


class PairTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.workdir = Path(self.tmp.name)
        self.cfg = config.parse(tomllib.loads(CFG), path=self.workdir / "agent-hopper.toml")
        self.notices, self.answers = [], []

    def tearDown(self):
        self.tmp.cleanup()

    def pair(self, a, b):
        self.a, self.b = a, b
        opts = orchestrator.RunOptions(workdir=self.workdir, poll_interval=30, track=False)
        return Pair(self.cfg, {"a": a, "b": b}, opts, on_notice=self.notices.append,
                    on_answer=self.answers.append)

    def test_discussion_then_ask_the_user(self):
        a = FakeProvider("a", [reply("A: use SQLite.", {"discuss": True, "act": False}, "a1"),
                               reply("B is right about locking.", {"agree": True, "act": False}, "a1"),
                               reply("**Recommendation:** SQLite with WAL.\n**Alternatives:** Postgres.",
                                     {"next": "ask_user", "plan": "add sqlite"}, "a1")])
        b = FakeProvider("b", [reply("B: SQLite, but enable WAL.", {"discuss": True, "act": False}, "b1"),
                               reply("Agreed.", {"agree": True, "act": False}, "b1")])
        result = self.pair(a, b).turn("Hangi veritabanını kullanalım?")

        self.assertTrue(result.ok)
        self.assertFalse(result.implemented)
        self.assertEqual(result.answer, "**Recommendation:** SQLite with WAL.\n**Alternatives:** Postgres.")
        self.assertEqual(self.answers, [result.answer])
        self.assertEqual(len(a.requests), 3)
        self.assertEqual(len(b.requests), 2)
        self.assertTrue(all(r.access == "read-only" for r in a.requests + b.requests))
        self.assertIn("Hangi veritabanını", a.requests[0].prompt)
        self.assertIn("b huge", a.requests[0].system_prompt)  # each knows who its partner is
        self.assertIn("B: SQLite, but enable WAL.", a.requests[1].prompt)  # each reads the other's proposal
        self.assertIn("A: use SQLite.", b.requests[1].prompt)
        self.assertNotIn('"discuss"', b.requests[1].prompt)  # without the JSON line
        self.assertEqual((a.requests[1].resume, b.requests[1].resume), ("a1", "b1"))  # own sessions
        self.assertIn("Agreed.", a.requests[2].prompt)  # the chair writes the answer from B's position
        state = PairStore(self.workdir).load_state()
        self.assertEqual((state["a"]["session"], state["b"]["session"]), ("a1", "b1"))
        self.assertTrue(result.log.read_text().count("B: SQLite, but enable WAL."))

    def test_agreement_is_implemented_and_reviewed_by_the_partner(self):
        a = FakeProvider("a", [reply("Add a --verbose flag.", {"discuss": True, "act": True}, "a1"),
                               reply("Fine.", {"agree": True, "act": True}, "a1"),
                               reply("We add --verbose.", {"next": "implement", "plan": "Add --verbose to cli.py"},
                                     "a1"),
                               [init("a1"), done("Added --verbose; tests pass.", session="a1")],
                               reply("12/12 tests pass; nothing surprising.", {"discuss": False}, "a1")])
        b = FakeProvider("b", [reply("Add --verbose, also -v.", {"discuss": True, "act": True}, "b1"),
                               reply("Agreed.", {"agree": True, "act": True}, "b1"),
                               [init("b1"), done('{"verdict": "approve", "issues": []}', session="b1")],
                               reply("Output looks right; add -v next.", {"discuss": False}, "b1")])
        result = self.pair(a, b).turn("--verbose ekle")

        self.assertTrue(result.implemented)
        self.assertTrue(result.impl_ok)
        work = a.requests[3]
        self.assertEqual(work.access, "workspace-write")
        self.assertEqual(work.resume, "a1")  # the chair implements in the session where it discussed it
        self.assertIn("Add --verbose to cli.py", work.prompt)
        check = b.requests[2]
        self.assertEqual((check.access, check.resume), ("read-only", None))  # not where it helped to make the plan
        self.assertIn("Add --verbose to cli.py", check.prompt)
        self.assertIn("Check the result", check.prompt)  # the outcome, not the code
        self.assertIn("Added --verbose; tests pass.", check.prompt)
        self.assertIn("the commands you ran", work.prompt)  # the doer leaves evidence to check
        self.assertIn('run every check under "Done when"', work.prompt)
        plan = self.workdir / ".agent-hopper" / "pair" / "plans" / "turn-1.md"
        self.assertIn("Add --verbose to cli.py", plan.read_text())  # kept for whoever continues the work
        self.assertIn(str(plan), work.prompt)
        self.assertIn("done when:", a.requests[0].prompt)  # each proposal says how to see that it works
        self.assertEqual(self.answers[0], "We add --verbose.")  # shown before the work started
        self.assertIn("Added --verbose; tests pass.", result.answer)
        # Then both look at the results and each gives its own reading.
        self.assertEqual((len(a.requests), len(b.requests)), (5, 4))
        for look in (a.requests[4], b.requests[3]):
            self.assertEqual(look.access, "workspace-write")  # the role's access: they may run checks
            self.assertIn("look at the results", look.prompt)
            self.assertIn("Added --verbose; tests pass.", look.prompt)
        self.assertEqual((a.requests[4].resume, b.requests[3].resume), ("a1", "b1"))
        self.assertIn("12/12 tests pass", result.results)  # nothing to argue about: both readings shown
        self.assertIn("add -v next", result.results)
        self.assertEqual(self.answers[1], result.results)

    def test_results_worth_discussing_are_discussed(self):
        a = FakeProvider("a", [reply("Train 10k steps.", {"discuss": False, "act": True}, "a1"),
                               [init("a1"), done("Trained; reward 41 (was 30). Video: out/run.mp4", session="a1")],
                               reply("Reward up 37%; gait still stiff.", {"discuss": True}, "a1"),
                               [init("a1"), done("B is right about the falls.", session="a1")],
                               [init("a1"), done("**Sonuçlar:** ödül arttı, düşmeler var. **Sonraki:** ...",
                                                 session="a1")]])
        b = FakeProvider("b", [reply("Train 10k steps.", {"discuss": False, "act": True}, "b1"),
                               [init("b1"), done('{"verdict": "approve", "issues": []}', session="b1")],
                               reply("Reward up, but it falls at 0:07 in the video.", {"discuss": True}, "b1"),
                               [init("b1"), done("Agree on stiffness.", session="b1")]])
        result = self.pair(a, b).turn("10k adım eğit ve videoyu çıkar")
        self.assertIn("it falls at 0:07", a.requests[3].prompt)  # each reads the other's reading
        self.assertIn("gait still stiff", b.requests[3].prompt)
        self.assertIn("Agree on stiffness.", a.requests[4].prompt)  # the chair sums up both
        self.assertTrue(result.results.startswith("**Sonuçlar:**"))
        self.assertIn("**Sonuçlar:**", result.answer)

    def test_small_talk_skips_the_discussion(self):
        a = FakeProvider("a", [reply("Merhaba!", {"discuss": False, "act": False}, "a1")])
        b = FakeProvider("b", [reply("Selam!", {"discuss": False, "act": False}, "b1")])
        result = self.pair(a, b).turn("merhaba")
        self.assertEqual(result.answer, "Merhaba!")
        self.assertEqual((len(a.requests), len(b.requests)), (1, 1))

    def test_one_runs_out_the_other_carries_on_then_it_catches_up(self):
        blocked, ok = report(blocked=True, provider="b"), report(provider="b")
        a = FakeProvider("a", [reply("A alone, turn 1.", {"discuss": True, "act": False}, "a1"),
                               reply("A alone, turn 2.", {"act": False}, "a1"),
                               reply("A, turn 3.", {"discuss": False, "act": False}, "a1")])
        b = FakeProvider("b", [reply("B back.", {"discuss": False, "act": False}, "b1")],
                         quotas=[blocked, blocked, ok])
        pair = self.pair(a, b)

        first = pair.turn("soru 1")  # b turns out to be out of quota while a thinks
        self.assertTrue(first.solo)
        self.assertEqual(first.answer, "A alone, turn 1.")
        self.assertTrue(any("dropped out" in n for n in self.notices))

        second = pair.turn("soru 2")  # b is checked first: a knows it works alone
        self.assertTrue(second.solo)
        self.assertIn("decide alone", a.requests[1].system_prompt)
        self.assertEqual(a.requests[1].resume, "a1")
        self.assertIn("A alone, turn 1.", a.requests[1].prompt)  # the outcome of turn 1

        third = pair.turn("soru 3")  # b is back and is told what it missed
        self.assertFalse(third.solo)
        self.assertEqual(len(b.requests), 1)
        missed = b.requests[0].prompt
        self.assertIn("soru 1", missed)
        self.assertIn("A alone, turn 2.", missed)
        self.assertIn("soru 3", missed)
        self.assertNotIn("A alone, turn 1.", a.requests[2].prompt)  # a has already been told turn 1

    def test_both_out(self):
        blocked = report(blocked=True)
        a = FakeProvider("a", [], quotas=[blocked])
        b = FakeProvider("b", [], quotas=[blocked])
        result = self.pair(a, b).turn("x")
        self.assertFalse(result.ok)
        self.assertIn("unavailable", result.answer)


class SoloTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.workdir = Path(self.tmp.name)
        self.cfg = config.parse(tomllib.loads(CFG), path=self.workdir / "agent-hopper.toml")

    def tearDown(self):
        self.tmp.cleanup()

    def make(self, a, b):
        opts = orchestrator.RunOptions(workdir=self.workdir, poll_interval=30, track=False)
        return Pair(self.cfg, {"a": a, "b": b}, opts)

    def test_only_the_chair_does_it_and_the_partner_hears_later(self):
        a = FakeProvider("a", [[init("a1"), done("Renamed it; tests pass.", session="a1")]])
        b = FakeProvider("b", [reply("Fine.", {"discuss": False}, "b1")])
        pair = self.make(a, b)
        result = pair.solo("foo'yu bar olarak yeniden adlandır")
        self.assertEqual(result.answer, "Renamed it; tests pass.")
        self.assertEqual((len(a.requests), len(b.requests)), (1, 0))  # no discussion, no review
        self.assertEqual(a.requests[0].access, "workspace-write")  # it may do the work right away
        self.assertIn("to you alone", a.requests[0].prompt)
        a.scripts.append(reply("Next: docs.", {"discuss": False}, "a1"))
        pair.turn("şimdi ne yapalım?")
        self.assertIn("Renamed it; tests pass.", b.requests[0].prompt)  # the partner catches up
        self.assertEqual(a.requests[1].resume, "a1")

    def test_the_partner_takes_it_when_the_chair_is_out(self):
        a = FakeProvider("a", [], quotas=[report(blocked=True, provider="a")])
        b = FakeProvider("b", [[init("b1"), done("Done by B.", session="b1")]])
        result = self.make(a, b).solo("x")
        self.assertEqual(result.answer, "Done by B.")
        self.assertEqual(result.members, ["b huge"])


class AutoTests(SoloTests):
    """partner_when = "auto": the chair decides whether its partner joins."""

    def setUp(self):
        super().setUp()
        self.cfg = config.parse(tomllib.loads(CFG + 'partner_when = "auto"\n'), path=self.workdir / "agent-hopper.toml")

    def test_alone_costs_one_run(self):
        a = FakeProvider("a", [reply("Fixed the typo.", {"partner": "alone", "why": "small"}, "a1")])
        b = FakeProvider("b", [])
        result = self.make(a, b).run("yazım hatasını düzelt")
        self.assertEqual((result.answer, result.members), ("Fixed the typo.", ["a big"]))
        self.assertEqual((len(a.requests), len(b.requests)), (1, 0))
        self.assertEqual(a.requests[0].access, "workspace-write")

    def test_check_has_the_partner_look_at_the_work(self):
        a = FakeProvider("a", [reply("Migrated.", {"partner": "check"}, "a1"),
                               [init("a1"), done("Kept the old rows.", session="a1")]])
        b = FakeProvider("b", [[init("b1"), done('{"verdict": "revise", "issues": ["rows lost"]}', session="b1")],
                               ])
        result = self.make(a, b).run("tabloyu taşı")  # critic_rounds = 1: reported, not sent back
        self.assertEqual(result.members, ["a big", "b huge"])
        self.assertEqual((b.requests[0].access, b.requests[0].resume), ("read-only", None))
        self.assertIn("Migrated.", b.requests[0].prompt)
        self.assertIn("rows lost", result.answer)

    def test_the_review_is_recorded_for_stats(self):
        """critic_rounds = 2: the partner finds a bug, the chair fixes it, and the project's check shows it."""
        subprocess.run(["git", "init", "-q"], cwd=self.workdir, check=True)
        self.cfg.roles["lead"].critic_rounds = 2
        code = "import pathlib,sys; sys.exit('bad' in pathlib.Path('a.py').read_text())"
        self.cfg.roles["lead"].checks = [shlex.join([sys.executable, "-c", code])]
        target = self.workdir / "a.py"

        class Worker(FakeProvider):
            def run(self, request):
                # The first check failure goes back to the chair, which does not fix it; the partner's word does.
                target.write_text("bad" if len(self.requests) < 2 else "good")
                return super().run(request)

        a = Worker("a", [reply("Done.", {"partner": "check"}, "a1"),
                         [init("a1"), done("Not mine.", session="a1")], [init("a1"), done("Fixed.", session="a1")]])
        b = FakeProvider("b", [[init("b1"), done('{"verdict": "revise", "issues": ["a.py is bad"]}', session="b1")],
                               [init("b1"), done('{"verdict": "approve", "issues": []}', session="b1")]])
        self.make(a, b).run("a.py yaz")
        [item] = impact.items(impact.Ledger(self.workdir).events())
        self.assertEqual((item.outcome, item.doer, item.reviewer), ("fixed", "a big", "b huge"))
        self.assertEqual(item.issues, ["a.py is bad"])

    def test_no_readable_decision_means_check(self):
        a = FakeProvider("a", [[init("a1"), done("Did it.", session="a1")]])
        b = FakeProvider("b", [[init("b1"), done('{"verdict": "approve", "issues": []}', session="b1")]])
        self.make(a, b).run("x")
        self.assertEqual(len(b.requests), 1)

    def test_discuss_starts_a_normal_turn(self):
        a = FakeProvider("a", [reply("", {"partner": "discuss", "why": "two designs"}, "a1"),
                               reply("A: SQLite.", {"discuss": False, "act": False}, "a1")])
        b = FakeProvider("b", [reply("B: Postgres.", {"discuss": False, "act": False}, "b1")])
        pair = self.make(a, b)
        result = pair.run("hangi veritabanı?")
        self.assertEqual((result.answer, len(b.requests)), ("A: SQLite.", 1))
        self.assertEqual(a.requests[1].resume, "a1")
        self.assertNotIn("two designs", b.requests[0].prompt)  # the partner thinks on its own
        self.assertEqual(len(pair.store.turns()), 1)

    def test_the_default_is_a_normal_turn(self):
        self.cfg.roles["lead"].partner_when = "always"
        a = FakeProvider("a", [reply("A.", {"discuss": False}, "a1")])
        b = FakeProvider("b", [reply("B.", {"discuss": False}, "b1")])
        self.make(a, b).run("x")
        self.assertEqual(len(b.requests), 1)


class ChatPairTests(unittest.TestCase):
    def test_messages_go_to_the_pair(self):
        with tempfile.TemporaryDirectory() as tmp:
            workdir = Path(tmp)
            cfg = config.parse(tomllib.loads(CFG), path=workdir / "agent-hopper.toml")
            a = FakeProvider("a", [reply("Merhaba!", {"discuss": False}, "a1")])
            b = FakeProvider("b", [reply("Selam!", {"discuss": False}, "b1")])
            out, err = io.StringIO(), io.StringIO()
            chat = Chat(cfg, {"a": a, "b": b}, orchestrator.RunOptions(workdir=workdir, poll_interval=30),
                        out=out, err=err)
            chat.handle("merhaba")
            self.assertIn("Merhaba!", out.getvalue())
            chat.handle("/details")
            self.assertIn("Selam!", out.getvalue())
            a.scripts.append([init("a1"), done("Tek başıma yaptım.", session="a1")])
            chat.handle("/solo şunu yap")
            self.assertIn("Tek başıma yaptım.", out.getvalue())
            self.assertEqual(len(b.requests), 1)  # the partner did not take part


class ConfigTests(unittest.TestCase):
    def test_partner(self):
        cfg = config.parse(tomllib.loads(CFG))
        self.assertEqual(cfg.roles["lead"].partner, config.AgentSpec("b", "huge"))
        self.assertEqual(config.parse(tomllib.loads(config.render(cfg))).roles["lead"].partner,
                         cfg.roles["lead"].partner)
        self.assertIn(("lead", "partner", cfg.roles["lead"].partner), list(cfg.agents()))
        with self.assertRaises(config.ConfigError):  # the receptionist routes; it cannot be a pair
            config.parse(tomllib.loads('[roles.lead]\nprovider = "a"\n[roles.receptionist]\nprovider = "a"\n'
                                       'partner = { provider = "b" }\n'))
        mid = config.parse(tomllib.loads('[roles.lead]\nprovider = "a"\n[roles.mid]\nprovider = "a"\n'
                                         'partner = { provider = "b" }\n')).roles["mid"]
        self.assertEqual(mid.partner, config.AgentSpec("b"))  # any working role can be a pair


if __name__ == "__main__":
    unittest.main()
