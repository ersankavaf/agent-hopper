from __future__ import annotations

import contextlib
import io
import os
import tempfile
import tomllib
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from agent_hopper import cli, config, wizard
from agent_hopper.config import AgentSpec, ConfigError, parse, render, validate
from agent_hopper.providers.base import ModelInfo, Provider, Recommendation
from agent_hopper.providers.codex import _recommend, parse_models
from agent_hopper.quota import QuotaReport, QuotaWindow

EFFORTS = ("low", "medium", "high")


class FakeProvider(Provider):
    name = "alpha"
    display_name = "Alpha"
    models = {"big": "lead", "small": "simple"}

    def read_quota(self, *, allow_spend=False):
        return QuotaReport(self.name)

    def list_models(self):
        return [ModelInfo(m, efforts=EFFORTS) for m in self.models]

    def recommend(self, tier):
        return Recommendation("big" if tier == "lead" else "small", "high" if tier == "lead" else "low")


class OtherProvider(FakeProvider):
    name = "beta"
    display_name = "Beta"


PROVIDERS = {"alpha": FakeProvider(), "beta": OtherProvider()}

GOOD = """
version = 1
[providers.alpha]
enabled = true
[providers.beta]
enabled = true

[handover]
wrap_up_remaining = "5%"
switch_remaining = 0.03

[roles.lead]
provider = "alpha"
model = "big"
effort = "high"
fallbacks = [{ provider = "beta", model = "big", effort = "high" }]
critic = { provider = "beta", model = "big", effort = "high" }
critic_rounds = 3

[roles.simple]
provider = "alpha"
model = "small"
fallbacks = [{ provider = "beta", model = "small" }]
"""


def load_text(text: str) -> config.Config:
    return parse(tomllib.loads(text))


class ParseTests(unittest.TestCase):
    def test_good_file(self):
        cfg = load_text(GOOD)
        self.assertEqual(cfg.enabled_providers, ["alpha", "beta"])
        self.assertEqual(cfg.handover.wrap_up_remaining, 0.05)
        self.assertEqual(cfg.handover.switch_remaining, 0.03)
        lead = cfg.roles["lead"]
        self.assertEqual(lead.primary, AgentSpec("alpha", "big", "high"))
        self.assertEqual(lead.critic_rounds, 3)
        self.assertEqual(list(cfg.roles), ["lead", "simple"])

    def test_render_round_trips(self):
        cfg = load_text(GOOD)
        again = load_text(render(cfg))
        self.assertEqual(again.roles, cfg.roles)
        self.assertEqual(again.handover, cfg.handover)
        self.assertEqual(again.providers, cfg.providers)

    def test_fraction_forms(self):
        self.assertEqual(config.parse_fraction("5%", "x"), 0.05)
        self.assertEqual(config.parse_fraction(0.1, "x"), 0.1)
        for bad in ("five", "150%", -0.1, True):
            with self.assertRaises(ConfigError):
                config.parse_fraction(bad, "x")

    def test_shape_errors(self):
        cases = {
            "bad role name": '[roles."Big Boss"]\nprovider = "alpha"',
            "receptionist pair": '[roles.receptionist]\nprovider = "alpha"\npartner = { provider = "beta" }',
            "receptionist delegates": '[roles.receptionist]\nprovider = "alpha"\ndelegates_to = ["lead"]',
            "team key": '[team]\nboss = "x"',
            "missing provider": '[roles.lead]\nmodel = "big"',
            "typo key": '[roles.lead]\nprovider = "alpha"\nmodle = "big"',
            "receptionist critic": '[roles.receptionist]\nprovider = "alpha"\ncritic = { provider = "beta" }',
            "partner_when without a partner": '[roles.lead]\nprovider = "alpha"\npartner_when = "auto"',
            "bad partner_when": '[roles.lead]\nprovider = "alpha"\npartner = { provider = "beta" }\n'
                                'partner_when = "maybe"',
            "checks is not a list": '[roles.lead]\nprovider = "alpha"\nchecks = "pytest"',
            "a check that needs a shell": '[roles.lead]\nprovider = "alpha"\nchecks = ["a && b"]',
            "bad rounds": '[roles.lead]\nprovider = "alpha"\ncritic_rounds = 0',
            "future version": "version = 2",
            "partner fallback without a partner": '[roles.lead]\nprovider = "alpha"\n'
                                                   'partner_fallbacks = [{ provider = "beta" }]',
            "unknown top key": "colour = 1",
        }
        for label, text in cases.items():
            with self.subTest(label), self.assertRaises(ConfigError):
                load_text(text)

    def test_partner_when_and_checks_round_trip(self):
        text = ('[providers.alpha]\n[providers.beta]\n[roles.lead]\nprovider = "alpha"\npartner = { provider = "beta" }\n'
                'partner_when = "auto"\nchecks = ["A=1 pytest -k \\"x y\\"", "ruff check"]')
        cfg = config.parse(tomllib.loads(text))
        self.assertEqual(cfg.roles["lead"].checks, ['A=1 pytest -k "x y"', "ruff check"])
        self.assertEqual(config.parse(tomllib.loads(config.render(cfg))).roles, cfg.roles)

    def test_partner_fallbacks_round_trip_and_warn_on_a_shared_quota(self):
        text = ('[providers.alpha]\n[providers.beta]\n[roles.lead]\nprovider = "alpha"\n'
                'partner = { provider = "beta", model = "big" }\n'
                'partner_fallbacks = [{ provider = "alpha", model = "small" }, { provider = "beta" }]')
        cfg = load_text(text)
        self.assertEqual(cfg.roles["lead"].partner_fallbacks,
                         [AgentSpec("alpha", "small", None), AgentSpec("beta", None, None)])
        self.assertEqual(parse(tomllib.loads(render(cfg))).roles["lead"], cfg.roles["lead"])
        where = {i.where for i in validate(cfg, PROVIDERS)}
        self.assertIn("roles.lead.partner_fallbacks[1]", where)  # same provider as the partner

    def test_a_newer_config_version_says_to_update(self):
        with self.assertRaisesRegex(ConfigError, "newer agent-hopper.*uv tool upgrade agent-hopper"):
            load_text("version = 2")


