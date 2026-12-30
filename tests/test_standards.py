"""REVIEW.md (standards.py), what git shows a reviewer (checks.changes), what
reviewers are told (review.py), and `stats --lessons` (impact.lessons)."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from agent_hopper import checks, impact, standards
from agent_hopper.config import AgentSpec, HandoverRules, RoleConfig
from agent_hopper.review import ReviewedRunner
from tests.test_handover import FakeProvider, done, init


def git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True,
                   capture_output=True)


def git_project(root: Path) -> None:
    git(root, "init", "-q")
    (root / "a.py").write_text("x = 1\n")
    git(root, "add", ".")
    git(root, "commit", "-qm", "first")


def verdict(v, *issues, session="c1"):
    return [init(session), done(json.dumps({"verdict": v, "issues": list(issues)}), session=session)]


class StandardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_found_and_given_to_reviewers(self):
        self.assertEqual(standards.review_section(self.root), "")
        (self.root / ".github").mkdir()
        (self.root / ".github" / "REVIEW.md").write_text("Money is in cents, never floats.")
        section = standards.review_section(self.root)
        self.assertIn("review standard (REVIEW.md)", section)
        self.assertIn("never floats", section)

    def test_draft_from_the_projects_own_files(self):
        (self.root / "pyproject.toml").write_text("[project]\nname='x'\n")
        (self.root / "db" / "migrations").mkdir(parents=True)
        (self.root / ".github" / "workflows").mkdir(parents=True)
        (self.root / ".github" / "workflows" / "ci.yml").write_text("on: push\n")
        role = RoleConfig("lead", AgentSpec("claude"), checks=["pytest -q"])

        class Cfg:
            roles = {"lead": role}

        text = standards.draft(self.root, Cfg())
        for part in ("`pytest -q`", "CI: `.github/workflows/ci.yml`", "`db/migrations/`", "Python", "file:line",
                     "five of them at most"):
            self.assertIn(part, text)

    def test_offer_once(self):
        said: list[str] = []
        answers = iter(["y", "y"])
        self.assertTrue(standards.offer(self.root, None, lambda q, d: next(answers), said.append))
        self.assertIn("# Review standard", (self.root / "REVIEW.md").read_text())
        self.assertFalse(standards.offer(self.root, None, lambda q, d: self.fail("asked again"), said.append))

    def test_a_no_is_remembered(self):
        said: list[str] = []
        self.assertFalse(standards.offer(self.root, None, lambda q, d: d, said.append))  # Enter: the default, no
        self.assertFalse((self.root / "REVIEW.md").exists())
        self.assertTrue(standards.declined(self.root))
        self.assertFalse(standards.offer(self.root, None, lambda q, d: self.fail("asked again"), said.append))


class ChangesTests(unittest.TestCase):
    def test_what_git_shows_since_the_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(checks.changes(root, None), "")  # not a git project
            git_project(root)
            base = checks.head(root)
            self.assertEqual(checks.changes(root, base), "")
            (root / "a.py").write_text("x = 2\n")
            (root / "b.py").write_text("y = 1\n")
            (root / ".agent-hopper").mkdir()
            (root / ".agent-hopper" / "state.json").write_text("{}")
            git(root, "add", "a.py")
            git(root, "commit", "-qm", "second")  # committed work counts too
            text = checks.changes(root, base)
            self.assertIn("a.py", text)
            self.assertIn("+x = 2", text)
            self.assertIn("New files: b.py", text)
            self.assertNotIn(".agent-hopper", text)


class ReviewPromptTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def runner(self, actor, critic, rounds=2):
        role = RoleConfig("lead", AgentSpec(actor.name, "m"), [], AgentSpec(critic.name, "m"), rounds)
        return ReviewedRunner(role, HandoverRules(), {actor.name: actor, critic.name: critic}, workdir=self.root,
                              poll_interval=30)

    def test_the_critic_gets_the_standard_and_the_diff(self):
        git_project(self.root)
        (self.root / "REVIEW.md").write_text("Never print secrets.")
        git(self.root, "add", "REVIEW.md")
        git(self.root, "commit", "-qm", "standard")

        class Writing(FakeProvider):
            def run(self, request):
                (request.workdir / "a.py").write_text("x = 3\n")
                return super().run(request)

        actor = Writing("a", [[init("s1"), done("changed a.py", session="s1")]])
        critic = FakeProvider("c", [verdict("approve")])
        self.runner(actor, critic).run("Change a.py")
        prompt = critic.requests[0].prompt
        self.assertIn("Never print secrets.", prompt)
        self.assertIn("+x = 3", prompt)
        self.assertIn("minor:", prompt)

    def test_after_two_failed_fixes_a_new_session(self):
        actor = FakeProvider("a", [[init("s1"), done("v1", session="s1")],
                                   [init("s1"), done("v2", session="s1")],
                                   [init("s1"), done("v3", session="s1")],
                                   [init("s9"), done("v4", session="s9")]])
        critic = FakeProvider("c", [verdict("revise", "bug one"), verdict("revise", "bug two"),
                                    verdict("revise", "bug three"), verdict("approve")])
        res = self.runner(actor, critic, rounds=4).run("Write a.py")
        self.assertTrue(res.approved)
        self.assertEqual([r.resume for r in actor.requests], [None, "s1", "s1", None])
        last = actor.requests[3].prompt
        self.assertIn("bug three", last)
        self.assertIn("Round 1: bug one", last)


class LessonsTests(unittest.TestCase):
    def test_repeated_files_and_latest_issues(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger = impact.Ledger(Path(tmp))
            self.assertIn("nothing to learn", impact.lessons(ledger.events()))
            for n, issue in enumerate(["src/pay.py:10 rounds cents", "src/pay.py:40 float money", "README typo"]):
                ledger.review(str(n), task="t", doer="a", reviewer="b", verdict="revise", issues=[issue], checks=[],
                              state=None)
            text = impact.lessons(ledger.events())
            self.assertIn("3 issue(s)", text)
            self.assertIn("2  src/pay.py", text)
            self.assertIn("README typo", text)


if __name__ == "__main__":
    unittest.main()
