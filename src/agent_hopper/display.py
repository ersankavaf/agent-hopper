"""Everything agent-hopper prints to a terminal: colors, icons, tables, events.

Colors are used only on a TTY and never when NO_COLOR is set (FORCE_COLOR turns
them on for pipes). Icons are emoji; AGENT_HOPPER_ASCII=1, TERM=dumb or a
non-UTF-8 stream switches them to plain ASCII. Without color the words are the
same, so piped output and logs stay readable.
"""

from __future__ import annotations

import os
import re
import sys
import unicodedata
from collections.abc import Iterable
from typing import TextIO

from . import run as run_mod

# ------------------------------------------------------------------ terminal


def _color(stream: TextIO) -> bool:
    if os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("FORCE_COLOR"):
        return True
    return hasattr(stream, "isatty") and stream.isatty() and os.environ.get("TERM") != "dumb"


def _fancy(stream: TextIO) -> bool:
    if os.environ.get("AGENT_HOPPER_ASCII") or os.environ.get("TERM") == "dumb":
        return False
    encoding = (getattr(stream, "encoding", None) or "utf-8").lower().replace("-", "")
    return encoding.startswith("utf")


# SGR codes. 38;5;N is a 256-color foreground, which every modern terminal has.
BOLD, DIM, ITALIC, UNDERLINE = "1", "2", "3", "4"
RED, GREEN, YELLOW, BLUE, MAGENTA, CYAN, GRAY = ("38;5;203", "38;5;114", "38;5;221", "38;5;111",
                                                 "38;5;213", "38;5;117", "38;5;245")


def style(text: str, *codes, stream: TextIO | None = None) -> str:
    """`text` in the given SGR codes, when the stream shows color.

    The last positional argument may be the stream: style(text, BOLD, out)."""
    if codes and not isinstance(codes[-1], str):
        stream, codes = codes[-1], codes[:-1]
    if not codes or not _color(stream or sys.stderr):
        return text
    return f"\033[{';'.join(codes)}m{text}\033[0m"


_ANSI = re.compile(r"\033\[[0-9;]*m")


def visible_width(text: str) -> int:
    """Columns `text` takes on screen: ANSI codes take none, emoji take two."""
    width = 0
    for ch in _ANSI.sub("", text):
        if unicodedata.combining(ch) or ch in "️‍":
            continue
        width += 2 if unicodedata.east_asian_width(ch) in "WF" else 1
    return width


def pad(text: str, width: int) -> str:
    return text + " " * max(0, width - visible_width(text))


# --------------------------------------------------------------------- icons
# Only emoji that terminals draw two columns wide, so lines and tables align.

ICONS = {  # name: (emoji, ascii)
    "brand": ("🐇", "*"), "ok": ("✅", "[ok]"), "fail": ("❌", "[x]"), "warn": ("🚧", "[!]"),
    "info": ("💬", ">"), "start": ("🚀", ">>"), "handover": ("🔄", "<>"), "skip": ("⏩", "--"),
    "review": ("🔍", "[?]"), "approved": ("✅", "[ok]"), "stop": ("🛑", "[!]"), "quota": ("📊", "%"),
    "session": ("🔗", "~"), "lock": ("🔒", "[r]"), "unlock": ("🔓", "[w]"), "delegate": ("🤝", "=>"),
    "route": ("🧭", "->"), "resume": ("🔁", "<<"), "file": ("📝", "+"), "config": ("📋", "#"),
    "read": ("📖", "r"), "search": ("🔎", "?"), "edit": ("📝", "e"), "shell": ("💻", "$"),
    "web": ("🌐", "w"), "tool": ("🔧", "-"), "log": ("📂", "L"), "wait": ("⏳", ".."),
    "receptionist": ("💁", "R"), "lead": ("🧠", "L"), "mid": ("👷", "M"), "simple": ("⚡", "S"),
    "critic": ("🔍", "C"), "installed": ("🟢", "+"), "missing": ("⚪", "-"), "team": ("👥", "T"),
    "role": ("🔹", "*"),  # a role with a name of its own
}


def icon(name: str, stream: TextIO | None = None) -> str:
    emoji, ascii_ = ICONS.get(name, ICONS["info"])
    return emoji if _fancy(stream or sys.stderr) else ascii_


ROLE_COLORS = {"receptionist": CYAN, "lead": MAGENTA, "mid": BLUE, "simple": YELLOW, "critic": "38;5;180"}
PROVIDER_COLORS = {"claude": "38;5;209", "codex": "38;5;79", "antigravity": "38;5;75", "qwen": "38;5;141",
                   "muse": "38;5;205"}