class ValidateTests(unittest.TestCase):
    def issues(self, text):
        return {(i.level, i.where): i.message for i in validate(load_text(text), PROVIDERS)}

    def test_good_file_has_no_errors(self):
        self.assertFalse([i for i in validate(load_text(GOOD), PROVIDERS) if i.level == "error"])

    def test_unknown_and_disabled_provider(self):
        got = self.issues('[providers.alpha]\nenabled = false\n[providers.gamma]\n'
                          '[roles.lead]\nprovider = "alpha"')
        self.assertIn(("error", "providers.gamma"), got)
        self.assertIn(("error", "roles.lead"), got)  # alpha is disabled

    def test_effort_and_model_checked_by_plugin(self):
        got = self.issues('[providers.alpha]\n[roles.lead]\nprovider = "alpha"\nmodel = "huge"\neffort = "insane"')
        levels = sorted(level for level, where in got if where == "roles.lead")
        self.assertEqual(levels, ["error", "warning"])  # bad effort = error, unknown model = warning

    def test_no_working_role_and_fallback_warnings(self):
        got = self.issues('[providers.alpha]\n[roles.receptionist]\nprovider = "alpha"')
        self.assertIn(("error", "roles"), got)  # a receptionist alone has nobody to route to
        got = self.issues('[providers.alpha]\n[roles.simple]\nprovider = "alpha"')
        self.assertNotIn(("error", "roles"), got)  # lead is no longer required
        self.assertIn("cannot hand over", got[("warning", "roles.simple")])

    def test_switch_must_come_after_wrap_up(self):
        got = self.issues(GOOD.replace('wrap_up_remaining = "5%"', 'wrap_up_remaining = "1%"'))
        self.assertIn(("error", "handover"), got)


