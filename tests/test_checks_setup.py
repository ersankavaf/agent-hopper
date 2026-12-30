"""How checks get into a setup: config.set_checks, `agent-hopper checks`, the
first-launch offer, and checks an agent suggests (checks.suggested)."""

from __future__ import annotations

import contextlib
import io
import tempfile
import unittest
from pathlib import Path

from agent_hopper import checks, cli, config, standards

FILE = """# my setup
version = 1

[providers.claude]
enabled = true

[roles.lead]
provider = "claude"
model = "claude-opus-5-6"   # the new Opus
partner = { provider = "codex" }

[handover]
windows = ["five_hour"]
"""


class SetChecksTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.path = self.root / "agent-hopper.toml"
        self.path.write_text(FILE)

    def tearDown(self):
        self.tmp.cleanup()

    def test_added_in_the_role_keeping_comments(self):
        config.set_checks(self.path, "lead", ["python3 -m pytest -q"])
        text = self.path.read_text()
        self.assertIn('model = "claude-opus-5-6"   # the new Opus', text)
        self.assertIn('partner = { provider = "codex" }\nchecks = ["python3 -m pytest -q"]\n\n[handover]', text)
        self.assertEqual(config.load(self.path).roles["lead"].checks, ["python3 -m pytest -q"])
        self.assertEqual((self.root / "agent-hopper.toml.bak").read_text(), FILE)
        config.set_checks(self.path, "lead", ["make test"])  # replaced, not added twice
        self.assertEqual(self.path.read_text().count("checks ="), 1)
        self.assertEqual(config.load(self.path).roles["lead"].checks, ["make test"])

    def test_refused(self):
        for role, commands in (("nobody", ["x"]), ("lead", ["a | b"])):
            with self.subTest(role=role), self.assertRaises(config.ConfigError):
                config.set_checks(self.path, role, commands)
        self.assertEqual(self.path.read_text(), FILE)

    def run_cli(self, *argv):
        args = cli.build_parser().parse_args(["--config", str(self.path), *argv])
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = args.func(args)
        return code, out.getvalue()

    def test_the_checks_command(self):
        self.assertEqual(self.run_cli("checks", "add", "python3 -m pytest -q", "ruff check .")[0], 0)
        self.assertEqual(self.run_cli("checks", "add", "ruff check .")[0], 0)
        self.assertEqual(config.load(self.path).roles["lead"].checks, ["python3 -m pytest -q", "ruff check ."])
        self.assertIn("lead: python3 -m pytest -q; ruff check .", self.run_cli("checks")[1])
        self.assertEqual(self.run_cli("checks", "clear")[0], 0)
        self.assertEqual(config.load(self.path).roles["lead"].checks, [])

    def test_offered_once_at_launch(self):
        (self.root / "pyproject.toml").write_text("[tool.pytest.ini_options]\n")
        cfg = config.load(self.path)
        asked: list[str] = []
        said: list[str] = []
        new = cli.offer_checks(cfg, self.root, ask=lambda q, d: asked.append(d) or d, say=said.append)
        self.assertEqual(asked, ["python3 -m pytest -q"])  # what the project suggests is the default
        self.assertEqual(new.roles["lead"].checks, ["python3 -m pytest -q"])
        self.assertIs(cli.offer_checks(new, self.root, ask=lambda q, d: self.fail("asked again")), new)

    def test_a_no_is_remembered(self):
        cfg = config.load(self.path)
        cli.offer_checks(cfg, self.root, ask=lambda q, d: "none", say=lambda t: None)
        self.assertTrue(standards.declined(self.root, "checks"))
        self.assertEqual(config.load(self.path).roles["lead"].checks, [])
        cli.offer_checks(cfg, self.root, ask=lambda q, d: self.fail("asked again"), say=lambda t: None)


class SuggestedTests(unittest.TestCase):
    def test_read_from_a_report(self):
        report = ("Done.\n\nSuggested check: `python3 scripts/smoke.py --steps 50`\n"
                  "**Suggested check:** ruff check .\nSuggested check: train.py | tee log\n")
        self.assertEqual(checks.suggested(report, ["ruff check ."]), ["python3 scripts/smoke.py --steps 50"])
        self.assertEqual(checks.suggested("no suggestion", []), [])


if __name__ == "__main__":
    unittest.main()
