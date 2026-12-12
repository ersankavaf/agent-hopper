"""Delegation: lets the lead agent hand subtasks to the mid and simple roles.

agent-hopper gives the lead agent one extra tool, `delegate(role, task)`,
through a small stdio MCP server (this module). Both Claude Code and Codex
can load MCP servers per run, so delegation works the same for any provider
whose plugin passes `RunRequest.mcp_servers` on to its CLI.

A delegated subtask runs as a full role chain (HandoverRunner), so it gets
the role's own provider/model/effort and automatic handover. Subtasks run one
at a time: they share the working directory, and parallel edits would clash.
Progress is logged to <workdir>/.agent-hopper/logs/.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, TextIO

from . import config as config_mod
from .run import ERROR, MESSAGE, TOOL_CALL, McpServer

# Set in the environment of every agent a subtask runs. A delegate server
# started inside a subtask offers no tools, so only the lead can delegate,
# even when a provider (agy) loads MCP servers from a shared workspace file.
SUBTASK_ENV = "AGENT_HOPPER_SUBTASK"

SERVER_NAME = "agent_hopper"
TOOL = "delegate"
DELEGATE_ROLES = ("mid", "simple")
LOG_DIR = Path(".agent-hopper") / "logs"


def delegate_roles(cfg: config_mod.Config) -> list[str]:
    return [r for r in DELEGATE_ROLES if r in cfg.roles]


def lead_instructions(cfg: config_mod.Config) -> str:
    """Appended to the lead agent's system prompt when delegation is available."""
    roles = delegate_roles(cfg)
    lines = [
        "You are the lead agent of a team run by agent-hopper. You understand the problem, design the "
        "solution, split the work and review the results. Keep the hard parts (design, tricky code, final "
        "review) for yourself.",
        "",
        f"Hand easier subtasks to cheaper agents with the `{TOOL}` tool "
        f"(it may appear as mcp__{SERVER_NAME}__{TOOL}):",
    ]
    for r in roles:
        rc = cfg.roles[r]
        can = {"read-only": "can only read files", "workspace-write": "can edit files but cannot run commands",
               "full": "can edit files and run shell commands (e.g. ffmpeg, tests)"}
        access = can.get(config_mod.effective_access(rc.access, None), "")
        lines.append(f"- {r}: {config_mod.ROLES[r]} (agent: {rc.primary.describe()}; {access})")
    lines += [
        "",
        "Rules for delegating:",
        "- The other agent does not see this conversation. Write a self-contained task: goal, exact files "
        "and paths, constraints, and how to know it is done.",
        "- Subtasks run one at a time in the same working directory.",
        "- Check the result yourself before relying on it. Delegate again or fix it if it is wrong.",
        "- Do not delegate work that is faster to do yourself than to describe.",
    ]
    return "\n".join(lines)


def server_spec(config_path: Path, workdir: Path, max_access: str | None = None) -> McpServer:
    """max_access: the run's --access, a ceiling for every subtask (None: roles use their own level)."""
    """How to launch this module as an MCP server for a lead agent's CLI."""
    package_root = str(Path(__file__).resolve().parent.parent)  # works without installing
    pythonpath = os.pathsep.join(p for p in (package_root, os.environ.get("PYTHONPATH")) if p)
    return McpServer(
        name=SERVER_NAME,
        command=sys.executable,
        args=("-m", "agent_hopper", "--config", str(Path(config_path).resolve()), "mcp-delegate",
              "--cwd", str(Path(workdir).resolve()),
              *(("--max-access", max_access) if max_access else ())),
        env=(("PYTHONPATH", pythonpath),),
        tools=(TOOL,),
    )


# ------------------------------------------------------------------ the server

def tool_definition(cfg: config_mod.Config) -> dict[str, Any]:
    roles = delegate_roles(cfg)
    described = "; ".join(f"{r} = {config_mod.ROLES[r]} ({cfg.roles[r].primary.describe()})" for r in roles)
    return {
        "name": TOOL,
        "description": ("Give a self-contained subtask to a cheaper agent and wait for its result. "
                        f"Roles: {described}. The agent works in the same directory and does not see "
                        "your conversation, so include every detail it needs."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "role": {"type": "string", "enum": roles, "description": "which agent does the work"},
                "task": {"type": "string", "description": "complete, self-contained instructions"},
            },
            "required": ["role", "task"],
        },
    }


SubtaskRunner = Callable[[str, str], tuple[bool, str]]  # (role, task) -> (ok, report text)