def role_tag(role: str, stream: TextIO | None = None) -> str:
    """'🧠 lead' in the role's color."""
    return f"{icon(role if role in ICONS else 'role', stream)} " + style(role, BOLD, ROLE_COLORS.get(role, CYAN),
                                                                       stream=stream)


def provider_name(name: str, stream: TextIO | None = None) -> str:
    return style(name, BOLD, PROVIDER_COLORS.get(name, GRAY), stream=stream)


def agent_text(spec, stream: TextIO | None = None) -> str:
    """'claude haiku (low)' with the provider in its color."""
    text = spec.describe()
    if not text.startswith(spec.provider):
        return text
    return provider_name(spec.provider, stream) + text[len(spec.provider):]


def access_tag(access: str, stream: TextIO | None = None) -> str:
    color = {"read-only": GREEN, "workspace-write": BLUE, "auto": BLUE, "full": YELLOW}.get(access, GRAY)
    return f"{icon('unlock' if access == 'full' else 'lock', stream)} " + style(access, color, stream=stream)


# ------------------------------------------------------------------- notices

_ROLE_WORD = re.compile(r"^(receptionist|lead|mid|simple)\b")

# First match wins: (pattern, icon, color). The patterns match agent-hopper's own notices.
_NOTICE_KINDS: list[tuple[re.Pattern, str, str]] = [
    (re.compile(r"no agent with quota|out of quota", re.I), "stop", RED),
    (re.compile(r"critic approved"), "approved", GREEN),
    (re.compile(r"critic asks|issues remain"), "review", YELLOW),
    (re.compile(r"critic review|reviewed by|critic's verdict|keeping the work"), "review", CYAN),
    (re.compile(r"handover|hand over|stopping the agent"), "handover", YELLOW),
    (re.compile(r"\bstarting\b"), "start", CYAN),
    (re.compile(r"^skipping"), "skip", GRAY),
    (re.compile(r"access: full"), "unlock", YELLOW),
    (re.compile(r"\baccess\b"), "lock", GRAY),
    (re.compile(r"can delegate"), "delegate", MAGENTA),
    (re.compile(r"^receptionist\b.*(→|->|:)|^routing"), "route", CYAN),
    (re.compile(r"^continuing|previous session"), "resume", CYAN),
    (re.compile(r"^stopped|cancel"), "stop", YELLOW),
    (re.compile(r"warning|could not|unknown|unavailable|cannot|failed|not installed", re.I), "warn", YELLOW),
]


def _notice_kind(text: str) -> tuple[str, str]:
    for pattern, name, color in _NOTICE_KINDS:
        if pattern.search(text):
            return name, color
    return "info", CYAN


def notice(text: str, stream: TextIO | None = None) -> None:
    """One status line from agent-hopper itself (routing, handover, review...)."""
    stream = stream or sys.stderr
    name, color = _notice_kind(text)
    first, *rest = text.split("\n")
    m = _ROLE_WORD.match(first)
    if m:  # the role the notice is about, in its color
        first = style(m.group(1), BOLD, ROLE_COLORS[m.group(1)], stream=stream) + \
            style(first[m.end():], color, stream=stream)
    else:
        first = style(first, color, stream=stream)
    print(f"{icon(name, stream)} {first}", file=stream, flush=True)
    for line in rest:  # e.g. the critic's list of issues
        print("   " + style(line, GRAY, stream=stream), file=stream, flush=True)


def error(text: str, stream: TextIO | None = None) -> None:
    stream = stream or sys.stderr
    print(f"{icon('fail', stream)} " + style(f"error: {text}", RED, stream=stream), file=stream, flush=True)


def warning(text: str, stream: TextIO | None = None) -> None:
    stream = stream or sys.stderr
    print(f"{icon('warn', stream)} " + style(f"warning: {text}", YELLOW, stream=stream), file=stream, flush=True)


def success(text: str, stream: TextIO | None = None) -> None:
    stream = stream or sys.stdout
    print(f"{icon('ok', stream)} " + style(text, GREEN, stream=stream), file=stream, flush=True)


def finish(line: str, ok: bool, out_of_quota: bool = False, stream: TextIO | None = None) -> None:
    """The closing line of a job: 'done; agents used: x; 1 handover(s)'."""
    stream = stream or sys.stderr
    head, _, tail = line.partition("; ")
    kind, color = ("ok", GREEN) if ok else (("stop", RED) if out_of_quota else ("fail", RED))
    parts = [style(head, BOLD, color, stream=stream)] + \
        [style(p, GRAY, stream=stream) for p in tail.split("; ") if p]
    print(f"{icon(kind, stream)} " + style(" · ", GRAY, stream=stream).join(parts), file=stream, flush=True)


