"""The receptionist inside its own CLI.

`agent-hopper` with no command starts the receptionist's provider CLI (Claude
Code, Codex, Qwen Code, ...) in its normal interactive mode, so that CLI draws
the terminal UI. agent-hopper adds two things:

- instructions: you are the receptionist, you do not do the work yourself;
- an MCP server (this module) with the team as tools:
    dispatch(role, task, continue)  run a job on one of the team's roles
    quota()                         remaining quota of every provider

A dispatched job runs exactly like `agent-hopper run` (delegation, per-role
access, handover, review). Progress is sent as MCP progress notifications and
written to <workdir>/.agent-hopper/logs/. The server lives as long as the
CLI session, so `continue: true` resumes the session of the agent that did
that role's last job.
"""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import config as config_mod
from . import mcpserver, orchestrator, proc
from . import run as run_mod
from .config import Config
from .run import ERROR, MESSAGE, TOOL_CALL, McpServer
from .sessions import RESUME_NOTE, SessionStore, cut_off_session

SERVER_NAME = "agent_hopper"
TOOLS = ("dispatch", "quota")
LOG_DIR = Path(".agent-hopper") / "logs"


def work_roles(cfg: Config) -> list[str]:
    return cfg.work_roles()


def role_icon(role: str) -> str:
    from .status import role_icon as icon
    return icon(role)


def instructions(cfg: Config) -> str:
    lines = [
        "You are the receptionist of a team of AI agents run by agent-hopper. You talk with the user; "
        "the team does the work. Do not edit files or run commands yourself, even if you could.",
        "",
        f"To get work done, call the `dispatch` tool (it may appear as mcp__{SERVER_NAME}__dispatch) "
        "with a role and a task:",
    ]
    for r in work_roles(cfg):
        rc = cfg.roles[r]
        access = config_mod.effective_access(rc.access, None)
        can = {"read-only": "reads only", "workspace-write": "edits files, no shell",
               "auto": "edits files and runs commands; risky ones are checked first",
               "full": "edits files and runs shell commands such as ffmpeg"}[access]
        pair = f" with {rc.partner.describe()} as a pair" if rc.partner else ""
        lines.append(f"- {r}: {rc.about} ({rc.primary.describe()}{pair}; {can})")
    lines += [
        "",
        "Rules:",
        f"- Pick the role whose job fits; among those, the cheapest that can clearly do it. When unsure, use "
        f"{cfg.default_role()}. Work that needs a shell command must go to a role that can run commands.",
        "- The agent does not see this conversation. Write the task as complete, self-contained "
        "instructions: goal, exact files, every detail and decision from the chat that it needs.",
        "- Set continue to true only for a follow-up to that same role's previous job (a fix, a change "
        "to what it just made); its own session then continues.",
        "- Answer questions and small talk yourself, without dispatching. Use the `quota` tool when the "
        "user asks about limits.",
        "- After a job, tell the user briefly what was done, in the user's language. Mention problems.",
        "- Make every reply easy to scan: Markdown with short **bold** labels, bullet lists, `code` for "
        "file names and commands, a small table when you compare things, and a few fitting emoji "
        "(✅ done, 🚧 problem, 📁 files, 📊 quota). Keep it tidy, not noisy.",
        "- One job at a time: wait for a dispatch to return before starting the next.",
    ]
    return "\n".join(lines)


STATUS_TOOL = "statusline"
STATUS_URI = "ui://agent-hopper/status"


def resume_notes(cfg: Config, workdir: Path) -> str:
    """Added to the instructions when `agent-hopper -c` reopens the
    receptionist: what was cut off and which agents can continue."""
    from . import status as status_mod
    store = SessionStore(workdir)
    jobs = status_mod.JobBoard(workdir).jobs()
    lines = ["", "# This session was resumed",
             "agent-hopper was closed and opened again; the conversation above is the earlier one."]
    cut = []
    for role in work_roles(cfg):
        latest = next((j for j in jobs if j.get("role") == role and not j.get("parent")), None)
        if latest and latest.get("state") in ("interrupted", "stopped", "running"):
            subs = [j for j in jobs if j.get("parent") == latest["id"] and j.get("state") != "done"]
            cut.append(f"- {role}: \"{latest.get('task', '')}\""
                       + (f" (its subtasks cut off: {', '.join(j['role'] for j in subs)})" if subs else ""))
    if cut:
        lines += ["Jobs cut off when agent-hopper closed:", *cut,
                  "Tell the user about them. To finish one, dispatch to the same role with continue: true and "
                  "a task such as \"You were interrupted; continue where you left off and finish the job.\" "
                  "The agent resumes its own session, and its subtasks can resume theirs."]
    saved = [r for r in work_roles(cfg) if store.agent("roles", r)]
    if saved:
        lines.append("Roles whose last session can be continued (continue: true): " + ", ".join(saved) + ".")
    return "\n".join(lines) if (cut or saved) else "\n".join(lines[:3])


