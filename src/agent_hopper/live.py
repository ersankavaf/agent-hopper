"""A full-screen view that stays open and keeps itself up to date.

Used by `agent-hopper quota`: the quota is read again every `interval`
seconds in a background thread, and the screen is redrawn every second so
reset countdowns and the "updated ... ago" line keep moving. Ctrl-C leaves
it and gives the terminal back as it was.

The screen is drawn in the terminal's alternate buffer (like `top` or
`less`), line by line over the previous frame, so it does not flicker.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import TextIO

from . import display
from .quota import QuotaReport

ENTER = "\x1b[?1049h\x1b[?25l"  # alternate screen, hide the cursor
LEAVE = "\x1b[?25h\x1b[?1049l"  # show the cursor, back to the normal screen


@dataclass
class Readings:
    """The latest reading of every provider, keeping the last good one when a
    read fails (so a short outage does not blank the table)."""
    reports: list[QuotaReport] = field(default_factory=list)
    read_at: float | None = None  # wall clock of the last finished read
    failed: dict[str, tuple[str, float | None]] = field(default_factory=dict)  # provider -> (error, good_at)
    good_at: dict[str, float] = field(default_factory=dict)
    reading: bool = False

    def update(self, new: Sequence[QuotaReport], now: float) -> None:
        old = {r.provider: r for r in self.reports}
        merged = []
        for rep in new:
            prev = old.get(rep.provider)
            if not rep.ok and prev is not None and prev.ok:
                merged.append(prev)
                self.failed[rep.provider] = (rep.error or "read failed", self.good_at.get(rep.provider))
            else:
                merged.append(rep)
                self.failed.pop(rep.provider, None)
                if rep.ok:
                    self.good_at[rep.provider] = now
        self.reports, self.read_at = merged, now


def _ago(seconds: float) -> str:
    seconds = max(0, int(seconds))
    return f"{seconds}s" if seconds < 60 else f"{seconds // 60}m {seconds % 60:02d}s"


def footer(state: Readings, interval: float, now: float, out: TextIO) -> list[str]:
    lines = []
    parts = []
    if state.read_at is not None:
        stamp = time.strftime("%H:%M:%S", time.localtime(state.read_at))
        parts.append(f"updated {stamp} ({_ago(now - state.read_at)} ago)")
    if state.reading:
        lines.append(f"{display.icon('wait', out)} " + display.style(
            " · ".join(["reading quota…", *parts]), display.CYAN, stream=out))
    elif parts:
        nxt = max(0.0, state.read_at + interval - now)
        lines.append(f"{display.icon('handover', out)} " + display.style(
            " · ".join([*parts, f"next read in {_ago(nxt)}"]), display.GRAY, stream=out))
    for provider, (error, good_at) in sorted(state.failed.items()):
        since = time.strftime("%H:%M", time.localtime(good_at)) if good_at else "earlier"
        lines.append(display.style(f"{display.icon('warn', out)} {provider}: last read failed "
                                   f"({error[:60]}); showing the reading from {since}", display.YELLOW, stream=out))
    lines.append(display.style("Ctrl-C to quit", display.GRAY, stream=out))
    return lines


def watch(read: Callable[[], list[QuotaReport]], render: Callable[[list[QuotaReport]], str], *,
          interval: float, out: TextIO, redraw: float = 1.0, stop: threading.Event | None = None,
          clock: Callable[[], float] = time.time) -> int:
    """Show `render(reports)` until Ctrl-C (or `stop` is set), reading again
    every `interval` seconds."""
    stop = stop or threading.Event()
    state = Readings()
    wake = threading.Event()  # set when a read finishes, so it shows at once

    def reader() -> None:
        while not stop.is_set():
            state.reading = True
            wake.set()
            try:
                reports = read()
            except Exception as exc:  # noqa: BLE001 - keep the view alive
                reports = [QuotaReport(r.provider, error=str(exc)[:200]) for r in state.reports]
            state.update(reports, clock())
            state.reading = False
            wake.set()
            stop.wait(interval)

    thread = threading.Thread(target=reader, name="agent-hopper-quota-watch", daemon=True)
    out.write(ENTER)
    out.flush()
    try:
        thread.start()
        while not stop.is_set():
            body = render(state.reports) if state.reports else ""
            lines = (body.split("\n") if body else []) + [""] + footer(state, interval, clock(), out)
            # Home, then each line over the old one (clearing its tail), then clear the rest.
            out.write("\x1b[H" + "".join(f"{line}\x1b[K\n" for line in lines) + "\x1b[J")
            out.flush()
            wake.wait(redraw)
            wake.clear()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        out.write(LEAVE)
        out.flush()
    return 0
