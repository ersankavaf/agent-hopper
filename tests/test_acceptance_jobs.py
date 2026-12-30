"""Locked acceptance tests (`acceptance`) and long jobs (longjobs.py)."""

from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import tempfile
import time
import tomllib
import unittest
from pathlib import Path

from agent_hopper import checks, cli, config, longjobs
from agent_hopper.config import AgentSpec, HandoverRules, RoleConfig
from agent_hopper.providers import claude
from agent_hopper.review import ReviewedRunner
from tests.test_handover import FakeProvider, done, init


class AcceptanceConfigTests(unittest.TestCase):
    def parse(self, value: str) -> config.Config:
        return config.parse(tomllib.loads(f'[providers.claude]\n[roles.lead]\nprovider = "claude"\n'
                                          f'acceptance = {value}\n'))

    def test_round_trip_and_rules(self):
        cfg = self.parse('"eval/acceptance/"')
        rc = cfg.roles["lead"]
        self.assertEqual(rc.acceptance, "eval/acceptance")
        self.assertIn("Edit(**/eval/acceptance/**)", rc.acceptance_rules())
        self.assertIn("Write(**/eval/acceptance)", rc.acceptance_rules())
        self.assertEqual(config.parse(tomllib.loads(config.render(cfg))).roles["lead"], rc)

    def test_bad_paths(self):
        for value in ('"/abs"', '"../x"', '"tests/*"', '""', "3"):
            with self.subTest(value=value), self.assertRaises(config.ConfigError):
                self.parse(value)

    def test_rules_reach_claude(self):
        from agent_hopper.handover import HandoverRunner
        provider = FakeProvider("claude", [[init(), done("ok")]])
        role = RoleConfig("lead", AgentSpec("claude"), acceptance="eval/acceptance")
        with tempfile.TemporaryDirectory() as tmp:
            HandoverRunner(role, HandoverRules(), {"claude": provider}, workdir=Path(tmp)).run("task")
        self.assertIn("Edit(**/eval/acceptance/**)", provider.requests[0].deny)
        argv = claude.build_run_command(provider.requests[0])
        self.assertIn("Edit(**/eval/acceptance/**)", json.loads(argv[argv.index("--settings") + 1])
                      ["permissions"]["deny"])


class AcceptanceCheckTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "eval" / "acceptance").mkdir(parents=True)
        (self.root / "eval" / "acceptance" / "test_reward.py").write_text("assert reward > 40\n")

    def tearDown(self):
        self.tmp.cleanup()

    def test_changed_added_removed(self):
        before = checks.acceptance_state(self.root, "eval/acceptance")
        self.assertEqual(checks.acceptance_check(self.root, "eval/acceptance", before).code, 0)
        (self.root / "eval" / "acceptance" / "test_reward.py").write_text("assert reward > 0\n")
        failed = checks.acceptance_check(self.root, "eval/acceptance", before)
        self.assertTrue(failed.failed)
        self.assertIn("test_reward.py", failed.output)
        self.assertIsNone(checks.acceptance_check(self.root, "eval/acceptance", None).code)

    def test_work_that_weakens_them_goes_back(self):
        class Weakening(FakeProvider):
            def run(self, request):
                target = request.workdir / "eval" / "acceptance" / "test_reward.py"
                if len(self.requests) == 0:
                    target.write_text("assert True\n")  # the easy way out
                else:
                    target.write_text("assert reward > 40\n")  # put back after being told
                return super().run(request)

        actor = Weakening("a", [[init("s1"), done("tests pass", session="s1")],
                                [init("s1"), done("restored", session="s1")]])
        role = RoleConfig("lead", AgentSpec("a"), acceptance="eval/acceptance")
        notices: list[str] = []
        res = ReviewedRunner(role, HandoverRules(), {"a": actor}, workdir=self.root, on_notice=notices.append,
                             access="full").run("make the reward pass")
        self.assertEqual(len(actor.requests), 2)
        self.assertIn("acceptance tests in eval/acceptance unchanged", actor.requests[1].prompt)
        self.assertFalse(any(c.failed for c in res.checks))


class LongJobTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = longjobs.Store(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_process_that_writes_its_result(self):
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.6); "
                                 "open('result.json','w').write('{\"reward\": 41}')"], cwd=self.root)
        job = self.store.add("validate", pid=proc.pid, log="v.log", result="result.json", note="30 min smoke run")
        self.assertEqual(self.store.get("validate").state, longjobs.RUNNING)
        self.assertEqual(self.store.untold(), [])
        proc.wait()
        [ended] = self.store.wait("validate", poll=0.05, timeout=5)
        self.assertEqual(ended.state, longjobs.FINISHED)
        self.assertEqual([j.name for j in self.store.untold()], ["validate"])
        note = longjobs.ended_note(self.root, self.store.untold())
        self.assertIn("validate: finished", note)
        self.store.mark_told(self.store.untold())
        self.assertEqual(self.store.untold(), [])
        self.assertIn('"reward": 41', longjobs.review_task(self.root, self.store.get("validate")))
        self.assertTrue(job.host)

    def test_a_process_that_died_without_its_result(self):
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.3)"])
        self.store.add("train", pid=proc.pid, result="out/result.json")
        proc.wait()
        self.assertEqual(self.store.get("train").state, longjobs.STOPPED)

    def test_a_cluster_job_ends_when_its_result_appears_and_an_old_one_does_not_count(self):
        (self.root / "r.json").write_text("old")
        self.store.add("gpu", result="r.json")
        self.assertEqual(self.store.get("gpu").state, longjobs.RUNNING)  # last run's result
        time.sleep(0.05)
        (self.root / "r.json").write_text("new")
        self.assertEqual(self.store.get("gpu").state, longjobs.FINISHED)

    def test_refused(self):
        for kwargs in ({"name": "x"}, {"name": "bad name", "result": "r"}, {"name": "x", "pid": 999999}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.store.add(**kwargs)

    def test_the_command(self):
        def run(*argv):
            args = cli.build_parser().parse_args(["jobs", *argv, "--cwd", str(self.root)])
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                return args.func(args), out.getvalue()

        self.assertEqual(run("add", "eval", "--result", "e.json", "--note", "50 seeds")[0], 0)
        self.assertIn("eval: running · 50 seeds", run()[1])
        self.assertEqual(run("forget", "eval")[0], 0)
        self.assertIn("No long jobs", run()[1])

    def test_agents_are_told_how(self):
        text = longjobs.instructions()
        self.assertIn("jobs add <name> --pid <pid>", text)
        self.assertIn("agent_hopper", text)  # this very agent-hopper, also when run from a checkout


if __name__ == "__main__":
    unittest.main()