def rule(title: str = "", stream: TextIO | None = None, width: int = 60) -> str:
    """'── title ─────' (returned, not printed)."""
    stream = stream or sys.stdout
    line = "─" if _fancy(stream) else "-"
    if not title:
        return style(line * width, GRAY, stream=stream)
    fill = max(3, width - visible_width(title) - 4)
    return style(line * 2, GRAY, stream=stream) + f" {title} " + style(line * fill, GRAY, stream=stream)


# -------------------------------------------------------------------- tables


def usage_color(used: float) -> str:
    return GREEN if used < 0.6 else (YELLOW if used < 0.85 else RED)


def bar(used: float, width: int = 12, stream: TextIO | None = None) -> str:
    """A usage bar: green, then yellow from 60%, red from 85%."""
    stream = stream or sys.stdout
    used = min(1.0, max(0.0, used))
    filled = round(used * width)
    full, empty = ("█", "░") if _fancy(stream) else ("#", ".")
    return style(full * filled, usage_color(used), stream=stream) + style(empty * (width - filled), GRAY,
                                                                          stream=stream)


def table(headers: Iterable[str], rows: list[list[str]], stream: TextIO | None = None) -> str:
    """A boxed table; cells may hold color codes and emoji. Returned, not printed."""
    stream = stream or sys.stdout
    headers = list(headers)
    widths = [max([visible_width(h)] + [visible_width(r[c]) for r in rows]) for c, h in enumerate(headers)]
    h, v, tl, tm, tr, ml, mm, mr, bl, bm, br = ("─", "│", "╭", "┬", "╮", "├", "┼", "┤", "╰", "┴", "╯") \
        if _fancy(stream) else ("-", "|", "+", "+", "+", "+", "+", "+", "+", "+", "+")

    def edge(left: str, mid: str, right: str) -> str:
        return style(left + mid.join(h * (w + 2) for w in widths) + right, GRAY, stream=stream)

    def line(cells: list[str]) -> str:
        sep = style(v, GRAY, stream=stream)
        return sep + sep.join(f" {pad(c, w)} " for c, w in zip(cells, widths, strict=False)) + sep

    out = [edge(tl, tm, tr), line([style(x, BOLD, stream=stream) for x in headers]), edge(ml, mm, mr)]
    out += [line(r) for r in rows]
    out.append(edge(bl, bm, br))
    return "\n".join(out)


# ------------------------------------------------------------- agent output

_FENCE = re.compile(r"^\s*```")
_HEADING = re.compile(r"^(#{1,6})\s+(.*)$")
_BULLET = re.compile(r"^(\s*)[-*+]\s+(.*)$")
_NUMBERED = re.compile(r"^(\s*)(\d+[.)])\s+(.*)$")
_BOLD_MD = re.compile(r"\*\*(.+?)\*\*")
_CODE_MD = re.compile(r"`([^`]+)`")


def _inline(text: str, stream: TextIO) -> str:
    text = _CODE_MD.sub(lambda m: style(m.group(1), CYAN, stream=stream), text)
    return _BOLD_MD.sub(lambda m: style(m.group(1), BOLD, stream=stream), text)


def markdown(text: str, stream: TextIO | None = None) -> str:
    """Light Markdown for the terminal: headings, lists, bold, `code` and code
    blocks. Without color the text comes back unchanged."""
    stream = stream or sys.stdout
    if not _color(stream):
        return text
    out, in_code = [], False
    dot = "•" if _fancy(stream) else "-"
    for raw in text.split("\n"):
        if _FENCE.match(raw):
            in_code = not in_code
            out.append(style(raw, GRAY, stream=stream))
        elif in_code:
            out.append(style(raw, CYAN, stream=stream))
        elif m := _HEADING.match(raw):
            out.append(style(_BOLD_MD.sub(r"\1", m.group(2)), BOLD, MAGENTA if len(m.group(1)) <= 2 else BLUE,
                             stream=stream))
        elif m := _BULLET.match(raw):
            out.append(f"{m.group(1)}{style(dot, MAGENTA, stream=stream)} {_inline(m.group(2), stream)}")
        elif m := _NUMBERED.match(raw):
            out.append(f"{m.group(1)}{style(m.group(2), MAGENTA, stream=stream)} {_inline(m.group(3), stream)}")
        else:
            out.append(_inline(raw, stream))
    return "\n".join(out)


def _tool_icon(name: str) -> str:
    n = name.lower().rsplit(".", 1)[-1].rsplit("__", 1)[-1]
    if "delegate" in n or "dispatch" in n:
        return "delegate"
    if n in ("read", "notebookread", "read_file", "view_file", "readfile", "read_many_files"):
        return "read"
    if n in ("grep", "glob", "search", "ls", "list_dir", "list_directory", "find", "search_file_content"):
        return "search"
    if n in ("edit", "write", "multiedit", "notebookedit", "write_file", "replace", "apply_patch", "edit_file"):
        return "edit"
    if n in ("bash", "shell", "run_shell_command", "exec", "command", "run_command"):
        return "shell"
    if "web" in n or "fetch" in n:
        return "web"
    return "tool"