class AccessTests(unittest.TestCase):
    def test_effective_access(self):
        ea = config.effective_access
        self.assertEqual(ea(None, None), "workspace-write")
        self.assertEqual(ea("full", None), "full")             # the role's own level
        self.assertEqual(ea(None, "full"), "full")             # the run's level for roles without one
        self.assertEqual(ea("full", "read-only"), "read-only")  # --access is a ceiling
        self.assertEqual(ea("read-only", "full"), "read-only")

    def test_parse_render_and_errors(self):
        cfg = load_text(GOOD.replace('[roles.simple]\nprovider = "alpha"', '[roles.simple]\nprovider = "alpha"\naccess = "full"'))
        self.assertEqual(cfg.roles["simple"].access, "full")
        self.assertEqual(load_text(render(cfg)).roles["simple"].access, "full")
        warnings = [i for i in validate(cfg, PROVIDERS) if i.where == "roles.simple.access"]
        self.assertEqual([w.level for w in warnings], ["warning"])
        for bad in ('[roles.lead]\nprovider = "alpha"\naccess = "root"',
                    '[roles.receptionist]\nprovider = "alpha"\naccess = "full"'):
            with self.subTest(bad), self.assertRaises(ConfigError):
                load_text(bad)

    def test_delegate_server_passes_only_a_ceiling(self):
        from agent_hopper import delegate
        self.assertNotIn("--max-access", delegate.server_spec(Path("/c.toml"), Path("/w")).args)
        args = delegate.server_spec(Path("/c.toml"), Path("/w"), "read-only").args
        self.assertEqual(args[args.index("--max-access") + 1], "read-only")

    def test_lead_is_told_what_each_role_may_do(self):
        from agent_hopper import delegate
        cfg = load_text(GOOD.replace('[roles.simple]\nprovider = "alpha"', '[roles.simple]\nprovider = "alpha"\naccess = "full"'))
        self.assertIn("run shell commands", delegate.delegator_instructions(cfg, "lead"))


class FindConfigTests(unittest.TestCase):
    def test_precedence(self):
        with tempfile.TemporaryDirectory() as d:
            local = Path(d, config.FILE_NAME)
            local.write_text("version = 1\n")
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("AGENT_HOPPER_CONFIG", None)
                self.assertEqual(config.find_config(cwd=Path(d)), local)
                os.environ["AGENT_HOPPER_CONFIG"] = "/tmp/env.toml"
                self.assertEqual(config.find_config(cwd=Path(d)), Path("/tmp/env.toml"))
                self.assertEqual(config.find_config("x.toml", cwd=Path(d)), Path("x.toml"))


