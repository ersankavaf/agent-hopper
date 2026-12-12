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
from . import mcpserver
from . import status as status_mod
from . import run as run_mod
from .run import ERROR, MESSAGE, SESSION, TOOL_CALL, McpServer
from .sessions import RESUME_NOTE, SessionStore, cut_off_session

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
        "- Set continue to true for a follow-up to a role's previous subtask, or to resume a subtask that "
        "was cut off; that agent then continues its own session with what it already knows.",
    ]
    return "\n".join(lines)


PARENT_JOB_ENV = "AGENT_HOPPER_PARENT_JOB"


def server_spec(config_path: Path, workdir: Path, max_access: str | None = None,
                parent_job: str | None = None) -> McpServer:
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
        env=(("PYTHONPATH", pythonpath), *(((PARENT_JOB_ENV, parent_job),) if parent_job else ())),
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
                "continue": {"type": "boolean", "default": False,
                             "description": "true to continue that role's previous subtask session (a "
                                            "follow-up or fix, or one cut off when agent-hopper closed)"},
            },
            "required": ["role", "task"],
        },
    }


SubtaskRunner = Callable[..., tuple[bool, str]]  # (role, task, continue_previous=False) -> (ok, report text)


def make_subtask_runner(cfg: config_mod.Config, workdir: Path, max_access: str | None) -> SubtaskRunner:
    from . import registry
    from .review import ReviewedRunner

    store = SessionStore(workdir)

    def run_subtask(role: str, task: str, continue_previous: bool = False) -> tuple[bool, str]:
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
        job = status_mod.JobBoard(workdir).start(role, task, parent=os.environ.get(PARENT_JOB_ENV))
        with log_path.open("a", encoding="utf-8") as log:
            log.write(f"# {role} subtask\n\n{task}\n\n")

            def on_event(spec, event):
                job.update(agent=spec.describe(), step=status_mod.step_text(event))
                if event.kind == SESSION and spec == rc.primary and event.data.get("session_id"):
                    job.data["session_id"] = event.data["session_id"]
                    store.set_agent("subtasks", role, provider=spec.provider, agent=spec.describe(),
                                    session_id=event.data["session_id"], task=task)
                if event.kind in (TOOL_CALL, MESSAGE, ERROR):
                    log.write(f"[{spec.describe()}] {event.kind}: {event.text[:500]}\n")
                    log.flush()

            def on_notice(text):
                job.update(step=status_mod.notice_step(text))
                log.write(f"» {text}\n")
                log.flush()

            access = config_mod.effective_access(rc.access, max_access)
            log.write(f"» {role} access: {access}\n")
            runner = ReviewedRunner(rc, cfg.handover, providers, workdir=workdir, access=access,
                                    on_event=on_event, on_notice=on_notice)
            resume = store.resume_for("subtasks", role, rc.primary.provider) if continue_previous else None
            prompt = None
            cut = cut_off_session(workdir, role, task, rc.primary.provider, subtask=True)
            if cut and (resume is None or resume == cut):  # the cut-off subtask sent again
                resume, prompt = cut, RESUME_NOTE + task
            if continue_previous or prompt:
                log.write(f"» continuing {role}'s {'cut-off subtask' if prompt else 'previous session'}: "
                          f"{resume or 'none recorded, starting fresh'}\n")
            try:
                reviewed = runner.run(task, prompt=prompt, resume=resume)
            except BaseException:
                job.finish("stopped")
                raise
        chain = reviewed.chain
        from . import orchestrator
        job.finish(orchestrator.finish_state(chain))
        if not run_mod.SHUTDOWN.is_set():
            store.set_agent("subtasks", role, provider=rc.primary.provider, agent=rc.primary.describe(),
                            session_id=orchestrator.last_session(rc, reviewed))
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
    """Serve the delegate tool over stdio.

    nested: the server was started by an agent that is itself a subtask; it
    then lists no tools and refuses calls.
    """
    definition = tool_definition(cfg)
    allowed = definition["inputSchema"]["properties"]["role"]["enum"]

    def handle(args: dict[str, Any], progress) -> tuple[bool, str]:
        role, task = args.get("role"), (args.get("task") or "").strip()
        if role not in allowed or not task:
            return False, f"role must be one of {allowed} and task must not be empty"
        if args.get("continue"):
            return run_subtask(role, task, True)
        return run_subtask(role, task)

    mcpserver.serve([mcpserver.Tool(definition, handle)], stdin=stdin, stdout=stdout, on_close=run_mod.shut_down,
                    refuse="delegate is only available to the lead agent; do this subtask yourself" if nested else None)


def _version() -> str:
    from . import __version__
    return __version__
