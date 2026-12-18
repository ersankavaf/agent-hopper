from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from agent_hopper.config import AgentSpec, HandoverRules, RoleConfig
from agent_hopper.quota import QuotaReport
from agent_hopper.review import APPROVE, REVISE, ReviewedRunner, parse_verdict

from tests.test_handover import FakeProvider, done, init, report

RULES = HandoverRules(0.05, 0.03)


def verdict(v, *issues, session="c1"):
    return [init(session), done(json.dumps({"verdict": v, "issues": list(issues)}), session=session)]


class ParseTests(unittest.TestCase):
    def test_forms(self):
        self.assertEqual(parse_verdict('{"verdict": "approve", "issues": []}'), (APPROVE, []))
        self.assertEqual(parse_verdict('Result:\n```json\n{"verdict":"REVISE","issues":["x {y}"]}\n```'),
                         (REVISE, ["x {y}"]))
        self.assertEqual(parse_verdict('{"verdict": "revise", "issues": []}'), (APPROVE, []))
        self.assertIsNone(parse_verdict("looks fine to me"))
        self.assertIsNone(parse_verdict('{"verdict": "maybe"}'))


class LoopTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.notices = []

    def tearDown(self):
        self.tmp.cleanup()

    def run_loop(self, actor, critic, *, rounds=2, fallback=None, review=True):
        fallbacks = [AgentSpec(fallback.name, "m")] if fallback else []
        role = RoleConfig("lead", AgentSpec(actor.name, "m"), fallbacks, AgentSpec(critic.name, "m"), rounds)
        providers = {p.name: p for p in (actor, critic, fallback) if p}
        runner = ReviewedRunner(role, RULES, providers, workdir=Path(self.tmp.name), poll_interval=30,
                                on_notice=self.notices.append)
        return runner.run("Write a.py", review=review)

    def test_approved_first_time(self):
        actor = FakeProvider("a", [[init("s1"), done("wrote a.py", session="s1")]])
        critic = FakeProvider("c", [verdict("approve")])
        res = self.run_loop(actor, critic)
        self.assertTrue(res.ok)
        self.assertTrue(res.approved)
        self.assertEqual(len(actor.requests), 1)
        req = critic.requests[0]
        self.assertEqual(req.access, "read-only")
        self.assertIn("Write a.py", req.prompt)
        self.assertIn("wrote a.py", req.prompt)
        self.assertEqual(req.mcp_servers, [])  # the critic never gets the delegate tool

    def test_revise_then_approve_resumes_both_sessions(self):
        actor = FakeProvider("a", [[init("s1"), done("v1", session="s1")],
                                   [init("s1"), done("v2 fixed", session="s1")]])
        critic = FakeProvider("c", [verdict("revise", "a.py has a syntax error", session="c1"),
                                    verdict("approve", session="c1")])
        res = self.run_loop(actor, critic)
        self.assertTrue(res.approved)
        self.assertEqual(res.final_text, "v2 fixed")
        fix = actor.requests[1]
        self.assertEqual(fix.resume, "s1")
        self.assertIn("a.py has a syntax error", fix.prompt)
        recheck = critic.requests[1]
        self.assertEqual(recheck.resume, "c1")
        self.assertIn("v2 fixed", recheck.prompt)
        self.assertEqual([r.verdict for r in res.reviews], [REVISE, APPROVE])

    def test_rounds_run_out(self):
        actor = FakeProvider("a", [[init("s1"), done("v1", session="s1")],
                                   [init("s1"), done("v2", session="s1")]])
        critic = FakeProvider("c", [verdict("revise", "bug 1"), verdict("revise", "bug 2")])
        res = self.run_loop(actor, critic, rounds=2)
        self.assertTrue(res.ok)
        self.assertIs(res.approved, False)
        self.assertEqual(len(actor.requests), 2)  # no fix after the last round
        self.assertIn("1 issue", res.summary())

    def test_after_handover_the_fix_gets_full_context(self):
        actor = FakeProvider("a", [], quotas=[report(blocked=True, provider="a")])  # skipped
        backup = FakeProvider("b", [[init("sb"), done("v1 by b", session="sb")],
                                    [init("sb2"), done("v2 by b", session="sb2")]])
        critic = FakeProvider("c", [verdict("revise", "missing tests"), verdict("approve")])
        res = self.run_loop(actor, critic, fallback=backup)
        self.assertTrue(res.approved)
        fix = backup.requests[1]
        self.assertEqual(fix.resume, "sb")  # the fallback did the work, so it fixes it in its own session
        self.assertIn("missing tests", fix.prompt)

    def test_a_fix_on_another_agent_gets_full_context(self):
        # The fallback b did the work, then a's quota came back: a cannot open
        # b's session, so it gets the task, the report and the issues.
        actor = FakeProvider("a", [[init("sa"), done("v2 by a", session="sa")]],
                             quotas=[report(blocked=True, provider="a"), report(provider="a")])
        backup = FakeProvider("b", [[init("sb"), done("v1 by b", session="sb")]])
        critic = FakeProvider("c", [verdict("revise", "missing tests"), verdict("approve")])
        res = self.run_loop(actor, critic, fallback=backup)
        self.assertTrue(res.approved)
        fix = actor.requests[0]
        self.assertIsNone(fix.resume)
        for text in ("Write a.py", "v1 by b", "missing tests"):
            self.assertIn(text, fix.prompt)

    def test_unreadable_or_unavailable_critic_keeps_the_work(self):
        actor = FakeProvider("a", [[init(), done("v1")]])
        critic = FakeProvider("c", [[init(), done("I think it is fine")]])
        res = self.run_loop(actor, critic)
        self.assertTrue(res.ok)
        self.assertIsNone(res.approved)
        self.assertIn("unreadable", res.summary())

        actor = FakeProvider("a", [[init(), done("v1")]])
        critic = FakeProvider("c", [], quotas=[QuotaReport("c", blocked=True)])
        res = self.run_loop(actor, critic)
        self.assertTrue(res.ok)
        self.assertIn("critic unavailable", res.summary())

    def test_no_review_when_disabled_or_failed(self):
        actor = FakeProvider("a", [[init(), done("v1")]])
        critic = FakeProvider("c", [])
        self.assertEqual(self.run_loop(actor, critic, review=False).reviews, [])
        actor = FakeProvider("a", [[init(), done("syntax error in request", ok=False)]])
        res = self.run_loop(actor, FakeProvider("c", []))
        self.assertFalse(res.ok)
        self.assertEqual(res.reviews, [])


if __name__ == "__main__":
    unittest.main()


class SelfReviewTests(unittest.TestCase):
    def test_a_critic_that_took_the_work_over_does_not_review_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            actor = FakeProvider("a", [], quotas=[report(blocked=True, provider="a")])
            critic = FakeProvider("c", [[init("s2"), done("did it", session="s2")]])
            role = RoleConfig("lead", AgentSpec("a", "m"), [AgentSpec("c", "m")], AgentSpec("c", "m"), 2)
            notices = []
            res = ReviewedRunner(role, RULES, {"a": actor, "c": critic}, workdir=Path(tmp), poll_interval=30,
                                 on_notice=notices.append).run("Write a.py")
            self.assertTrue(res.ok)
            self.assertEqual(len(critic.requests), 1)  # it worked, it did not also judge its own work
            self.assertIsNone(res.approved)
            self.assertIn("did the work itself", res.summary())