class GuidedSetupTests(unittest.TestCase):
    """`agent-hopper configure`: the lead-pair questions."""

    def run_guided(self, answers, current=None):
        feed = iter(answers)
        said = []
        cfg = wizard.guided(PROVIDERS, lambda prompt, default: next(feed, "") or default, said.append, current)
        return cfg, said

    def test_enter_everywhere_gives_a_pair_of_the_two_subscriptions(self):
        cfg, said = self.run_guided([""] * 9)  # setup, lead and its model, partner and its model, tests, go on
        lead = cfg.roles["lead"]
        self.assertEqual(list(cfg.roles), ["lead"])
        self.assertEqual(lead.primary, AgentSpec("alpha", "big", "high"))
        self.assertEqual(lead.partner, AgentSpec("beta", "big", "high"))
        self.assertEqual((lead.access, lead.critic_rounds, lead.fallbacks, lead.critic, lead.partner_when),
                         ("workspace-write", 2, [], None, "auto"))
        self.assertFalse([i for i in validate(cfg, PROVIDERS) if i.level == "error"])
        self.assertEqual(config.parse(tomllib.loads(config.render(cfg))).roles["lead"], lead)
        self.assertTrue(any("which model" in line for line in said))  # the models are always yours to choose
        self.assertFalse(any("runs out of quota" in line for line in said))  # the advanced ones were not asked

    def test_only_the_basics_are_asked_unless_you_want_the_details(self):
        prompts = []

        def ask(prompt, default):
            prompts.append(prompt)
            return default
        wizard.guided(PROVIDERS, ask, lambda text: None)
        self.assertEqual(len(prompts), 9)  # setup; lead: subscription, model, effort; partner: same; tests; go on
        self.assertEqual(prompts[-1], "  choose (number or name)")

    def test_numbers_names_and_a_model_the_list_does_not_know(self):
        cfg, said = self.run_guided([
            "1",                 # pair
            "2", "my-model", "",  # lead: beta, its own model name, effort default
            "alpha", "9", "1", "low",  # partner: alpha, 9 is out of range so asked again, big, low
            "none",              # no tests
            "advanced",          # the advanced settings
            "", "",              # no fallbacks
            "2",                 # every message goes to both
            "3",                 # full access
            "x", "5",            # rounds: asked again
        ])
        lead = cfg.roles["lead"]
        self.assertEqual(lead.primary, AgentSpec("beta", "my-model", "high"))
        self.assertEqual(lead.partner, AgentSpec("alpha", "big", "low"))
        self.assertEqual((lead.access, lead.critic_rounds), ("full", 5))
        self.assertEqual(lead.partner_when, "always")
        self.assertIn("  pick a number from 1 to 2", said)

    def test_the_recommended_choice_is_the_default(self):
        cfg, said = self.run_guided([""] * 8 + ["2"])
        self.assertEqual(cfg.roles["lead"].partner_when, "auto")
        self.assertTrue(any(line.startswith("  *1. auto  - ") and line.endswith("(recommended)") for line in said))

    def test_with_claude_auto_access_and_a_turn_limit_are_suggested(self):
        class ClaudeLike(FakeProvider):
            name = "claude"

        providers = {"claude": ClaudeLike(), "beta": OtherProvider()}
        said = []
        cfg = wizard.guided(providers, lambda prompt, default: default, said.append)
        lead = cfg.roles["lead"]
        self.assertEqual((lead.access, lead.max_turns, lead.partner_when), ("auto", 200, "auto"))
        said.clear()
        detailed = wizard.guided(providers, lambda prompt, default: "advanced" if said and "advanced" in said[-1]
                                 else default, said.append)
        self.assertEqual((detailed.roles["lead"].access, detailed.roles["lead"].max_turns), ("auto", 200))
        self.assertTrue(any(line.startswith("  *4. auto  - ") and line.endswith("(recommended)") for line in said))
        kept = wizard.guided(providers, lambda prompt, default: default, said.append, current=cfg)
        self.assertEqual((kept.roles["lead"].access, kept.roles["lead"].max_turns), ("auto", 200))
        old = config.parse(tomllib.loads(config.render(cfg).replace('access = "auto"', 'access = "full"')
                                         .replace("max_turns = 200\n", "")))
        kept = wizard.guided(providers, lambda prompt, default: default, said.append, current=old)
        self.assertEqual((kept.roles["lead"].access, kept.roles["lead"].max_turns), ("full", None))  # as it was

    def test_checks_are_asked_with_what_the_project_suggests(self):
        feed = iter([""] * 9)
        cfg = wizard.guided(PROVIDERS, lambda prompt, default: next(feed) or default, lambda text: None,
                            suggest_checks=["python3 -m pytest -q", "ruff check ."])
        self.assertEqual(cfg.roles["lead"].checks, ["python3 -m pytest -q", "ruff check ."])
        feed = iter([""] * 7 + ["make test; a | b", "none", ""])
        said = []
        cfg = wizard.guided(PROVIDERS, lambda prompt, default: next(feed) or default, said.append,
                            suggest_checks=["pytest"])
        self.assertEqual(cfg.roles["lead"].checks, [])
        self.assertTrue(any("without a shell" in line for line in said))

    def test_an_existing_file_gives_the_defaults(self):
        current = config.parse(tomllib.loads(config.render(config.Config(
            providers={"alpha": config.ProviderSettings(), "beta": config.ProviderSettings()},
            roles={"lead": config.RoleConfig("lead", AgentSpec("beta", "small", "low"), critic_rounds=3,
                                             access="full", partner=AgentSpec("alpha", "small", "medium"))},
            handover=config.HandoverRules(wrap_up_remaining=0.2, switch_remaining=0.1)))))
        for details in ("continue", "advanced"):
            cfg, _ = self.run_guided([""] * 8 + [details] + [""] * 12, current)
            lead = cfg.roles["lead"]
            self.assertEqual(lead.primary, AgentSpec("beta", "small", "low"))
            self.assertEqual(lead.partner, AgentSpec("alpha", "small", "medium"))
            self.assertEqual((lead.access, lead.critic_rounds, cfg.handover.wrap_up_remaining, lead.partner_when),
                             ("full", 3, 0.2, "always"))

    def test_fallbacks_for_both_members_list_other_subscriptions_first(self):
        cfg, said = self.run_guided([
            "", "", "", "",           # pair; lead alpha big high
            "", "", "",               # partner beta big high
            "", "advanced",           # no tests; the advanced settings
            "choose", "", "", "", "n",  # lead fallback: beta comes first (alpha is the lead), big, high, no more
            "none",                   # partner: no fallback
            "", "", "",               # when the partner joins, access, rounds
        ])
        lead = cfg.roles["lead"]
        self.assertEqual(lead.fallbacks, [AgentSpec("beta", "big", "high")])
        self.assertEqual(lead.partner_fallbacks, [])
        self.assertIn("\nWhen the partner runs out of quota, who takes over?", said)

    def test_an_existing_file_keeps_its_fallbacks(self):
        current = config.Config(
            providers={"alpha": config.ProviderSettings(), "beta": config.ProviderSettings()},
            roles={"lead": config.RoleConfig("lead", AgentSpec("alpha", "big", "high"),
                                             [AgentSpec("beta", "small", "low")], partner=AgentSpec("beta", "big"),
                                             partner_fallbacks=[AgentSpec("alpha", "small", "low")])})
        cfg, _ = self.run_guided([""] * 9, current)
        self.assertEqual(cfg.roles["lead"].fallbacks, [AgentSpec("beta", "small", "low")])
        self.assertEqual(cfg.roles["lead"].partner_fallbacks, [AgentSpec("alpha", "small", "low")])
        cfg, said = self.run_guided([""] * 8 + ["advanced"] + [""] * 12, current)
        self.assertEqual(cfg.roles["lead"].fallbacks, [AgentSpec("beta", "small", "low")])
        self.assertTrue(any(line.startswith("  *1. keep  - as now: ") for line in said))

    def test_quota_is_shown_and_an_unusable_subscription_is_not_the_default(self):
        quota = {"alpha": QuotaReport("alpha", blocked=True, note="no plan"),
                 "beta": QuotaReport("beta", windows=[QuotaWindow("five_hour", "5h", 0.25)])}
        feed = iter([""] * 9)
        said = []
        cfg = wizard.guided(PROVIDERS, lambda prompt, default: next(feed) or default, said.append, None, quota)
        self.assertEqual(cfg.roles["lead"].primary.provider, "beta")  # alpha has no plan
        self.assertTrue(any(line.startswith("   1. alpha  - Alpha  [not available: no plan]") for line in said))
        self.assertTrue(any(line.startswith("  *2. beta  - Beta  [25% of quota used]") for line in said))
        self.assertEqual(cfg.roles["lead"].partner.provider, "beta")  # alpha cannot be the partner either

    def test_a_terminal_gets_menus(self):
        class Menus:
            def __init__(self):
                self.menus, self.confirms = [], []

            def __call__(self, prompt, default):
                return default

            def menu(self, question, options, default, free_text=False):
                self.menus.append((question, default))
                return default

            def confirm(self, question, default):
                self.confirms.append((question, default))
                return default
        ask, said = Menus(), []
        cfg = wizard.guided(PROVIDERS, ask, said.append)
        self.assertEqual(len(ask.menus), 8)  # setup; subscription, model, effort twice; go on
        self.assertEqual(ask.menus[-1][1], "continue")  # the advanced settings only if you say so
        self.assertFalse(any(line.startswith("  *") for line in said))  # no numbered lists
        self.assertEqual(cfg.roles["lead"].partner.provider, "beta")

    def test_configure_asks_before_replacing_a_file_and_keeps_a_backup(self):
        with tempfile.TemporaryDirectory() as d:
            target = Path(d) / "agent-hopper.toml"
            target.write_text(GOOD, encoding="utf-8")
            args = cli.build_parser().parse_args(["configure", "--path", str(target)])
            with mock.patch.object(cli, "_installed_providers", return_value=PROVIDERS), \
                    mock.patch("builtins.input", side_effect=[""] * 9 + ["n"]), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(args.func(args), 1)
            self.assertEqual(target.read_text(encoding="utf-8"), GOOD)
            with mock.patch.object(cli, "_installed_providers", return_value=PROVIDERS), \
                    mock.patch("builtins.input", side_effect=[""] * 10), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(args.func(args), 0)
            self.assertEqual((Path(d) / "agent-hopper.toml.bak").read_text(encoding="utf-8"), GOOD)
            self.assertIsNotNone(config.load(target).roles["lead"].partner)


