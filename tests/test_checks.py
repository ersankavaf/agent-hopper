from __future__ import annotations

import shlex
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from agent_hopper import checks


def py(code):
    return shlex.join([sys.executable, "-c", code])


class ChecksTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_split(self):
        self.assertEqual(checks.split_command("A=1 B= tool 'x y'"), ({"A": "1", "B": ""}, ["tool", "x y"]))
        for bad in ("", "A=1", "a && b", "a | b", "echo 'x"):
            with self.assertRaises(ValueError):
                checks.split_command(bad)

    def test_exit_codes_output_and_environment(self):
        ok, bad, missing = checks.run_checks(
            ["X=7 " + py("import os; print('x is', os.environ['X'])"),
             py("import sys; print('y' * 9000); print('the end'); sys.exit(2)"), "no-such-tool-here"], self.dir)
        self.assertEqual((ok.code, ok.output), (0, "x is 7"))
        self.assertTrue(bad.failed)
        self.assertLess(len(bad.output), 3200)
        self.assertTrue(bad.output.endswith("the end"))
        self.assertIsNone(missing.code)
        self.assertFalse(missing.failed)  # it proves nothing about the work
        text = checks.report([ok, bad, missing])
        for part in ("passed", "FAILED (exit code 2)", "the end", "NOT RUN"):
            self.assertIn(part, text)
        self.assertIn("NOT RUN", checks.summary([ok, missing]))

    def test_no_shell(self):
        checks.run_checks([py("import sys; print(sys.argv)") + " '$(touch made)'"], self.dir)
        self.assertFalse((self.dir / "made").exists())

    def test_timeout_stops_the_children_too(self):
        code = "import subprocess,sys; subprocess.run([sys.executable, '-c', 'import time; time.sleep(30)'])"
        start = time.monotonic()
        [check] = checks.run_checks([py(code)], self.dir, timeout=0.5)
        self.assertLess(time.monotonic() - start, 10)
        self.assertIsNone(check.code)
        self.assertIn("stopped after", check.note)

    def test_fingerprint(self):
        self.assertIsNone(checks.fingerprint(self.dir))  # not a git repository
        subprocess.run(["git", "init", "-q"], cwd=self.dir, check=True)
        first = checks.fingerprint(self.dir)
        (self.dir / ".agent-hopper").mkdir()
        (self.dir / ".agent-hopper" / "x").write_text("1")
        self.assertEqual(checks.fingerprint(self.dir), first)
        (self.dir / "a.py").write_text("1")
        second = checks.fingerprint(self.dir)
        (self.dir / "a.py").write_text("22")  # still untracked, other content
        self.assertEqual(len({first, second, checks.fingerprint(self.dir)}), 3)


if __name__ == "__main__":
    unittest.main()