def server_spec(config_path: Path, workdir: Path, max_access: str | None = None,
                statusline: bool = False) -> McpServer:
    """statusline: also serve the live status as an MCP status line (for Codex)."""
    command, *prefix = proc.self_command()
    pythonpath = proc.self_pythonpath()
    return McpServer(
        name=SERVER_NAME,
        command=command,
        args=(*prefix, "--config", str(Path(config_path).resolve()), "mcp-receptionist",
              "--cwd", str(Path(workdir).resolve()), *(("--max-access", max_access) if max_access else ()),
              *(("--statusline",) if statusline else ())),
        env=(("PYTHONPATH", pythonpath),) if pythonpath else (),
        tools=TOOLS,
        tool_timeout_s=6 * 3600,  # a lead job with delegation and review can take hours
    )


def tool_definitions(cfg: Config) -> dict[str, dict[str, Any]]:
    roles = work_roles(cfg)
    return {
        "dispatch": {
            "name": "dispatch",
            "description": ("Hand a job to one of the team's agents and wait for the result. "
                            + "; ".join(f"{r} = {cfg.roles[r].about}" for r in roles)
                            + ". The agent cannot see this conversation, so the task must be self-contained."),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "role": {"type": "string", "enum": roles},
                    "task": {"type": "string", "description": "complete, self-contained instructions"},
                    "continue": {"type": "boolean", "default": False,
                                 "description": "true for a follow-up to this role's previous job, or to "
                                                "finish a job that was cut off when agent-hopper closed"},
                },
                "required": ["role", "task"],
            },
        },
        "quota": {
            "name": "quota",
            "description": "Remaining quota (5-hour and weekly windows) of every provider the team uses.",
            "inputSchema": {"type": "object", "properties": {}},
        },
    }


