"""Roles with names of their own: purpose, delegation, pairs on any role, the front role."""

from __future__ import annotations

import io
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

from agent_hopper import chat, cli, config, delegate, front, orchestrator, pair, reception, wizard
from agent_hopper.config import AgentSpec
from tests.test_config import PROVIDERS
from tests.test_handover import FakeProvider, done, init

CUSTOM = """
[providers.a]
[providers.b]
[team]
front = "architect"
[roles.architect]
does = "designs and reviews"
provider = "a"
partner = { provider = "b" }
delegates_to = ["coder", "video"]
[roles.coder]
does = "writes code"
provider = "b"
delegates_to = ["video"]
[roles.video]
does = "ffmpeg jobs"
provider = "a"
access = "full"
"""


def parse(text: str, path: Path | None = None) -> config.Config:
    return config.parse(tomllib.loads(text), path=path)


class CustomConfigTests(unittest.TestCase):
    def test_roles_with_their_own_names_round_trip(self):
        cfg = parse(CUSTOM)
        self.assertEqual(list(cfg.roles), ["architect", "coder", "video"])
        self.assertEqual(cfg.roles["architect"].about, "designs and reviews")
        self.assertEqual(cfg.roles["architect"].partner, AgentSpec("b"))
        self.assertEqual(cfg.delegates("architect"), ["coder", "video"])
        self.assertEqual(cfg.delegates("video"), [])
        self.assertEqual((cfg.front_role(), cfg.default_role()), ("architect", "architect"))
        again = parse(config.render(cfg))
        self.assertEqual(again.roles, cfg.roles)
        self.assertEqual(again.front, "architect")
        self.assertFalse([i for i in config.validate(cfg, PROVIDERS_AB) if i.level == "error"])

    def test_built_in_roles_keep_their_meaning(self):
        cfg = parse('[roles.receptionist]\nprovider = "a"\n[roles.lead]\nprovider = "a"\n'
                    '[roles.mid]\nprovider = "a"\n[roles.simple]\nprovider = "a"\n')
        self.assertEqual(cfg.delegates("lead"), ["mid", "simple"])  # the old default
        self.assertEqual(cfg.delegates("receptionist"), [])
        self.assertEqual(cfg.work_roles(), ["lead", "mid", "simple"])
        self.assertEqual((cfg.front_role(), cfg.default_role()), ("receptionist", "lead"))
        self.assertIn("finds the problem", cfg.roles["lead"].about)
        lead_alone = parse('[roles.lead]\nprovider = "a"\ndelegates_to = []\n[roles.mid]\nprovider = "a"\n')
        self.assertEqual(lead_alone.delegates("lead"), [])  # said so explicitly

    def test_delegation_mistakes_are_errors(self):
        def errors(text):
            return {i.where: i.message for i in config.validate(parse(text), PROVIDERS_AB) if i.level == "error"}

        base = '[providers.a]\n[roles.x]\ndoes = "x"\nprovider = "a"\n'
        self.assertIn("no role named", errors(base + 'delegates_to = ["nobody"]\n')["roles.x.delegates_to"])
        self.assertIn("itself", errors(base + 'delegates_to = ["x"]\n')["roles.x.delegates_to"])
        circle = (base + 'delegates_to = ["y"]\n[roles.y]\ndoes = "y"\nprovider = "a"\ndelegates_to = ["z"]\n'
                  '[roles.z]\ndoes = "z"\nprovider = "a"\ndelegates_to = ["x"]\n')
        self.assertIn("x -> y -> z -> x", errors(circle)["roles"])
        self.assertIn("no role named", errors(base + '[team]\nfront = "boss"\n')["team.front"])

    def test_a_custom_role_should_say_what_it_does(self):
        cfg = parse('[providers.a]\n[roles.helper]\nprovider = "a"\n')
        warnings = {i.where for i in config.validate(cfg, PROVIDERS_AB) if i.level == "warning"}
        self.assertIn("roles.helper.does", warnings)


PROVIDERS_AB = {"a": PROVIDERS["alpha"], "b": PROVIDERS["beta"]}


