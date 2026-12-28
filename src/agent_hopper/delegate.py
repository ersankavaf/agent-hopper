"""Delegation: lets a role hand subtasks to the roles in its `delegates_to`
(by default, lead to mid and simple; see Config.delegates).

agent-hopper gives the role's agent one extra tool, `delegate(role, task)`,
through a small stdio MCP server (this module), started for that one role.
Both Claude Code and Codex can load MCP servers per run, so delegation works
the same for any provider whose plugin passes `RunRequest.mcp_servers` on to
its CLI.

A delegated subtask runs as a full role chain (HandoverRunner), so it gets
the role's own provider/model/effort and automatic handover; a role with a
partner runs it as a pair. A subtask's role may delegate further, to its own
`delegates_to` (config check refuses circles). Subtasks run one at a time:
they share the working directory, and parallel edits would clash. Progress is
logged to <workdir>/.agent-hopper/logs/.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TextIO

from . import config as config_mod
from . import mcpserver, proc
from . import run as run_mod
from . import status as status_mod
from .run import ERROR, MESSAGE, TOOL_CALL, McpServer
from .sessions import RESUME_NOTE, SessionStore, cut_off_session

# The role of the subtask an agent is running, set in the environment of every
# agent a subtask starts. A delegate server serves only the role it was started
# for, and inside a subtask only that subtask's own role, so an agent cannot
# use another role's tool, even when a provider (agy) loads MCP servers from a
# shared workspace file.
SUBTASK_ENV = "AGENT_HOPPER_SUBTASK"

SERVER_NAME = "agent_hopper"
TOOL = "delegate"
LOG_DIR = Path(".agent-hopper") / "logs"


def delegate_roles(cfg: config_mod.Config, role: str = "lead") -> list[str]:
    return cfg.delegates(role)


def delegator_instructions(cfg: config_mod.Config, role: str) -> str:
    """Appended to a role's system prompt when it can delegate."""
    roles = delegate_roles(cfg, role)
    about = cfg.roles[role].about
    lines = [
        f"You are the {role} agent of a team run by agent-hopper" + (f": {about}." if about else ".")
        + " Keep the hard parts (design, tricky code, final review) for yourself.",
        "",
        f"Hand subtasks to the other agents with the `{TOOL}` tool "
        f"(it may appear as mcp__{SERVER_NAME}__{TOOL}):",
    ]
    for r in roles:
        rc = cfg.roles[r]
        can = {"read-only": "can only read files", "workspace-write": "can edit files but cannot run commands",
               "full": "can edit files and run shell commands (e.g. ffmpeg, tests)"}
        access = can.get(config_mod.effective_access(rc.access, None), "")
        pair = f", with {rc.partner.describe()} as a pair that checks the result" if rc.partner else ""
        lines.append(f"- {r}: {rc.about} (agent: {rc.primary.describe()}{pair}; {access})")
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
                parent_job: str | None = None, role: str = "lead") -> McpServer:
    """How to launch this module as the MCP server of `role`'s agent.
    max_access: the run's --access, a ceiling for every subtask (None: roles use their own level)."""
    command, *prefix = proc.self_command()
    pythonpath = proc.self_pythonpath()
    return McpServer(
        name=SERVER_NAME,
        command=command,
        args=(*prefix, "--config", str(Path(config_path).resolve()), "mcp-delegate",
              "--cwd", str(Path(workdir).resolve()), "--role", role,
              *(("--max-access", max_access) if max_access else ())),
        env=(*((("PYTHONPATH", pythonpath),) if pythonpath else ()),
             *(((PARENT_JOB_ENV, parent_job),) if parent_job else ())),
        tools=(TOOL,),
    )


# ------------------------------------------------------------------ the server