class Reception:
    """State of one receptionist session (the MCP server process)."""

    def __init__(self, cfg: Config, opts: orchestrator.RunOptions, statusline: bool = False) -> None:
        self.cfg, self.opts, self.statusline = cfg, opts, statusline
        self.providers = orchestrator.load_providers(cfg, lambda w: None)
        self.store = SessionStore(opts.workdir)

    def dispatch(self, args: dict[str, Any], progress: mcpserver.Progress) -> tuple[bool, str]:
        role_name, task = args.get("role"), (args.get("task") or "").strip()
        if role_name not in work_roles(self.cfg) or not task:
            return False, f"role must be one of {work_roles(self.cfg)} and task must not be empty"
        rc = self.cfg.roles[role_name]
        if rc.partner:
            return self._pair(role_name, task, progress)
        resume = self.store.resume_for("roles", rc) if args.get("continue") else None
        cut = cut_off_session(self.opts.workdir, rc, task, subtask=False)
        prompt = None
        if cut and (resume is None or resume == cut):  # the cut-off job sent again: pick it up where it stopped
            resume, prompt = cut, RESUME_NOTE + task

        log_dir = self.opts.workdir / LOG_DIR
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / f"{datetime.now(UTC):%Y%m%d-%H%M%S}-{role_name}.log"
        with log_path.open("a", encoding="utf-8") as log:
            log.write(f"# {role_name} job\n\n{task}\n\n")

            def note(text: str) -> None:
                log.write(f"» {text}\n")
                log.flush()
                progress(text)

            def on_event(spec, event) -> None:
                if event.kind in (TOOL_CALL, MESSAGE, ERROR):
                    log.write(f"[{spec.describe()}] {event.kind}: {event.text[:500]}\n")
                    log.flush()
                if event.kind == TOOL_CALL:
                    progress(f"{role_icon(role_name)} {spec.provider}: {event.text[:150]}")

            if resume:
                note(f"🔁 continuing {role_name}'s " + ("cut-off job" if prompt else "previous session"))
            role, reviewed = orchestrator.run_role(self.cfg, role_name, task, providers=self.providers,
                                                   opts=self.opts, on_event=on_event, on_notice=note,
                                                   resume=resume, prompt=prompt)
            status = orchestrator.status_line(role, reviewed, self.opts)
            log.write(f"\n· {status}\n")

        chain = reviewed.chain
        mark = "✅" if chain.ok else ("🛑" if chain.out_of_quota else "❌")
        parts = [f"{mark} {role_icon(role_name)} {role_name} job {status}", f"📂 log: {log_path}"]
        if reviewed.handoffs:
            parts.append("🔄 handover notes: " + ", ".join(str(p) for p in reviewed.handoffs))
        if reviewed.approved is False and reviewed.reviews:
            parts.append("🚧 unresolved review issues:\n" + "\n".join(f"- {i}" for i in reviewed.reviews[-1].issues))
        if not chain.ok and chain.final and chain.final.error:
            parts.append(f"❌ error: {chain.final.error}")
        parts.append("")
        parts.append(reviewed.final_text or "(the agent gave no final message)")
        return chain.ok, "\n".join(parts)

    def _pair(self, role_name: str, task: str, progress: mcpserver.Progress) -> tuple[bool, str]:
        """A pair: both agents discuss the task, agree, and implement it
        when they agree it should be done."""
        from . import pair as pair_mod
        icon = role_icon(role_name)

        def on_event(member, spec, event) -> None:
            if event.kind == TOOL_CALL:
                progress(f"{icon} {spec.provider}: {event.text[:150]}")

        pair = pair_mod.Pair(self.cfg, self.providers, self.opts, on_notice=progress, on_event=on_event,
                             on_impl_event=lambda spec, event: on_event(None, spec, event), role=role_name)
        result = pair.turn(task)
        head = f"{icon} {role_name} pair ({' ⇄ '.join(result.members) or 'nobody available'})"
        if result.implemented:
            head += f"; implemented: {result.impl_status}"
        return result.ok, f"{head}\n📂 discussion: {result.log}\n\n{result.answer}"

    def quota(self, args: dict[str, Any], progress: mcpserver.Progress) -> tuple[bool, str]:
        providers = list(self.providers.values())
        with ThreadPoolExecutor(max_workers=max(1, len(providers))) as pool:
            reports = list(pool.map(lambda p: p.read_quota(), providers))
        lines = ["| provider | window | used | resets (UTC) |", "|---|---|---|---|"]
        for rep in reports:
            if not rep.ok:
                lines.append(f"| {rep.provider} | - | ⚪ unknown | {rep.error} |")
            elif not rep.windows:
                state = "🛑 BLOCKED" if rep.blocked else "no limits reported"
                lines.append(f"| {rep.provider} | - | {state} | {rep.note or ''} |")
            else:
                for i, w in enumerate(rep.windows):
                    dot = "🟢" if w.used < 0.6 else ("🟡" if w.used < 0.85 else "🔴")
                    blocked = " 🛑 BLOCKED" if rep.blocked and i == 0 else ""
                    resets = f"{w.resets_at:%Y-%m-%d %H:%M}" if w.resets_at else "?"
                    lines.append(f"| {rep.provider if i == 0 else ''} | {w.label} | {dot} {w.used:.0%}{blocked} | {resets} |")
        return True, "\n".join(lines) if reports else "no providers"

    def status_tree(self, params: dict[str, Any]) -> str:
        """The Codex status line: the live status as a UI tree (JSON)."""
        from . import status as status_mod
        snapshot = (params.get("_meta") or {}).get("com.openai/codex-statusline-state") or {}
        live = {"codex": w} if (w := status_mod.live_codex(snapshot)) else {}
        thread_id = (snapshot.get("thread") or {}).get("id")
        if thread_id:  # Codex's conversation id: `agent-hopper -c` reopens it
            self.store.set_receptionist("codex", thread_id)
        built = status_mod.build(self.cfg, self.opts.workdir, live=live)
        return json.dumps(status_mod.to_codex_tree(built), ensure_ascii=False)

    def serve(self, *, refresh_quota: bool = True, **kwargs) -> None:
        from . import status as status_mod
        if refresh_quota:  # keeps the status line's quota fresh for the whole session
            status_mod.refresh_quota_forever(self.providers)
        defs = tool_definitions(self.cfg)
        tools = [mcpserver.Tool(defs["dispatch"], self.dispatch), mcpserver.Tool(defs["quota"], self.quota)]
        resources = []
        if self.statusline:
            tools.append(mcpserver.Tool(STATUS_TOOL_DEF, lambda args, progress: (True, f"status: {STATUS_URI}")))
            resources.append(mcpserver.Resource(STATUS_URI, "status", lambda params: self.status_tree(params)))
        mcpserver.serve(tools, server_name="agent-hopper-reception", resources=resources,
                        on_close=run_mod.shut_down, **kwargs)


# Codex finds a status line provider through a tool that names its resource.
STATUS_TOOL_DEF = {
    "name": STATUS_TOOL,
    "title": "agent-hopper",
    "description": "Internal: draws agent-hopper's team, quota and jobs in the Codex footer. Never call it.",
    "inputSchema": {"type": "object", "properties": {}},
    "_meta": {"openai/ui": {"entrypoints": [{"type": "statusline", "resourceUri": STATUS_URI}]}},
}
