"""Several conversations with a pair in one project (pair.sessions, cli.pick_session)."""

from __future__ import annotations

import contextlib
import io
import os
import tempfile
import tomllib
import unittest
from pathlib import Path

from agent_hopper import cli, config, front, pair

CFG = """
[providers.a]
[providers.b]
[roles.lead]
provider = "a"
partner = { provider = "b" }
"""


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cfg = config.parse(tomllib.loads(CFG), path=self.root / "agent-hopper.toml")

    def tearDown(self):
        self.tmp.cleanup()

    def talk(self, session: str | None, message: str) -> None:
        store = pair.PairStore(self.root, "lead", session)
        store.new_turn({"user": message, "answer": "", "at": "2026-12-30T10:00:00+00:00"})
        pair.touch_session(self.root, "lead", session or pair.MAIN)

    def test_the_main_session_is_where_it_always_was(self):
        self.assertEqual(pair.pair_dir(self.root, "lead", "main"), self.root / ".agent-hopper" / "pair")
        self.assertEqual(pair.pair_dir(self.root, "lead", "s2"),
                         self.root / ".agent-hopper" / "pair" / "sessions" / "s2")
        self.assertEqual(pair.pair_dir(self.root, "coder", "s2"),
                         self.root / ".agent-hopper" / "pair" / "roles" / "coder" / "sessions" / "s2")

    def test_a_new_session_leaves_the_others_alone(self):
        self.talk(None, "yürüyüşü düzelt")
        name, continuing = cli.pick_session(self.root, "lead", name=None, continue_=False)
        self.assertEqual((name, continuing), ("s2", False))
        pair.Pair(self.cfg, {}, _opts(self.root), session=name).reset()
        self.assertEqual(len(pair.PairStore(self.root, "lead").turns()), 1)  # main is untouched
        self.talk("s2", "eğitimi başlat")
        self.assertEqual([i.name for i in pair.sessions(self.root)], ["s2", "main"])
        self.assertEqual(pair.new_session_name(self.root), "s3")

    def test_continue_picks_the_only_one_or_asks(self):
        self.assertEqual(cli.pick_session(self.root, "lead", name=None, continue_=True), ("main", False))
        self.talk(None, "yürüyüşü düzelt")
        self.assertEqual(cli.pick_session(self.root, "lead", name=None, continue_=True), ("main", True))
        self.talk("egitim", "eğitimi başlat")
        said: list[str] = []
        answers = iter(["9", "main"])
        picked = cli.pick_session(self.root, "lead", name=None, continue_=True, ask=lambda q, d: next(answers),
                                  say=said.append)
        self.assertEqual(picked, ("main", True))
        self.assertTrue(any('"eğitimi başlat"' in line for line in said), said)
        self.assertIn("  pick a number from 1 to 2, or one of the names", said)
        self.assertEqual(cli.pick_session(self.root, "lead", name=None, continue_=True,
                                          ask=lambda q, d: d, say=said.append)[0], "egitim")  # 1: last used

    def test_by_name(self):
        self.talk("egitim", "eğitimi başlat")
        self.assertEqual(cli.pick_session(self.root, "lead", name="Egitim", continue_=False), ("egitim", True))
        self.assertEqual(cli.pick_session(self.root, "lead", name="yeni", continue_=False), ("yeni", False))
        with self.assertRaises(ValueError):
            cli.pick_session(self.root, "lead", name="bad name", continue_=False)

    def test_hooks_and_server_know_their_session(self):
        hooks = front.write_hooks(self.root, self.root / "agent-hopper.toml", "a", "lead", "egitim")
        self.assertIn("sessions/egitim/hooks", hooks["Stop"])
        self.assertIn("--session egitim", Path(hooks["Stop"]).read_text())
        spec = front.server_spec(self.root / "agent-hopper.toml", self.root, "a", session="egitim")
        self.assertEqual(spec.args[spec.args.index("--session") + 1], "egitim")
        args = cli.build_parser().parse_args(["pair-hook", "prompt", "--cwd", ".", "--front", "a",
                                              "--session", "egitim"])
        self.assertEqual(args.session, "egitim")

    def test_open_and_forget(self):
        self.talk("egitim", "eğitimi başlat")
        pair.touch_session(self.root, "lead", "egitim", pid=os.getpid())
        self.assertTrue(pair.session_info(self.root, "lead", "egitim").open)
        self.talk(None, "yürüyüş")
        self.assertTrue(pair.forget_session(self.root, "lead", "main"))
        self.assertEqual([i.name for i in pair.sessions(self.root)], ["egitim"])  # the others stay

    def test_the_sessions_command(self):
        self.talk(None, "yürüyüşü düzelt")
        self.talk("egitim", "eğitimi başlat")
        out = io.StringIO()
        args = cli.build_parser().parse_args(["--config", str(self.cfg.path), "sessions", "--cwd", str(self.root)])
        (self.root / "agent-hopper.toml").write_text(CFG)
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            cli.cmd_sessions(args)
        self.assertIn('"eğitimi başlat"', out.getvalue())
        self.assertIn("agent-hopper --session <name>", out.getvalue())


def _opts(root: Path):
    from agent_hopper import orchestrator
    return orchestrator.RunOptions(workdir=root)


if __name__ == "__main__":
    unittest.main()
