"""`agent-hopper doctor` (doctor.py): reads files, runs no model."""

from __future__ import annotations

import tempfile
import tomllib
import unittest
from pathlib import Path

from agent_hopper import config, doctor

CFG = """
[providers.claude]
[roles.lead]
provider = "claude"
access = "full"
partner = { provider = "codex" }
"""


def levels(findings, word):
    return [f.level for f in findings if word in f.what]


class DoctorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def examine(self, extra: str = ""):
        return doctor.examine(config.parse(tomllib.loads(CFG + extra)), self.root)

    def test_suggestions_fit_the_project(self):
        (self.root / "pyproject.toml").write_text("[project]\nname = 'x'\n")
        (self.root / "uv.lock").write_text("version = 1\n")
        (self.root / "tests").mkdir()
        (self.root / "tests" / "test_model.py").write_text("def test_feet():\n    assert True\n")
        self.assertEqual(doctor.suggested_checks(self.root), ["uv run --with pytest pytest -q tests"])
        (self.root / "tests" / "test_model.py").write_text("import unittest\nclass T(unittest.TestCase):\n  pass\n")
        self.assertEqual(doctor.suggested_checks(self.root), ["uv run python -m unittest discover -s tests"])
        (self.root / "uv.lock").write_text('[[package]]\nname = "pytest"\n')
        self.assertEqual(doctor.suggested_checks(self.root), ["uv run pytest -q"])

    def test_a_bare_project(self):
        (self.root / "package.json").write_text('{"scripts": {"test": "vitest", "lint": "eslint ."}}')
        found = self.examine()
        self.assertEqual(levels(found, "no AGENTS.md"), [doctor.WARN])
        [checks] = [f for f in found if "no checks" in f.what]
        self.assertIn('"npm test", "npm run lint"', checks.fix)
        self.assertEqual(levels(found, "REVIEW.md"), [doctor.HINT])
        self.assertTrue(any('access = "auto"' in f.what for f in found))

    def test_claude_md_that_does_not_import_agents_md(self):
        (self.root / "AGENTS.md").write_text("Run the tests with `pytest`.\n")
        (self.root / "CLAUDE.md").write_text("Be brief.\n")
        self.assertEqual(levels(self.examine(), "both exist"), [doctor.WARN])
        (self.root / "CLAUDE.md").write_text("@AGENTS.md\nBe brief.\n")
        self.assertEqual(levels(self.examine(), "imports AGENTS.md"), [doctor.OK])

    def test_long_shouting_and_no_test_command(self):
        (self.root / "AGENTS.md").write_text("IMPORTANT: you MUST NEVER ALWAYS CRITICAL.\n" * 250)
        found = self.examine()
        self.assertTrue(levels(found, "250 lines") and levels(found, "IMPORTANT/MUST"))
        self.assertEqual(levels(found, "how to run the tests"), [doctor.WARN])

    def test_a_well_set_up_project(self):
        (self.root / "AGENTS.md").write_text("Tests: `python3 -m pytest -q`.\n")
        (self.root / "REVIEW.md").write_text("Money in cents.\n")
        found = doctor.examine(config.parse(tomllib.loads(CFG.replace('access = "full"', 'access = "auto"')
                                                          + 'checks = ["pytest"]\n')), self.root)
        self.assertFalse([f for f in found if f.level == doctor.WARN], doctor.render(found))
        self.assertIn("Nothing to fix.", doctor.render(found))

    def test_guard_off_is_a_warning(self):
        self.assertEqual(levels(self.examine("[safety]\nguard = false\n"), "guard is off"), [doctor.WARN])


if __name__ == "__main__":
    unittest.main()
