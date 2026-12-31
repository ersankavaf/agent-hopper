"""Questions in a terminal: menus you move through with the arrow keys.

`TerminalAsk` is the `ask` the setup questions get when stdin and stdout are a
terminal: it is called for typed answers, and its `menu` method shows a list
of choices that ↑/↓ (or j/k, or a number) moves through and Enter picks, in
color. Without a terminal (pipes, tests) the questions stay plain numbered
lists that read one line each (`wizard.choose`).

Only the standard library: termios puts the terminal in cbreak mode for the
menu and always puts it back, even after Ctrl-C.
"""

from __future__ import annotations

import os
import re
import select
import shutil
import sys
import textwrap
from typing import TextIO

from . import display

try:  # not on Windows
    import termios
    import tty
except ImportError:  # pragma: no cover
    termios = tty = None  # type: ignore[assignment]

OTHER = "\0other"  # the menu entry that lets you type a value of your own
_RECOMMENDED = re.compile(r"\brecommended\b", re.IGNORECASE)


def available(inp: TextIO | None = None, out: TextIO | None = None) -> bool:
    inp, out = inp or sys.stdin, out or sys.stdout
    return (termios is not None and hasattr(inp, "isatty") and inp.isatty() and hasattr(out, "isatty")
            and out.isatty() and os.environ.get("TERM") != "dumb")


def _read_key(fd: int) -> str:
    """One key: "up", "down", "enter", "home", "end", or the character."""
    ch = os.read(fd, 1)
    if ch == b"\x1b":
        seq = b""
        while select.select([fd], [], [], 0.05)[0]:
            seq += os.read(fd, 1)
            if seq[-1:].isalpha() or seq[-1:] == b"~" or len(seq) > 5:
                break
        return {b"[A": "up", b"OA": "up", b"[B": "down", b"OB": "down", b"[H": "home", b"[F": "end",
                b"[1~": "home", b"[4~": "end"}.get(seq, "escape" if not seq else "")
    if ch in (b"\r", b"\n"):
        return "enter"
    if ch == b"\x03":
        raise KeyboardInterrupt
    if ch == b"\x04":
        raise EOFError
    return ch.decode("utf-8", "replace")


class TerminalAsk:
    """The setup's `ask`, with arrow-key menus."""

    def __init__(self, inp: TextIO | None = None, out: TextIO | None = None) -> None:
        self.inp = inp or sys.stdin
        self.out = out or sys.stdout

    # -------------------------------------------------------------- typed
    def __call__(self, prompt: str, default: str) -> str:
        lead = prompt[:len(prompt) - len(prompt.lstrip("\n"))]
        text = display.style(prompt.lstrip("\n"), display.BOLD, stream=self.out)
        hint = display.style(f" [{default}]", display.GRAY, stream=self.out) if default else ""
        self.out.write(lead + text + hint + display.style(" › ", display.CYAN, stream=self.out))
        self.out.flush()
        answer = self.inp.readline()
        if not answer:
            raise EOFError
        answer = answer.rstrip("\n")
        return answer if answer.strip() else default

    # --------------------------------------------------------------- menu
    def _lines(self, question: str, options: list[tuple[str, str]], at: int, width: int) -> list[str]:
        s = lambda text, *codes: display.style(text, *codes, stream=self.out)  # noqa: E731
        lines = [s(part, display.BOLD) for part in textwrap.wrap(question, width) or [""]]
        for i, (value, label) in enumerate(options):
            name = "type your own…" if value == OTHER else value
            here = i == at
            body = textwrap.wrap(f"{name}  {label}" if label else name, width - 4,
                                 subsequent_indent=" " * (len(name) + 2 if len(name) < 24 else 4))
            first = body[0]
            rest = first[len(name):]
            rest = _RECOMMENDED.sub(lambda m: s(m.group(0), display.GREEN), s(rest, display.GRAY)
                                    if not here else rest)
            head = s("❯ ", display.CYAN) if here else "  "
            if len(options) < 10:
                head += s(f"{i + 1} ", display.GRAY)
            name_text = s(name, display.CYAN, display.BOLD) if here else name
            lines.append(head + name_text + rest)
            for more in body[1:]:
                more = _RECOMMENDED.sub(lambda m: s(m.group(0), display.GREEN),
                                        more if here else s(more, display.GRAY))
                lines.append("    " + more)
        lines.append(s("↑/↓ move · Enter choose" + (" · number jumps" if len(options) < 10 else ""),
                       display.GRAY))
        return lines

    def menu(self, question: str, options: list[tuple[str, str]], default: str,
             free_text: bool = False) -> str:
        """Pick one of `options` ((value, label) pairs) with the arrow keys.
        `free_text` adds an entry to type a value of your own."""
        lead = question[:len(question) - len(question.lstrip("\n"))]
        question = question.lstrip("\n")
        shown = list(options) + ([(OTHER, "a name the list does not have")] if free_text else [])
        values = [v for v, _ in shown]
        at = values.index(default) if default in values else 0
        fd = self.inp.fileno()
        width = max(40, shutil.get_terminal_size((80, 24)).columns - 1)
        out = self.out
        out.write(lead)
        drawn = 0
        old = termios.tcgetattr(fd)
        try:
            tty.setcbreak(fd, termios.TCSANOW)  # TCSAFLUSH would drop keys typed ahead
            out.write("\x1b[?25l")  # hide the cursor
            while True:
                lines = self._lines(question, shown, at, width)
                if drawn:
                    out.write(f"\x1b[{drawn}F")
                out.write("\x1b[J" + "\n".join(lines) + "\n")
                out.flush()
                drawn = len(lines)
                key = _read_key(fd)
                if key in ("up", "k"):
                    at = (at - 1) % len(shown)
                elif key in ("down", "j", "\t"):
                    at = (at + 1) % len(shown)
                elif key == "home":
                    at = 0
                elif key == "end":
                    at = len(shown) - 1
                elif key.isdigit() and 1 <= int(key) <= len(shown) and len(shown) < 10:
                    at = int(key) - 1
                elif key == "enter":
                    break
        finally:
            termios.tcsetattr(fd, termios.TCSANOW, old)
            out.write("\x1b[?25h")
            out.flush()
        out.write(f"\x1b[{drawn}F\x1b[J")
        choice = values[at]
        if choice == OTHER:
            out.write(display.style(question, display.BOLD, stream=out) + "\n")
            while not (typed := self("  name", "").strip()):
                pass
            return typed
        asked = textwrap.shorten(question, max(20, width - len(choice) - 2), placeholder=" …")
        out.write(display.style(asked, display.BOLD, stream=out) + " "
                  + display.style(choice, display.CYAN, stream=out) + "\n")
        out.flush()
        return choice

    def confirm(self, question: str, default: bool) -> bool:
        return self.menu(question, [("yes", ""), ("no", "")], "yes" if default else "no") == "yes"
