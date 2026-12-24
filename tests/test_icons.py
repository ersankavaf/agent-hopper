"""Every icon has the same width in every terminal.

A narrow character (East Asian Width N or A) turned into an emoji with the
variation selector U+FE0F, such as U+26A0 U+FE0F, is one cell wide in GNOME
Terminal (VTE) and two in Ghostty or iTerm, so the text after it overlaps on
some terminals and tables lose their alignment. Use an emoji that is wide
(W or F) by itself, or the plain text symbol without the selector (box
drawing, arrows, check marks are fine).
"""

from __future__ import annotations

import pathlib
import re
import unicodedata
import unittest

SRC = pathlib.Path(__file__).resolve().parent.parent / "src" / "agent_hopper"
EMOJI = re.compile(r"[\u2190-\u2bff\U0001F000-\U0001FAFF]\ufe0f?")


class IconWidthTests(unittest.TestCase):
    def test_no_icon_changes_width_between_terminals(self):
        bad = []
        for path in sorted(SRC.rglob("*.py")):
            for match in EMOJI.finditer(path.read_text(encoding="utf-8")):
                icon = match.group()
                if icon.endswith("\ufe0f") and unicodedata.east_asian_width(icon[0]) not in "WF":
                    bad.append(f"{path.name}: {icon} (U+{ord(icon[0]):04X})")
        self.assertEqual(bad, [], "use a wide emoji or a plain text symbol instead")


if __name__ == "__main__":
    unittest.main()
