"""The arrow-key menus of the setup, driven through a pseudo-terminal."""

from __future__ import annotations

import io
import os
import pty
import unittest

from agent_hopper import terminal


class Pty:
    """A pseudo-terminal: the menu reads keys from it, as from a keyboard."""

    def __init__(self, keys: bytes):
        self.master, self.slave = pty.openpty()
        os.write(self.master, keys)
        self.inp = os.fdopen(self.slave, "r", closefd=False)
        self.out = io.StringIO()

    def close(self):
        import select
        while select.select([self.master], [], [], 0)[0]:  # the echo: closing waits for it otherwise
            try:
                os.read(self.master, 1024)
            except OSError:
                break
        self.inp.close()
        os.close(self.slave)
        os.close(self.master)


class MenuTests(unittest.TestCase):
    OPTIONS = [("auto", "the lead decides  (recommended)"), ("always", "every message to both")]

    def pick(self, keys: bytes, default="auto", free_text=False, options=None):
        t = Pty(keys)
        try:
            ask = terminal.TerminalAsk(t.inp, t.out)
            return ask.menu("Which one?", options or self.OPTIONS, default, free_text), t.out.getvalue()
        finally:
            t.close()

    def test_enter_takes_the_default(self):
        value, shown = self.pick(b"\r")
        self.assertEqual(value, "auto")
        self.assertIn("Which one?", shown)

    def test_arrows_move_and_wrap_around(self):
        self.assertEqual(self.pick(b"\x1b[B\r")[0], "always")
        self.assertEqual(self.pick(b"\x1b[B\x1b[B\r")[0], "auto")
        self.assertEqual(self.pick(b"\x1b[A\r")[0], "always")
        self.assertEqual(self.pick(b"j\r", default="always")[0], "auto")

    def test_a_number_jumps(self):
        self.assertEqual(self.pick(b"2\r")[0], "always")

    def test_your_own_value(self):
        value, _ = self.pick(b"\x1b[B\x1b[B\rmy-model\n", free_text=True)
        self.assertEqual(value, "my-model")

    def test_confirm(self):
        t = Pty(b"\r")
        try:
            self.assertFalse(terminal.TerminalAsk(t.inp, t.out).confirm("Details?", False))
        finally:
            t.close()
        t = Pty(b"\x1b[B\r")
        try:
            self.assertTrue(terminal.TerminalAsk(t.inp, t.out).confirm("Details?", False))
        finally:
            t.close()

    def test_ctrl_c_stops_and_gives_the_terminal_back(self):
        t = Pty(b"")
        try:
            import termios
            from unittest import mock
            before = termios.tcgetattr(t.slave)
            with self.assertRaises(KeyboardInterrupt), \
                    mock.patch.object(terminal, "_read_key", side_effect=KeyboardInterrupt):
                terminal.TerminalAsk(t.inp, t.out).menu("Which one?", self.OPTIONS, "auto")
            modes = termios.ICANON | termios.ECHO
            self.assertEqual(termios.tcgetattr(t.slave)[3] & modes, before[3] & modes)
        finally:
            t.close()

    def test_long_labels_wrap(self):
        t = terminal.TerminalAsk(io.StringIO(), io.StringIO())
        lines = t._lines("Which one?", [("auto", "word " * 40)], 0, 60)
        self.assertGreater(len(lines), 3)
        self.assertTrue(all(len(line) <= 60 for line in lines))

    def test_typed_answers_keep_the_default(self):
        t = terminal.TerminalAsk(io.StringIO("\nhello\n"), io.StringIO())
        self.assertEqual(t("Test command", "pytest"), "pytest")
        self.assertEqual(t("Test command", "pytest"), "hello")
        with self.assertRaises(EOFError):
            t("Test command", "pytest")

    def test_not_a_terminal(self):
        self.assertFalse(terminal.available(io.StringIO(), io.StringIO()))


if __name__ == "__main__":
    unittest.main()