class DelegationTests(unittest.TestCase):
    def test_each_server_serves_exactly_one_role(self):
        cfg = parse(CUSTOM)
        self.assertEqual(delegate.tool_definition(cfg, "architect")["inputSchema"]["properties"]["role"]["enum"],
                         ["coder", "video"])
        self.assertIsNone(delegate.refusal(cfg, "architect", None))
        self.assertIsNone(delegate.refusal(cfg, "coder", "coder"))  # a coder subtask delegates on to video
        self.assertIn("not to this coder subtask", delegate.refusal(cfg, "architect", "coder"))
        self.assertIn("delegates to nobody", delegate.refusal(cfg, "video", None))
        spec = delegate.server_spec(Path("c.toml"), Path("."), role="coder")
        self.assertEqual(spec.args[spec.args.index("--role") + 1], "coder")

    def test_instructions_describe_the_roles_and_their_pairs(self):
        cfg = parse(CUSTOM.replace('[roles.coder]\ndoes = "writes code"\nprovider = "b"\n',
                                   '[roles.coder]\ndoes = "writes code"\nprovider = "b"\npartner = { provider = "a" }\n'))
        text = delegate.delegator_instructions(cfg, "architect")
        self.assertIn("You are the architect agent", text)
        self.assertIn("- coder: writes code (agent: b (default model), with a (default model) as a pair", text)
        self.assertIn("- video: ffmpeg jobs", text)

    def test_any_delegating_role_gets_the_tool(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = parse(CUSTOM, path=Path(d) / "agent-hopper.toml")
            provider = FakeProvider("b", [[init("s1"), done("ok")]])
            provider.supports_mcp = True  # like Claude Code and Codex
            opts = orchestrator.RunOptions(workdir=Path(d), poll_interval=30, track=False)
            orchestrator.run_role(cfg, "coder", "task", providers={"a": provider, "b": provider}, opts=opts,
                                  on_event=lambda *a: None, on_notice=lambda t: None)
            request = provider.requests[0]
            [server] = request.mcp_servers
            self.assertEqual(server.args[server.args.index("--role") + 1], "coder")
            self.assertIn("- video: ffmpeg jobs", request.system_prompt)

    def test_a_subtask_for_a_pair_runs_as_a_pair(self):
        cfg = parse(CUSTOM.replace('[roles.video]\ndoes = "ffmpeg jobs"\nprovider = "a"\n',
                                   '[roles.video]\ndoes = "ffmpeg jobs"\nprovider = "a"\npartner = { provider = "b" }\n'))
        with tempfile.TemporaryDirectory() as d, mock.patch.object(pair, "Pair") as fake_pair:
            fake_pair.return_value.run.return_value = pair.TurnResult(answer="cut it", members=["a", "b"])
            ok, text = delegate.make_subtask_runner(cfg, Path(d), None)("video", "cut the clip")
        self.assertTrue(ok)
        self.assertEqual(fake_pair.call_args.kwargs["role"], "video")
        self.assertIn("video subtask finished (pair: a and b", text)
        self.assertIn("cut it", text)


class PairAnyRoleTests(unittest.TestCase):
    def test_each_role_keeps_its_pair_apart(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(pair.pair_dir(Path(d)), Path(d) / ".agent-hopper" / "pair")  # lead: as before
            self.assertEqual(pair.pair_dir(Path(d), "architect"),
                             Path(d) / ".agent-hopper" / "pair" / "roles" / "architect")
            cfg = parse(CUSTOM)
            p = pair.Pair(cfg, {}, orchestrator.RunOptions(workdir=Path(d)), role="architect")
            self.assertEqual(p.store.dir, pair.pair_dir(Path(d), "architect"))
            self.assertEqual(p.a.chain.name, "architect")
            self.assertIn("architect of this project (designs and reviews)",
                          front.instructions(p, p.a, hooks=True))
            self.assertEqual(front.inbox_dir(Path(d), "architect"), p.store.dir / "inbox")

    def test_the_receptionist_dispatches_to_any_pair(self):
        cfg = parse('[roles.receptionist]\nprovider = "a"\n' + CUSTOM.replace('[team]\nfront = "architect"\n', ''))
        with tempfile.TemporaryDirectory() as d:
            r = reception.Reception(cfg, orchestrator.RunOptions(workdir=Path(d), track=False))
            with mock.patch.object(r, "_pair", return_value=(True, "pair answer")) as to_pair:
                self.assertEqual(r.dispatch({"role": "architect", "task": "design it"}, lambda t: None),
                                 (True, "pair answer"))
            to_pair.assert_called_once()
            self.assertEqual(to_pair.call_args.args[0], "architect")
            text = reception.instructions(cfg)
            self.assertIn("- architect: designs and reviews (a (default model) with b (default model) as a pair", text)


class ChatFrontTests(unittest.TestCase):
    def test_without_a_receptionist_messages_go_to_the_front_role(self):
        cfg = parse(CUSTOM.replace('front = "architect"', 'front = "coder"'))
        with tempfile.TemporaryDirectory() as d:
            c = chat.Chat(cfg, {}, orchestrator.RunOptions(workdir=Path(d)), out=io.StringIO(), err=io.StringIO())
            self.assertEqual(c.front, "coder")
            self.assertIsNone(c.pair)  # coder has no partner
            with mock.patch.object(c, "_run_job") as job:
                c.handle("fix the bug")
            self.assertEqual(job.call_args.args[0], "coder")
            with mock.patch.object(c, "_pair_turn") as turn:
                c.handle("/role architect")
                c.handle("design the next part")
            self.assertEqual(turn.call_args.kwargs["role"], "architect")  # a pair, so a pair turn


class FrontCommandTests(unittest.TestCase):
    def launch(self, text: str) -> list[str]:
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "agent-hopper.toml"
            path.write_text(text, encoding="utf-8")
            captured = {}

            def fake_exec(file, argv, env):
                captured["argv"] = argv
                raise SystemExit(0)

            with mock.patch("os.execvpe", fake_exec), mock.patch("os.chdir"), \
                    mock.patch("shutil.which", return_value="/usr/bin/claude"), \
                    mock.patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
                cli.main(["--config", str(path), "--no-status"])
            return captured["argv"]

    def test_a_front_role_without_partner_opens_its_own_cli_with_its_delegate_tool(self):
        argv = self.launch('[providers.claude]\n[team]\nfront = "boss"\n'
                           '[roles.boss]\ndoes = "runs the project"\nprovider = "claude"\nmodel = "opus"\n'
                           'delegates_to = ["helper"]\n'
                           '[roles.helper]\ndoes = "small jobs"\nprovider = "claude"\nmodel = "haiku"\n')
        self.assertEqual(argv[0], "claude")
        mcp = argv[argv.index("--mcp-config") + 1]
        self.assertIn('"mcp-delegate"', mcp)
        self.assertIn('"boss"', mcp)
        system = argv[argv.index("--append-system-prompt") + 1]
        self.assertIn("You are the boss agent of this project: runs the project.", system)
        self.assertIn("- helper: small jobs", system)


class CustomWizardTests(unittest.TestCase):
    def test_build_a_team_with_a_pair_and_delegation(self):
        answers = iter([
            "custom",
            "architect", "designs things", "strong", "",           # name, does, strength, subscription
            "y", "",                                                # a pair: partner beta
            "y",                                                    # the details, asked once
            "", "", "", "",                                         # models and efforts: big high, big high
            "", "",                                                 # no fallbacks (lead, partner)
            "auto",                                                 # when the partner joins
            "",                                                     # access
            "",                                                     # checks: none
            "y",                                                    # another role
            "video", "ffmpeg jobs", "light", "",
            "n", "", "", "", "full", "ffprobe out.mp4",              # model, effort, fallbacks, access, checks
            "n",                                                    # no more roles
            "video", "",                                            # architect -> video; video -> nobody
            "architect",                                            # talk to architect
        ])
        said = []
        cfg = wizard.guided(PROVIDERS, lambda prompt, default: next(answers) or default, said.append)
        self.assertEqual(cfg.front, "architect")
        architect, video = cfg.roles["architect"], cfg.roles["video"]
        self.assertEqual((architect.does, architect.partner.provider), ("designs things", "beta"))
        self.assertEqual(architect.delegates_to, ["video"])
        self.assertEqual((video.primary, video.access, video.delegates_to), (AgentSpec("alpha", "small", "low"),
                                                                             "full", None))
        self.assertEqual((architect.checks, video.checks), ([], ["ffprobe out.mp4"]))
        self.assertFalse([i for i in config.validate(cfg, PROVIDERS) if i.level == "error"])
        self.assertEqual(parse(config.render(cfg)).roles, cfg.roles)

    def test_without_the_details_a_role_gets_the_suggested_settings(self):
        answers = iter(["custom", "coder", "writes code", "medium", "beta", "y", "", "", "", "n", ""])
        cfg = wizard.guided(PROVIDERS, lambda prompt, default: next(answers) or default, lambda s: None)
        coder = cfg.roles["coder"]
        self.assertEqual((coder.primary, coder.partner), (AgentSpec("beta", "small", "low"),
                                                          AgentSpec("alpha", "small", "low")))
        self.assertEqual((coder.partner_when, coder.access, coder.fallbacks), ("auto", "workspace-write", []))

    def test_a_circle_is_broken_and_said(self):
        answers = iter(["custom",
                        "x", "does x", "", "", "n", "", "",       # no pair, no details, no checks
                        "y", "y", "does y", "", "", "n", "",
                        "n",
                        "y", "x",                                  # x -> y, y -> x: a circle
                        ""])
        said = []
        cfg = wizard.guided(PROVIDERS, lambda prompt, default: next(answers) or default, said.append)
        self.assertEqual((cfg.roles["x"].delegates_to, cfg.roles["y"].delegates_to), (["y"], None))
        self.assertTrue(any("so y no longer hands work to x" in line for line in said))


if __name__ == "__main__":
    unittest.main()