class WizardTests(unittest.TestCase):
    def test_defaults_use_other_provider_as_fallback_and_critic(self):
        cfg = wizard.default_config(PROVIDERS, lead="alpha")
        self.assertEqual(list(cfg.roles), list(config.ROLES))
        lead = cfg.roles["lead"]
        self.assertEqual(lead.primary, AgentSpec("alpha", "big", "high"))
        self.assertEqual(lead.fallbacks, [AgentSpec("beta", "big", "high")])
        self.assertEqual(lead.critic, AgentSpec("beta", "big", "high"))
        self.assertIsNone(cfg.roles["mid"].critic)
        self.assertFalse([i for i in validate(cfg, PROVIDERS) if i.level == "error"])

    def test_single_provider_has_no_fallbacks(self):
        cfg = wizard.default_config({"alpha": FakeProvider()})
        self.assertEqual(cfg.roles["lead"].fallbacks, [])
        self.assertIsNone(cfg.roles["lead"].critic)

    def test_interactive_with_scripted_answers(self):
        answers = iter([
            "alpha,beta",            # providers
            "alpha",                 # alpha leads
            "advanced",              # the advanced settings
            # receptionist
            "", "2", "", "",         # provider, model #2 (small), effort default, suggested fallbacks
            # lead
            "beta", "", "", "",      # provider beta, recommended model/effort, suggested fallbacks
            "",                      # access: run default
            "y", "", "", "", "4",    # critic: yes, provider default (alpha), model, effort, rounds
            # mid
            "", "", "medium", "none",  # no fallbacks
            "",                      # access: run default
            "n",                     # no critic
            # simple
            "", "", "", "", "full", "n",
            # handover
            "10%", "4%",
        ])
        cfg = wizard.interactive(PROVIDERS, lambda prompt, default: next(answers) or default, lambda s: None)
        self.assertEqual(cfg.roles["receptionist"].primary, AgentSpec("alpha", "small", "low"))
        lead = cfg.roles["lead"]
        self.assertEqual(lead.primary.provider, "beta")
        self.assertEqual(lead.critic, AgentSpec("alpha", "big", "high"))
        self.assertEqual(lead.critic_rounds, 4)
        self.assertEqual(cfg.roles["mid"].fallbacks, [])
        self.assertEqual(cfg.roles["mid"].primary.effort, "medium")
        self.assertEqual(cfg.handover.wrap_up_remaining, 0.10)
        self.assertEqual((cfg.roles["simple"].access, cfg.roles["lead"].access), ("full", None))


    def test_a_team_without_the_details_is_the_default_one(self):
        answers = iter(["", "beta", ""] + [""] * 6 + ["small", ""])  # beta leads; go on; models: simple's is small
        cfg = wizard.interactive(PROVIDERS, lambda prompt, default: next(answers, "") or default, lambda s: None)
        expected = wizard.default_config(PROVIDERS, lead="beta").roles
        self.assertEqual({n: r.fallbacks for n, r in cfg.roles.items()}, {n: r.fallbacks for n, r in expected.items()})
        self.assertEqual([r.primary.model for r in cfg.roles.values()], ["small", "big", "small", "small"])


