import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from agent_hopper import cli, impact
from agent_hopper.checks import Check
from agent_hopper.providers.claude import ClaudeProvider
from agent_hopper.providers.codex import CodexProvider


def item(verdicts, before=None, after=None, states=("s1", "s2")):
    reviews = [{"verdict": v, "checks": before or {}, "state": states[0]} for v in verdicts]
    return impact.Item("x", reviews=reviews, after={"checks": after or {}, "state": states[1]})


class OutcomeTests(unittest.TestCase):
    def test_outcomes(self):
        for expected, args in {
            "approved": (["approve"],),
            "unclear": ([None],),
            "fixed": (["revise", "approve"], {"t": 1}, {"t": 0}),
            "broke": (["revise"], {"t": 0, "u": 1}, {"t": 1, "u": 0}),
            "changed": (["revise"], {"t": 0}, {"t": 0}),
            "ignored": (["revise"], {"t": 1}, {"t": 1}, ("s1", "s1")),
            "unknown": (["revise"], {"t": 1}, {"t": 0}, (None, None)),
        }.items():
            with self.subTest(expected):
                self.assertEqual(item(*args).outcome, expected)

    def test_a_check_that_could_not_run_proves_nothing(self):
        self.assertEqual(item(["revise"], {"t": 0}, {"t": None}).outcome, "changed")

    def test_read_verdict(self):
        read = impact.read_verdict
        self.assertEqual(read("approve"), ("approve", []))
        self.assertEqual(read('## Verdict\n**revise**\n\n1. first\n2. second\n   more\n\n## My reading\n3. no'),
                         ("revise", ["first", "second more"]))
        self.assertEqual(read("## Verdict\nrevise: 1. off by one"), ("revise", ["off by one"]))
        self.assertEqual(read("## Verdict\nrevise: the file is empty."), ("revise", ["the file is empty"]))
        self.assertEqual(read("Looks fine to me."), (None, []))

    def test_tokens_mean_the_same_for_every_provider(self):
        claude = {"input_tokens": 5, "cache_creation_input_tokens": 20, "cache_read_input_tokens": 100,
                  "output_tokens": 7}
        codex = {"input_tokens": 125, "cached_input_tokens": 100, "output_tokens": 7}
        same = {"input": 25, "cached": 100, "output": 7}
        self.assertEqual(ClaudeProvider().count_tokens(claude), same)
        self.assertEqual(CodexProvider().count_tokens(codex), same)
        self.assertEqual(CodexProvider().count_tokens({}), {})


class StatsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.workdir = Path(self.tmp.name)

    def stats(self, *args):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(["stats", "--cwd", str(self.workdir), *args]), 0)
        return out.getvalue()

    def record(self):
        ledger = impact.Ledger(self.workdir)
        ledger.review("1", task="Fix\nthe login", doer="a", reviewer="b", verdict="revise", issues=["crashes on ''"],
                      checks=[Check("pytest", 1)], state="s1")
        ledger.tokens("b", "review", {"input": 1200, "cached": 0, "output": 30})
        ledger.after("1", checks={"pytest": 0}, state="s2")
        return ledger

    def test_nothing_recorded(self):
        self.assertIn("Nothing recorded", self.stats())
        self.assertFalse((self.workdir / ".agent-hopper").exists())  # reading leaves nothing behind

    def test_summary_and_list(self):
        self.record()
        text = self.stats()
        self.assertIn("b checked 1 piece(s) of work", text)
        self.assertIn("1  Asked for changes: a failing check passes since", text)
        self.assertIn("1,200 input", text)
        self.assertNotIn("Fix the login", text)
        self.assertIn("Fix the login\n  - crashes on ''", self.stats("--list"))

    def test_json(self):
        self.record()
        data = json.loads(self.stats("--json"))
        self.assertEqual(data["work"][0]["outcome"], "fixed")
        self.assertEqual(data["reviewers"][0]["tokens"]["input"], 1200)

    def test_a_cut_off_line_is_skipped(self):
        ledger = self.record()
        with ledger.path.open("a") as f:
            f.write('{"kind": "rev')
        self.assertEqual(len(impact.items(ledger.events())), 1)


if __name__ == "__main__":
    unittest.main()


class SessionTotalTests(unittest.TestCase):
    """Codex reports a resumed session's totals: only the difference counts."""

    def test_the_difference_to_the_last_total_is_counted(self):
        from agent_hopper.config import AgentSpec
        from agent_hopper.handover import Attempt, ChainResult
        from agent_hopper.run import RunResult

        def chain(total_in, cached, out, session="s1"):
            result = RunResult("codex", ok=True, session_id=session,
                               usage={"input_tokens": total_in, "cached_input_tokens": cached, "output_tokens": out})
            return ChainResult(ok=True, final=result, attempts=[Attempt(AgentSpec("codex"), result)])

        providers = {"codex": CodexProvider()}
        with tempfile.TemporaryDirectory() as d:
            first = impact.chain_tokens(chain(1000, 800, 50), providers, Path(d))
            second = impact.chain_tokens(chain(2500, 2000, 120), providers, Path(d))
            other = impact.chain_tokens(chain(300, 100, 10, session="s2"), providers, Path(d))
        self.assertEqual(first, {"input": 200, "cached": 800, "output": 50})
        self.assertEqual(second, {"input": 300, "cached": 1200, "output": 70})
        self.assertEqual(other, {"input": 200, "cached": 100, "output": 10})
