"""agent-hopper starting itself again: from a checkout and as the prebuilt executable."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_hopper import front, proc


class SelfCommandTests(unittest.TestCase):
    def test_from_python(self):
        self.assertEqual(proc.self_command(), [sys.executable, "-m", "agent_hopper"])
        self.assertIn(proc.PACKAGE_ROOT, proc.self_pythonpath())

    def test_prebuilt_executable_starts_itself_without_pythonpath(self):
        with mock.patch.object(sys, "frozen", True, create=True), \
                mock.patch.object(sys, "executable", "/opt/agent-hopper/agent-hopper"):
            self.assertEqual(proc.self_command(), ["/opt/agent-hopper/agent-hopper"])
            self.assertIsNone(proc.self_pythonpath())
            spec = front.server_spec(Path("cfg.toml"), Path("."), "a")
            self.assertEqual(spec.command, "/opt/agent-hopper/agent-hopper")
            self.assertEqual(spec.args[0], "--config")
            self.assertEqual(dict(spec.env), {})
            with tempfile.TemporaryDirectory() as d:
                hooks = front.write_hooks(Path(d), Path("cfg.toml"), "a")
                script = Path(hooks["UserPromptSubmit"]).read_text(encoding="utf-8")
        self.assertIn("exec /opt/agent-hopper/agent-hopper --config", script)
        self.assertNotIn("PYTHONPATH", script)


if __name__ == "__main__":
    unittest.main()