class CodexModelTests(unittest.TestCase):
    DATA = {"models": [
        {"slug": "gpt-6-luna", "priority": 9, "visibility": "list",
         "supported_reasoning_levels": [{"effort": "low"}, {"effort": "medium"}], "default_reasoning_level": "medium"},
        {"slug": "gpt-6.3-astra", "priority": 1, "visibility": "list",
         "supported_reasoning_levels": [{"effort": e} for e in ("low", "medium", "high", "max")]},
        {"slug": "gpt-6.2-sol", "priority": 2, "visibility": "list",
         "supported_reasoning_levels": [{"effort": e} for e in ("low", "medium", "high")]},
        {"slug": "gpt-reserve", "priority": 4, "visibility": "hide", "supported_reasoning_levels": []},
    ]}

    def test_parse_and_recommend(self):
        models = parse_models(self.DATA)
        self.assertEqual([m.id for m in models], ["gpt-6.3-astra", "gpt-6.2-sol", "gpt-6-luna"])
        self.assertEqual(_recommend(models, "lead"), Recommendation("gpt-6.3-astra", "high"))
        self.assertEqual(_recommend(models, "mid"), Recommendation("gpt-6.2-sol", "medium"))
        self.assertEqual(_recommend(models, "simple"), Recommendation("gpt-6-luna", "low"))


class CliTests(unittest.TestCase):
    def run_cli(self, *argv):
        out = io.StringIO()
        with redirect_stdout(out), mock.patch.object(cli, "_installed_providers", lambda: dict(PROVIDERS)), \
                mock.patch.object(config, "validate", lambda cfg, providers=None: _validate(cfg, PROVIDERS)):
            code = cli.main(list(argv))
        return code, out.getvalue()

    def test_init_defaults_then_check_and_show(self):
        with tempfile.TemporaryDirectory() as d:
            path = str(Path(d, "agent-hopper.toml"))
            code, out = self.run_cli("init", "--defaults", "--path", path)
            self.assertEqual(code, 0, out)
            self.assertEqual(self.run_cli("init", "--defaults", "--path", path)[0], 2)  # refuses to overwrite
            code, out = self.run_cli("--config", path, "config", "check")
            self.assertEqual(code, 0, out)
            code, out = self.run_cli("--config", path, "config", "show")
            self.assertIn("critic", out)


_validate = config.validate

if __name__ == "__main__":
    unittest.main()
