import io
import os
import unittest
from unittest import mock

from agent_hopper import display
from agent_hopper import run as run_mod


class Tty(io.StringIO):
    encoding = "utf-8"

    def isatty(self):
        return True


class DisplayTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"TERM": "xterm-256color"})
        patcher.start()
        self.addCleanup(patcher.stop)
        for key in ("NO_COLOR", "FORCE_COLOR", "AGENT_HOPPER_ASCII"):
            os.environ.pop(key, None)

    def test_no_color_codes_when_not_a_terminal(self):
        out = io.StringIO()
        display.notice("lead: starting codex gpt-6.3-astra (high)", out)
        self.assertNotIn("\033[", out.getvalue())
        self.assertIn("🚀 lead: starting codex", out.getvalue())

    def test_colors_on_a_terminal_and_no_color_wins(self):
        out = Tty()
        display.notice("critic approved", out)
        self.assertIn("\033[", out.getvalue())
        with mock.patch.dict(os.environ, {"NO_COLOR": "1"}):
            out = Tty()
            display.notice("critic approved", out)
            self.assertNotIn("\033[", out.getvalue())

    def test_ascii_mode(self):
        with mock.patch.dict(os.environ, {"AGENT_HOPPER_ASCII": "1"}):
            out = io.StringIO()
            display.notice("handover saved: x.md", out)
            self.assertTrue(out.getvalue().startswith("<> handover saved"))
            self.assertTrue(display.table(["a"], [["b"]], out).startswith("+---+"))

    def test_notice_kinds(self):
        self.assertEqual(display._notice_kind("lead: no agent with quota left; resume later")[0], "stop")
        self.assertEqual(display._notice_kind("mid: critic asks for 2 fix(es):")[0], "review")
        self.assertEqual(display._notice_kind("claude: 5% left; asking the agent to write a handover note")[0],
                         "handover")
        self.assertEqual(display._notice_kind("receptionist → simple (ffmpeg job)")[0], "route")
        self.assertEqual(display._notice_kind("simple access: full (from the config)")[0], "unlock")
        self.assertEqual(display._notice_kind("something else")[0], "info")

    def test_width_counts_emoji_and_ignores_color(self):
        self.assertEqual(display.visible_width("\033[1mab\033[0m"), 2)
        self.assertEqual(display.visible_width("🧠 lead"), 7)
        self.assertEqual(display.visible_width(display.pad("⚡", 4)), 4)

    def test_table_rows_line_up(self):
        out = Tty()
        text = display.table(["role", "x"], [[display.role_tag("lead", out), "1"], ["mid", "22"]], out)
        widths = {display.visible_width(line) for line in text.splitlines()}
        self.assertEqual(len(widths), 1)

    def test_markdown_only_with_color(self):
        src = "# Done\n- **stats.py** written\n```\ncode\n```"
        self.assertEqual(display.markdown(src, io.StringIO()), src)
        rendered = display.markdown(src, Tty())
        self.assertIn("•", rendered)
        self.assertNotIn("**", rendered)
        self.assertNotIn("# Done", rendered)

    def test_delegate_tool_line_shows_the_role(self):
        out = io.StringIO()
        ev = run_mod.AgentEvent(run_mod.TOOL_CALL, "agent_hopper.delegate → simple: cut the clip",
                                {"name": "agent_hopper.delegate"})
        display.event(ev, out, out)
        self.assertIn("🤝 delegate → ⚡ simple  cut the clip", out.getvalue())

    def test_finish_line(self):
        out = io.StringIO()
        display.finish("done; agents used: claude haiku; 1 handover(s)", True, stream=out)
        self.assertEqual(out.getvalue(), "✅ done · agents used: claude haiku · 1 handover(s)\n")


if __name__ == "__main__":
    unittest.main()


class TopHelpTests(unittest.TestCase):
    def run_main(self, *argv):
        import contextlib

        from agent_hopper import cli
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            try:
                code = cli.main(list(argv))
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue()

    def test_help_shows_the_commands_by_what_you_want_to_do(self):
        for argv in (["--help"], ["-h"], ["help"]):
            code, text = self.run_main(*argv)
            self.assertEqual(code, 0)
            self.assertIn("agent-hopper --session NAME", text)
            self.assertIn("Start", text)
            self.assertNotIn("\033[", text)  # no color when it is not a terminal

    def test_help_for_a_command(self):
        code, text = self.run_main("help", "sessions")
        self.assertEqual(code, 0)
        self.assertIn("usage: agent-hopper sessions", text)
