"""Subprocess helpers shared by providers.

Providers receive a `Runner` instead of calling `subprocess` directly, so tests
can replace real CLIs with canned output.
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

# ------------------------------------------------- starting agent-hopper again

PACKAGE_ROOT = str(Path(__file__).resolve().parent.parent)


def self_command() -> list[str]:
    """The command that starts agent-hopper again (for hooks, MCP servers and
    the status line): the prebuilt executable itself, or this interpreter
    with `-m agent_hopper`."""
    if getattr(sys, "frozen", False):
        return [sys.executable]
    return [sys.executable, "-m", "agent_hopper"]


def self_pythonpath() -> str | None:
    """PYTHONPATH that lets `self_command()` find this package even when it is
    not installed (run from a checkout). None for the prebuilt executable."""
    if getattr(sys, "frozen", False):
        return None
    return os.pathsep.join(p for p in (PACKAGE_ROOT, os.environ.get("PYTHONPATH")) if p)


@dataclass
class RunResult:
    returncode: int
    stdout: str
    stderr: str


class Runner(Protocol):
    def __call__(self, args: list[str], *, timeout: float, cwd: str | None = None) -> RunResult: ...


def default_runner(args: list[str], *, timeout: float, cwd: str | None = None) -> RunResult:
    try:
        proc = subprocess.run(
            args,
            capture_output=True,
            text=True,
            timeout=timeout,
            cwd=cwd or tempfile.gettempdir(),
            stdin=subprocess.DEVNULL,
        )
    except FileNotFoundError:
        return RunResult(127, "", f"{args[0]}: command not found")
    except subprocess.TimeoutExpired:
        return RunResult(124, "", f"{args[0]}: timed out after {timeout:.0f}s")
    return RunResult(proc.returncode, proc.stdout, proc.stderr)


class JsonRpcError(RuntimeError):
    pass


class JsonRpcStdioClient:
    """Minimal newline-delimited JSON-RPC 2.0 client over a child's stdio.

    Used for CLIs that expose a long-running server mode (e.g. `codex app-server`).
    """

    def __init__(self, args: list[str], *, cwd: str | None = None,
                 popen: Callable[..., Any] = subprocess.Popen) -> None:
        self._proc = popen(
            args,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
            cwd=cwd or tempfile.gettempdir(),
        )
        self._lines: queue.Queue[str | None] = queue.Queue()
        self._next_id = 1
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self) -> None:
        assert self._proc.stdout is not None
        for line in self._proc.stdout:
            self._lines.put(line)
        self._lines.put(None)  # EOF

    def _send(self, message: dict[str, Any]) -> None:
        assert self._proc.stdin is not None
        self._proc.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
        self._proc.stdin.flush()

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        msg: dict[str, Any] = {"method": method}
        if params is not None:
            msg["params"] = params
        self._send(msg)

    def request(self, method: str, params: dict[str, Any] | None = None, *, timeout: float = 15.0) -> Any:
        req_id = self._next_id
        self._next_id += 1
        msg: dict[str, Any] = {"id": req_id, "method": method}
        if params is not None:
            msg["params"] = params
        self._send(msg)

        deadline = time.monotonic() + timeout
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise JsonRpcError(f"{method}: no response within {timeout:.0f}s")
            try:
                line = self._lines.get(timeout=left)
            except queue.Empty:
                continue
            if line is None:
                raise JsonRpcError(f"{method}: server exited before responding")
            try:
                data = json.loads(line)
            except json.JSONDecodeError:
                continue  # ignore non-JSON noise
            if data.get("id") != req_id:
                continue  # notification or another response
            if "error" in data:
                raise JsonRpcError(f"{method}: {data['error']}")
            return data.get("result")

    def close(self) -> None:
        try:
            if self._proc.stdin:
                self._proc.stdin.close()
        except OSError:
            pass
        try:
            self._proc.terminate()
            self._proc.wait(timeout=3)
        except Exception:
            self._proc.kill()

    def __enter__(self) -> JsonRpcStdioClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
