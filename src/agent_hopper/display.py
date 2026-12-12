"""Terminal output for agent events and notices (used by `run` and the chat)."""

from __future__ import annotations

import os
import sys
from typing import TextIO

from . import run as run_mod


def _color(stream: TextIO) -> bool:
    return stream.isatty() and not os.environ.get("NO_COLOR")


def style(text: str, code: str, stream: TextIO | None = None) -> str:
    return f"\033[{code}m{text}\033[0m" if _color(stream or sys.stderr) else text


DIM, CYAN, YELLOW, RED, BOLD, GREEN = "2", "36", "33", "31", "1", "32"


def notice(text: str, stream: TextIO | None = None) -> None:
    stream = stream or sys.stderr
    print(style(f"» {text}", CYAN, stream), file=stream, flush=True)


def event(event: run_mod.AgentEvent, out: TextIO | None = None, err: TextIO | None = None) -> None:
    out, err = out or sys.stdout, err or sys.stderr  # looked up per call, so redirection works
    if event.kind == run_mod.SESSION:
        line = f"· session {event.data.get('session_id')}" + \
            (f" ({event.data['model']})" if event.data.get("model") else "")
        print(style(line, DIM, err), file=err, flush=True)
    elif event.kind == run_mod.TOOL_CALL:
        print(style(f"→ {event.text[:200]}", DIM, err), file=err, flush=True)
    elif event.kind == run_mod.TOOL_RESULT:
        ok = event.data.get("ok", True)
        first = event.text.strip().splitlines()[0][:160] if event.text.strip() else ""
        print(style(f"  {'✓' if ok else '✗'} {first}", DIM if ok else YELLOW, err), file=err, flush=True)
    elif event.kind == run_mod.QUOTA:
        rep = event.data["report"]
        windows = ", ".join(f"{w.label} {w.used:.0%}" for w in rep.windows)
        print(style(f"· quota {windows}" + (" BLOCKED" if rep.blocked else ""), DIM, err), file=err, flush=True)
    elif event.kind == run_mod.ERROR:
        print(style(f"! {event.text}", RED, err), file=err, flush=True)
    elif event.kind == run_mod.MESSAGE:
        print(event.text, file=out, flush=True)