def _tool_line(event: run_mod.AgentEvent, stream: TextIO) -> str:
    name = str(event.data.get("name") or event.text.split(" ", 1)[0])
    kind = _tool_icon(name)
    text = " ".join(event.text.split())[:200]
    if kind == "delegate" and " → " in text:  # 'agent_hopper.delegate → simple: task'
        _, _, rest = text.partition(" → ")
        role, _, task = rest.partition(": ")
        return f"  {icon('delegate', stream)} " + style("delegate", BOLD, MAGENTA, stream=stream) + \
            style(" → ", GRAY, stream=stream) + role_tag(role.strip(), stream) + \
            (style(f"  {task}", GRAY, stream=stream) if task else "")
    head, sep, rest = text.partition(" ")
    return f"  {icon(kind, stream)} " + style(head, BOLD, stream=stream) + style(sep + rest, GRAY, stream=stream)


def event(event: run_mod.AgentEvent, out: TextIO | None = None, err: TextIO | None = None) -> None:
    out, err = out or sys.stdout, err or sys.stderr  # looked up per call, so redirection works
    if event.kind == run_mod.SESSION:
        line = f"session {event.data.get('session_id')}" + \
            (f" · {event.data['model']}" if event.data.get("model") else "")
        print(f"{icon('session', err)} " + style(line, GRAY, stream=err), file=err, flush=True)
    elif event.kind == run_mod.TOOL_CALL:
        print(_tool_line(event, err), file=err, flush=True)
    elif event.kind == run_mod.TOOL_RESULT:
        ok = event.data.get("ok", True)
        first = event.text.strip().splitlines()[0][:160] if event.text.strip() else ""
        mark = ("✓" if ok else "✗") if _fancy(err) else ("ok" if ok else "x")
        print("     " + style(mark, GREEN if ok else YELLOW, stream=err) + " " +
              style(first, GRAY if ok else YELLOW, stream=err), file=err, flush=True)
    elif event.kind == run_mod.QUOTA:
        rep = event.data["report"]
        windows = " · ".join(f"{w.label} " + style(f"{w.used:.0%}", usage_color(w.used), stream=err)
                             for w in rep.windows)
        print(f"{icon('quota', err)} " + style(f"{rep.provider} quota ", GRAY, stream=err) + windows +
              (style(" BLOCKED", BOLD, RED, stream=err) if rep.blocked else ""), file=err, flush=True)
    elif event.kind == run_mod.ERROR:
        print(f"{icon('fail', err)} " + style(event.text, RED, stream=err), file=err, flush=True)
    elif event.kind == run_mod.MESSAGE:
        print(markdown(event.text, out), file=out, flush=True)


# -------------------------------------------------------------------- banner


def team_banner(cfg, stream: TextIO | None = None, subtitle: str = "", footer: str = "") -> None:
    """The header shown when a chat or the receptionist starts: brand + team."""
    stream = stream or sys.stdout
    gray = lambda text: style(text, GRAY, stream=stream)  # noqa: E731
    title = f"{icon('brand', stream)} " + style("agent-hopper", BOLD, MAGENTA, stream=stream)
    if subtitle:
        title += gray(f"  ·  {subtitle}")
    lines = [title, ""]
    for name, role in cfg.roles.items():
        line = pad(role_tag(name, stream), 17) + agent_text(role.primary, stream)
        extras = []
        if getattr(role, "partner", None):
            extras.append(f"⇄ {role.partner.describe()}")
        elif role.critic:
            extras.append(f"{icon('critic', stream)} {role.critic.describe()}")
        if role.fallbacks:
            extras.append(f"+{len(role.fallbacks)} fallback")
        if getattr(role, "access", None) == "full":
            extras.append(f"{icon('unlock', stream)} full")
        if extras:
            line += gray("   " + " · ".join(extras))
        lines.append("  " + line)
    if footer:
        lines += ["", gray(f"  {footer}")]
    width = max(visible_width(x) for x in lines) + 2
    h, v = ("─", "│") if _fancy(stream) else ("-", "|")
    corners = ("╭", "╮", "╰", "╯") if _fancy(stream) else ("+", "+", "+", "+")
    print(gray(corners[0] + h * width + corners[1]), file=stream)
    for x in lines:
        print(gray(v) + " " + pad(x, width - 1) + gray(v), file=stream)
    print(gray(corners[2] + h * width + corners[3]), file=stream, flush=True)
