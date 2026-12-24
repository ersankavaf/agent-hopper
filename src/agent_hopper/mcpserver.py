"""A minimal MCP server (JSON-RPC 2.0, newline-delimited, over stdio), shared
by agent-hopper's own servers: `delegate` for lead agents and the
receptionist's `dispatch` / `quota` tools.
"""

from __future__ import annotations

import json
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, TextIO

Progress = Callable[[str], None]
# A tool handler gets the call's arguments and a progress callback, and returns
# (ok, text). Raising is turned into an error result; it never stops the server.
Handler = Callable[[dict[str, Any], Progress], tuple[bool, str]]


# A resource reader gets the resources/read params and returns the text (JSON).
Reader = Callable[[dict[str, Any]], str]


@dataclass
class Resource:
    uri: str
    name: str
    reader: Reader
    mime_type: str = "application/json"


@dataclass
class Tool:
    definition: dict[str, Any]  # name, description, inputSchema
    handler: Handler

    @property
    def name(self) -> str:
        return self.definition["name"]


def _version() -> str:
    from . import __version__
    return __version__


def serve(tools: list[Tool], *, stdin: TextIO | None = None, stdout: TextIO | None = None,
          server_name: str = "agent-hopper", refuse: str | None = None,
          resources: list[Resource] | None = None, on_close: Callable[[], None] | None = None) -> None:
    """Serve `tools` (and `resources`) until stdin closes. `refuse`: list no
    tools and answer every call with this message (used inside subtasks so
    delegation cannot nest).

    Tool calls run in their own threads, so the server keeps answering pings
    and resource reads (Codex reads its status line every second) while a
    long job runs."""
    stdin, stdout = stdin or sys.stdin, stdout or sys.stdout
    lock = threading.Lock()
    by_name = {t.name: t for t in tools}
    by_uri = {r.uri: r for r in resources or []}
    calls: list[threading.Thread] = []

    def send(msg: dict[str, Any]) -> None:
        with lock:
            stdout.write(json.dumps({"jsonrpc": "2.0", **msg}) + "\n")
            stdout.flush()

    def reply(msg_id: Any, result: Any = None, error: dict[str, Any] | None = None) -> None:
        send({"id": msg_id, "error": error} if error is not None else {"id": msg_id, "result": result})

    def text_result(ok: bool, text: str) -> dict[str, Any]:
        return {"isError": not ok, "content": [{"type": "text", "text": text}]}

    try:
        for line in stdin:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            method, msg_id = msg.get("method"), msg.get("id")
            if msg_id is None:  # a notification (e.g. notifications/initialized)
                continue
            if method == "initialize":
                requested = (msg.get("params") or {}).get("protocolVersion") or "2025-06-18"
                caps: dict[str, Any] = {"tools": {}, **({"resources": {}} if by_uri else {})}
                reply(msg_id, {"protocolVersion": requested, "capabilities": caps,
                               "serverInfo": {"name": server_name, "version": _version()}})
            elif method == "ping":
                reply(msg_id, {})
            elif method == "tools/list":
                reply(msg_id, {"tools": [] if refuse else [t.definition for t in tools]})
            elif method == "tools/call":
                params = msg.get("params") or {}
                if refuse:
                    reply(msg_id, text_result(False, refuse))
                    continue
                tool = by_name.get(params.get("name"))
                if tool is None:
                    reply(msg_id, error={"code": -32602, "message": f"unknown tool {params.get('name')!r}"})
                    continue
                token = ((params.get("_meta") or {}).get("progressToken"))
                count = [0]

                def progress(text: str, token=token, count=count) -> None:
                    if token is None:
                        return
                    count[0] += 1
                    send({"method": "notifications/progress",
                          "params": {"progressToken": token, "progress": count[0], "message": text[:300]}})

                def call(tool=tool, params=params, msg_id=msg_id, progress=progress) -> None:
                    try:
                        ok, text = tool.handler(params.get("arguments") or {}, progress)
                    except Exception as exc:  # report, never crash the client's session
                        ok, text = False, f"agent-hopper could not run {tool.name}: {exc}"
                    try:
                        reply(msg_id, text_result(ok, text))
                    except (OSError, ValueError):
                        pass  # the client is gone (closed while the call ran)

                thread = threading.Thread(target=call, name=f"mcp-{tool.name}", daemon=True)
                calls.append(thread)
                thread.start()
            elif method == "resources/list":
                reply(msg_id, {"resources": [{"uri": r.uri, "name": r.name, "mimeType": r.mime_type}
                                             for r in by_uri.values()]})
            elif method == "resources/templates/list":
                reply(msg_id, {"resourceTemplates": []})
            elif method == "resources/read":
                params = msg.get("params") or {}
                res = by_uri.get(params.get("uri"))
                if res is None:
                    reply(msg_id, error={"code": -32602, "message": f"unknown resource {params.get('uri')!r}"})
                    continue
                try:
                    text = res.reader(params)
                except Exception as exc:  # noqa: BLE001
                    reply(msg_id, error={"code": -32603, "message": f"could not read {res.uri}: {exc}"})
                    continue
                reply(msg_id, {"contents": [{"uri": res.uri, "mimeType": res.mime_type, "text": text}]})
            else:
                reply(msg_id, error={"code": -32601, "message": f"method not found: {method}"})
    finally:
        # stdin closed or the server is being stopped: the client is gone.
        # on_close stops what the calls run (agent-hopper's servers stop their
        # agents, whose sessions stay resumable), then the calls end.
        if on_close is not None and any(t.is_alive() for t in calls):
            on_close()
        for thread in calls:
            thread.join(timeout=30)