def make_subtask_runner(cfg: config_mod.Config, workdir: Path, max_access: str | None) -> SubtaskRunner:
    from . import registry
    from .review import ReviewedRunner

    def run_subtask(role: str, task: str) -> tuple[bool, str]:
        providers = {}
        rc = cfg.roles[role]
        for spec in [rc.primary, *rc.fallbacks]:
            if spec.provider not in providers:
                try:
                    providers[spec.provider] = registry.get(spec.provider)()
                except registry.ProviderLoadError:
                    pass
        log_dir = workdir / LOG_DIR
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / f"{datetime.now(timezone.utc):%Y%m%d-%H%M%S}-{role}.log"
        with log_path.open("a", encoding="utf-8") as log:
            log.write(f"# {role} subtask\n\n{task}\n\n")

            def on_event(spec, event):
                if event.kind in (TOOL_CALL, MESSAGE, ERROR):
                    log.write(f"[{spec.describe()}] {event.kind}: {event.text[:500]}\n")
                    log.flush()

            def on_notice(text):
                log.write(f"» {text}\n")
                log.flush()

            access = config_mod.effective_access(rc.access, max_access)
            log.write(f"» {role} access: {access}\n")
            runner = ReviewedRunner(rc, cfg.handover, providers, workdir=workdir, access=access,
                                    on_event=on_event, on_notice=on_notice)
            reviewed = runner.run(task)
        chain = reviewed.chain
        used = list(dict.fromkeys(a.agent.describe() for c in reviewed.chains for a in c.attempts if a.result))
        head = (f"{role} subtask {'finished' if chain.ok else 'FAILED'}"
                f" (agent: {', '.join(used) or 'none'}; log: {log_path})")
        if reviewed.handoffs:
            head += f"\nIt was handed over {len(reviewed.handoffs)} time(s) because of quota."
        if rc.critic:
            head += f"\nReview: {reviewed.summary()}."
            if reviewed.approved is False:
                head += "\nUnresolved issues:\n" + "\n".join(f"- {i}" for i in reviewed.reviews[-1].issues)
        if chain.out_of_quota:
            head += "\nEvery agent for this role is out of quota. Do the subtask yourself or try later."
        body = chain.final_text or (chain.final.error if chain.final and chain.final.error else "(no output)")
        return chain.ok, f"{head}\n\n{body}"

    return run_subtask


def serve(cfg: config_mod.Config, run_subtask: SubtaskRunner, *, stdin: TextIO = sys.stdin,
          stdout: TextIO = sys.stdout, nested: bool = False) -> None:
    """A minimal MCP server (JSON-RPC 2.0, newline-delimited, over stdio).

    nested: the server was started by an agent that is itself a subtask; it
    then lists no tools and refuses calls.
    """

    def reply(msg_id: Any, result: Any = None, error: dict[str, Any] | None = None) -> None:
        msg: dict[str, Any] = {"jsonrpc": "2.0", "id": msg_id}
        if error is not None:
            msg["error"] = error
        else:
            msg["result"] = result
        stdout.write(json.dumps(msg) + "\n")
        stdout.flush()

    tool = tool_definition(cfg)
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
            reply(msg_id, {"protocolVersion": requested, "capabilities": {"tools": {}},
                           "serverInfo": {"name": "agent-hopper", "version": _version()}})
        elif method == "ping":
            reply(msg_id, {})
        elif method == "tools/list":
            reply(msg_id, {"tools": [] if nested else [tool]})
        elif method == "tools/call" and nested:
            reply(msg_id, {"isError": True, "content": [{"type": "text", "text":
                  "delegate is only available to the lead agent; do this subtask yourself"}]})
        elif method == "tools/call":
            params = msg.get("params") or {}
            args = params.get("arguments") or {}
            role, task = args.get("role"), (args.get("task") or "").strip()
            if params.get("name") != TOOL:
                reply(msg_id, error={"code": -32602, "message": f"unknown tool {params.get('name')!r}"})
            elif role not in tool["inputSchema"]["properties"]["role"]["enum"] or not task:
                reply(msg_id, {"isError": True, "content": [{"type": "text", "text":
                      f"role must be one of {tool['inputSchema']['properties']['role']['enum']} and task must not be empty"}]})
            else:
                try:
                    ok, text = run_subtask(role, task)
                except Exception as exc:  # report, never crash the lead's session
                    ok, text = False, f"agent-hopper could not run the subtask: {exc}"
                reply(msg_id, {"isError": not ok, "content": [{"type": "text", "text": text}]})
        else:
            reply(msg_id, error={"code": -32601, "message": f"method not found: {method}"})


def _version() -> str:
    from . import __version__
    return __version__
