"""Running agents headless: the provider-neutral request, events and result.

A provider turns a `RunRequest` into a command line for its CLI and translates
the CLI's JSONL output into `AgentEvent`s. `JsonlAgentRun` does the process
handling (streaming, timeout, cancel) for every provider, so a plugin only
writes `build_command` and a line parser.

    run = provider.run(RunRequest(prompt="...", workdir=Path(".")))
    for event in run:          # streams while the agent works
        print(event.kind, event.text)
    run.result                 # RunResult, available once the stream ends
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .quota import QuotaReport

# How much the agent may touch. Each provider maps these onto its own CLI's
# permission flags; see the provider modules for the exact mapping. "auto":
# edits and commands, with the CLI's own safety check on risky actions (Claude
# Code's auto mode); providers without one treat it as workspace-write.
ACCESS_LEVELS = ("read-only", "workspace-write", "auto", "full")


@dataclass(frozen=True)
class McpServer:
    """A stdio MCP server the agent may use during the run (e.g. agent-hopper's
    own `delegate` tool). Each provider maps this onto its CLI's MCP flags."""

    name: str
    command: str
    args: tuple[str, ...] = ()
    env: tuple[tuple[str, str], ...] = ()
    tools: tuple[str, ...] = ()  # tool names, so permission allowlists can include them
    tool_timeout_s: int = 3600  # a delegated subtask can take a long time


@dataclass
class RunRequest:
    prompt: str
    workdir: Path = field(default_factory=Path.cwd)
    model: str | None = None
    effort: str | None = None
    access: str = "workspace-write"
    resume: str | None = None  # provider session id to continue
    system_prompt: str | None = None  # appended to the provider's own system prompt
    timeout: float | None = None  # seconds for the whole run
    mcp_servers: list[McpServer] = field(default_factory=list)
    max_turns: int | None = None  # the most agent turns of this run, where the CLI can limit them
    sandbox: bool = False  # run shell commands in the CLI's OS-level sandbox, where it has one
    deny: tuple[str, ...] = ()  # actions the CLI must refuse, in Claude Code's permission-rule syntax

    def __post_init__(self) -> None:
        if self.access not in ACCESS_LEVELS:
            raise ValueError(f"access must be one of {', '.join(ACCESS_LEVELS)}, got {self.access!r}")
        self.workdir = Path(self.workdir)


# Event kinds, the same for every provider:
SESSION = "session"          # data: session_id, model
MESSAGE = "message"          # text: what the agent said
TOOL_CALL = "tool_call"      # text: short description; data: name, input
TOOL_RESULT = "tool_result"  # text: output (shortened); data: name, ok
QUOTA = "quota"              # data: report (QuotaReport)
ERROR = "error"              # text: message
OTHER = "other"              # anything else worth keeping; see raw


@dataclass
class AgentEvent:
    kind: str
    text: str = ""
    data: dict[str, Any] = field(default_factory=dict)
    raw: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        data = {k: (v.to_dict() if isinstance(v, QuotaReport) else v) for k, v in self.data.items()}
        return {"kind": self.kind, "text": self.text, "data": data}


@dataclass
class RunResult:
    provider: str
    ok: bool = False
    final_text: str = ""
    session_id: str | None = None
    quota_exhausted: bool = False  # the run stopped because the provider's quota ran out
    error: str | None = None
    usage: dict[str, Any] = field(default_factory=dict)
    quota: QuotaReport | None = None  # latest quota seen during the run, if any
    exit_code: int | None = None
    duration_s: float = 0.0
    denied: list[str] = field(default_factory=list)  # actions the CLI refused (permission rules, auto mode)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["quota"] = self.quota.to_dict() if self.quota else None
        return d


class RunState:
    """Mutable state a line parser fills in while the stream is read."""

    def __init__(self, provider: str) -> None:
        self.result = RunResult(provider)
        self.finished = False  # parser saw the CLI's own "done" event

    def saw_quota(self, report: QuotaReport) -> None:
        self.result.quota = report
        if report.blocked:
            self.result.quota_exhausted = True


LineParser = Callable[[dict[str, Any], RunState], list[AgentEvent]]


def shorten(text: str, limit: int = 2000) -> str:
    text = text or ""
    if len(text) <= limit:
        return text
    half = limit // 2  # both ends: a command's outcome (a test summary, an error) is at the end
    return f"{text[:half]}\n... [{len(text) - limit} chars left out] ...\n{text[-half:]}"