def tool_definition(cfg: config_mod.Config, role: str = "lead") -> dict[str, Any]:
    roles = delegate_roles(cfg, role)
    described = "; ".join(f"{r} = {cfg.roles[r].about} ({cfg.roles[r].primary.describe()})" for r in roles)
    return {
        "name": TOOL,
        "description": ("Give a self-contained subtask to another agent of the team and wait for its result. "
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
        os.environ[SUBTASK_ENV] = role  # inherited by every agent this subtask starts
        providers = {}
        rc = cfg.roles[role]
        if rc.partner:
            return _pair_subtask(cfg, role, task, workdir, max_access)
        for spec in [rc.primary, *rc.fallbacks]:
            if spec.provider not in providers:
                try:
                    providers[spec.provider] = registry.get(spec.provider)()
                except registry.ProviderLoadError:
                    pass
        log_dir = workdir / LOG_DIR
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / f"{datetime.now(UTC):%Y%m%d-%H%M%S}-{role}.log"
        job = status_mod.JobBoard(workdir).start(role, task, parent=os.environ.get(PARENT_JOB_ENV))
        with log_path.open("a", encoding="utf-8") as log:
            log.write(f"# {role} subtask\n\n{task}\n\n")

            def on_event(spec, event):
                job.update(agent=spec.describe(), step=status_mod.step_text(event))
                if event.kind in (TOOL_CALL, MESSAGE, ERROR):
                    log.write(f"[{spec.describe()}] {event.kind}: {event.text[:500]}\n")
                    log.flush()

            def on_session(spec, session_id):
                job.data["session_id"], job.data["session_agent"] = session_id, spec.describe()
                store.set_agent("subtasks", role, provider=spec.provider, agent=spec.describe(),
                                session_id=session_id, task=task)

            def on_notice(text):
                job.update(step=status_mod.notice_step(text))
                log.write(f"» {text}\n")
                log.flush()

            access = config_mod.effective_access(rc.access, max_access)
            log.write(f"» {role} access: {access}\n")
            system, servers = None, []
            doer = providers.get(rc.primary.provider)
            if delegate_roles(cfg, role) and doer is not None and doer.supports_mcp:
                system = delegator_instructions(cfg, role)
                servers = [server_spec(cfg.path, workdir, max_access, parent_job=job.data["id"], role=role)]
                log.write(f"» {role} can delegate to: {', '.join(delegate_roles(cfg, role))}\n")
            runner = ReviewedRunner(rc, cfg.handover, providers, workdir=workdir, access=access,
                                    system_prompt=system, mcp_servers=servers,
                                    on_event=on_event, on_notice=on_notice, on_session=on_session)
            resume = store.resume_for("subtasks", rc) if continue_previous else None
            prompt = None
            cut = cut_off_session(workdir, rc, task, subtask=True)
            if cut and (resume is None or resume == cut):  # the cut-off subtask sent again
                resume, prompt = cut, RESUME_NOTE + task
            if continue_previous or prompt:
                log.write(f"» continuing {role}'s {'cut-off subtask' if prompt else 'previous session'}: "
                          f"{_describe(resume) or 'none recorded, starting fresh'}\n")
            try:
                reviewed = runner.run(task, prompt=prompt, resume=resume)
            except BaseException:
                job.finish("stopped")
                raise
        chain = reviewed.chain
        from . import orchestrator
        job.finish(orchestrator.finish_state(chain))
        if not run_mod.SHUTDOWN.is_set():
            orchestrator.remember(store, "subtasks", role, orchestrator.last_session(reviewed))
        used = list(dict.fromkeys(a.agent.describe() for c in reviewed.chains for a in c.attempts if a.result))
        head = (f"{role} subtask {'finished' if chain.ok else 'FAILED'}"
                f" (agent: {', '.join(used) or 'none'}; log: {log_path})")
        if reviewed.handoffs:
            head += f"\nIt was handed over {len(reviewed.handoffs)} time(s) because of quota."
        if rc.critic or reviewed.checks:
            head += f"\nReview: {reviewed.summary()}."
            if reviewed.approved is False:
                head += "\nUnresolved issues:\n" + "\n".join(f"- {i}" for i in reviewed.open_issues)
        if chain.out_of_quota:
            head += "\nEvery agent for this role is out of quota. Do the subtask yourself or try later."
        body = chain.final_text or (chain.final.error if chain.final and chain.final.error else "(no output)")
        return chain.ok, f"{head}\n\n{body}"

    return run_subtask


def _pair_subtask(cfg: config_mod.Config, role: str, task: str, workdir: Path,
                  max_access: str | None) -> tuple[bool, str]:
    """A subtask for a role with a partner: the pair thinks it through, and
    one of them does it while the other checks the result."""
    from . import orchestrator
    from . import pair as pair_mod
    opts = orchestrator.RunOptions(workdir=workdir, access=max_access)
    providers = orchestrator.load_providers(cfg, lambda text: None)
    job = status_mod.JobBoard(workdir).start(role, task, parent=os.environ.get(PARENT_JOB_ENV))
    try:
        result = pair_mod.Pair(cfg, providers, opts, role=role).run(task)
    except BaseException:
        job.finish("stopped")
        raise
    job.finish("done" if result.ok else "failed")
    head = (f"{role} subtask {'finished' if result.ok else 'FAILED'} (pair: "
            f"{' and '.join(result.members) or 'nobody had quota'}; discussion: {result.log})")
    if result.implemented:
        head += f"\nImplemented: {result.impl_status}"
    return result.ok, f"{head}\n\n{result.answer}"


def _describe(resume) -> str | None:
    return f"{resume[0].describe()} session {resume[1]}" if resume else None


def refusal(cfg: config_mod.Config, role: str, subtask_role: str | None) -> str | None:
    """Why the delegate server of `role` must not offer its tool, or None.
    subtask_role: the SUBTASK_ENV of the process (the subtask it runs in)."""
    if role not in cfg.roles:
        return f"there is no role named {role}; do this subtask yourself"
    if subtask_role and subtask_role != role:
        return f"delegate belongs to the {role} agent, not to this {subtask_role} subtask; do it yourself"
    if not delegate_roles(cfg, role):
        return f"the {role} role delegates to nobody (delegates_to); do this subtask yourself"
    return None


def serve(cfg: config_mod.Config, run_subtask: SubtaskRunner, *, stdin: TextIO = sys.stdin,
          stdout: TextIO = sys.stdout, role: str = "lead", refuse: str | None = None,
          nested: bool = False) -> None:
    """Serve `role`'s delegate tool over stdio. refuse: list no tools and
    answer every call with this (see refusal); nested is the old name for a
    refusal inside a subtask."""
    if nested and refuse is None:
        refuse = "delegate is only available to the lead agent; do this subtask yourself"
    definition = tool_definition(cfg, role)
    allowed = definition["inputSchema"]["properties"]["role"]["enum"]

    def handle(args: dict[str, Any], progress) -> tuple[bool, str]:
        role, task = args.get("role"), (args.get("task") or "").strip()
        if role not in allowed or not task:
            return False, f"role must be one of {allowed} and task must not be empty"
        if args.get("continue"):
            return run_subtask(role, task, True)
        return run_subtask(role, task)

    mcpserver.serve([mcpserver.Tool(definition, handle)], stdin=stdin, stdout=stdout, on_close=run_mod.shut_down,
                    refuse=refuse)


def _version() -> str:
    from . import __version__
    return __version__