class JsonlAgentRun:
    """Runs a CLI that prints one JSON event per line and parses it as it streams."""

    def __init__(self, provider: str, args: list[str], parser: LineParser, *, cwd: Path,
                 timeout: float | None = None, env: dict[str, str] | None = None,
                 on_start: Callable[[], None] | None = None, on_finish: Callable[[], None] | None = None,
                 popen: Callable[..., Any] = subprocess.Popen) -> None:
        self.args, self.cwd, self.timeout = args, cwd, timeout
        # Setup and cleanup a provider needs around the process (e.g. a temporary
        # config file). on_finish runs exactly once if on_start ran.
        self._on_start, self._on_finish = on_start, on_finish
        self.env = {**os.environ, **env} if env else None
        self._parser, self._popen = parser, popen
        self._state = RunState(provider)
        self._proc: Any = None
        self._started = False

    @property
    def result(self) -> RunResult:
        return self._state.result

    def cancel(self) -> None:
        if self._proc and self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._proc.kill()

    def __iter__(self) -> Iterator[AgentEvent]:
        if self._started:
            raise RuntimeError("a run can only be iterated once")
        self._started = True
        res, start = self.result, time.monotonic()
        try:
            if self._on_start:
                self._on_start()
        except Exception as exc:  # e.g. the workdir is not writable
            res.error = f"could not prepare the run: {exc}"
            yield AgentEvent(ERROR, res.error)
            return
        try:
            yield from self._stream(res, start)
        finally:
            if self._on_finish:
                self._on_finish()

    def _stream(self, res: RunResult, start: float) -> Iterator[AgentEvent]:
        with _ACTIVE_LOCK:
            if SHUTDOWN.is_set():  # agent-hopper is closing: start nothing new
                res.error = INTERRUPTED
                yield AgentEvent(ERROR, res.error)
                return
            try:
                self._proc = self._popen(self.args, cwd=str(self.cwd), env=self.env, stdin=subprocess.DEVNULL,
                                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1)
            except FileNotFoundError:
                res.error = f"{self.args[0]}: command not found"
                yield AgentEvent(ERROR, res.error)
                return
            _ACTIVE.add(self)
        try:
            yield from self._read(res, start)
        finally:
            with _ACTIVE_LOCK:
                _ACTIVE.discard(self)
            if SHUTDOWN.is_set() and not res.ok:
                res.error = INTERRUPTED

    def _read(self, res: RunResult, start: float) -> Iterator[AgentEvent]:
        lines: queue.Queue[str | None] = queue.Queue()
        stderr_tail: deque[str] = deque(maxlen=20)
        threading.Thread(target=_pump, args=(self._proc.stdout, lines.put, lambda: lines.put(None)),
                         daemon=True).start()
        err_thread = threading.Thread(target=_pump, args=(self._proc.stderr, stderr_tail.append, None),
                                      daemon=True)
        err_thread.start()

        deadline = start + self.timeout if self.timeout else None
        try:
            while True:
                wait = None if deadline is None else deadline - time.monotonic()
                if wait is not None and wait <= 0:
                    self.cancel()
                    res.error = f"timed out after {self.timeout:.0f}s"
                    yield AgentEvent(ERROR, res.error)
                    break
                try:
                    line = lines.get(timeout=wait)
                except queue.Empty:
                    continue
                if line is None:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue  # CLIs sometimes print plain-text noise
                if not isinstance(event, dict):
                    continue
                yield from self._parser(event, self._state)
        finally:
            if self._proc.poll() is None and not self._state.finished:
                self.cancel()  # consumer stopped early, or timeout
            res.exit_code = self._proc.wait()
            err_thread.join(timeout=1)
            for stream in (self._proc.stdout, self._proc.stderr):
                try:
                    stream.close()
                except (OSError, ValueError):
                    pass
            res.duration_s = round(time.monotonic() - start, 2)

        if res.error is None and not res.ok:
            tail = " ".join(s.strip() for s in stderr_tail).strip()
            res.error = (tail[-500:] if tail else None) or f"{self.args[0]} exited with code {res.exit_code}"


# Every agent process agent-hopper is running, so that closing agent-hopper can
# stop them all (and their sessions can be resumed later) instead of leaving
# them running unseen.
SHUTDOWN = threading.Event()
INTERRUPTED = "interrupted: agent-hopper was closed"
_ACTIVE: set[JsonlAgentRun] = set()
_ACTIVE_LOCK = threading.Lock()


def shut_down() -> None:
    """Stop every running agent and refuse new ones. Their sessions stay on
    disk, so the work can be resumed."""
    SHUTDOWN.set()
    with _ACTIVE_LOCK:
        runs = list(_ACTIVE)
    for run in runs:
        run.cancel()


def _pump(stream: Any, on_line: Callable[[str], None], on_eof: Callable[[], None] | None) -> None:
    try:
        for line in stream:
            on_line(line)
    finally:
        if on_eof:
            on_eof()
