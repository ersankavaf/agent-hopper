"""What agent-hopper remembers between sessions, per project.

.agent-hopper/session.json holds the session ids needed to pick up exactly
where the last `agent-hopper` session stopped:

    receptionist   the receptionist CLI's own conversation (Claude Code,
                   Codex): reopened with `agent-hopper -c`
    roles.<role>   the last session of each role (lead, mid, simple) and
                   which of its agents made it (the primary or a fallback):
                   a dispatch with continue resumes it
    subtasks.<role>  the last session of each role the lead delegated to:
                   a delegate call with continue resumes it

A role's session is written as soon as its agent reports it, not only when
the job ends, so a job cut off by closing agent-hopper can be continued.
Several processes write the file (the receptionist's MCP server, the lead's
delegate server), so every change happens under a file lock.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from .config import AgentSpec, RoleConfig

STATE_FILE = Path(".agent-hopper") / "session.json"


class SessionStore:
    def __init__(self, workdir: Path) -> None:
        self.path = Path(workdir) / STATE_FILE

    # ------------------------------------------------------------------ io

    def load(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    @contextlib.contextmanager
    def _edit(self) -> Iterator[dict[str, Any]]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path.with_name(".session.lock"), "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                data = self.load()
                yield data
                tmp = self.path.with_name(f".session.{os.getpid()}.tmp")
                tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
                os.replace(tmp, self.path)
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    # -------------------------------------------------------- receptionist

    def receptionist(self) -> dict[str, Any] | None:
        entry = self.load().get("receptionist")
        return entry if isinstance(entry, dict) and entry.get("session_id") else None

    def set_receptionist(self, provider: str, session_id: str) -> None:
        current = self.receptionist()
        if current and current.get("provider") == provider and current.get("session_id") == session_id:
            return  # the status line reports it every few seconds; write only changes
        with self._edit() as data:
            data["receptionist"] = {"provider": provider, "session_id": session_id, "updated": time.time()}

    # ----------------------------------------------------------------- chat

    def chat(self) -> dict[str, Any] | None:
        entry = self.load().get("chat")
        return entry if isinstance(entry, dict) else None

    def set_chat(self, state: dict[str, Any]) -> None:
        with self._edit() as data:
            data["chat"] = {**state, "updated": time.time()}

    # --------------------------------------------------------------- agents

    def agent(self, kind: str, role: str) -> dict[str, Any] | None:
        """kind: "roles" or "subtasks"."""
        entry = (self.load().get(kind) or {}).get(role)
        return entry if isinstance(entry, dict) and entry.get("session_id") else None

    def set_agent(self, kind: str, role: str, *, provider: str, agent: str, session_id: str | None,
                  task: str | None = None) -> None:
        with self._edit() as data:
            group = data.setdefault(kind, {})
            if session_id is None:
                group.pop(role, None)
                return
            old = group.get(role) or {}
            if old.get("session_id") == session_id and not task:
                return
            group[role] = {"provider": provider, "agent": agent, "session_id": session_id,
                           "task": (task or old.get("task") or "")[:300], "updated": time.time()}

    def resume_for(self, kind: str, role: RoleConfig) -> Resume | None:
        """The session to resume for `role` and the agent of the role that made
        it (a session only continues on the CLI that made it)."""
        entry = self.agent(kind, role.name)
        spec = role_agent(role, entry.get("agent")) if entry else None
        return (spec, entry["session_id"]) if spec else None


Resume = tuple[AgentSpec, str]  # (the agent that made the session, session id)


def role_agent(role: RoleConfig, described: str | None) -> AgentSpec | None:
    """The role's agent (primary or a fallback) whose describe() is `described`."""
    for spec in [role.primary, *role.fallbacks]:
        if spec.describe() == described:
            return spec
    return None


# ------------------------------------------------------- cut-off jobs

CUT_OFF_STATES = ("interrupted", "stopped")
RESUME_NOTE = ("agent-hopper was closed while you were working on this task, and your session has now been "
               "resumed. Check what is already done, do not redo finished steps, then continue and finish.\n\n"
               "The task, as given again:\n\n")


def _same_task(a: str, b: str) -> bool:
    import difflib
    a, b = " ".join(a.split()).lower(), " ".join(b.split()).lower()
    return a == b or difflib.SequenceMatcher(None, a, b).ratio() >= 0.8


def cut_off_session(workdir: Path, role: RoleConfig, task: str, *, subtask: bool) -> Resume | None:
    """The session of `role`'s last job if that job was cut off (agent-hopper
    was closed) and `task` is that same job sent again: then the agent
    resumes its own session instead of starting over, even if the caller did
    not ask to continue."""
    from .status import JobBoard
    for job in JobBoard(workdir).jobs():
        if job.get("role") != role.name or bool(job.get("parent")) != subtask:
            continue
        if job.get("state") not in CUT_OFF_STATES or not job.get("session_id"):
            return None
        spec = role_agent(role, job.get("session_agent") or job.get("agent"))
        if spec is None or not _same_task(job.get("task", ""), task[:200]):
            return None
        return spec, job["session_id"]
    return None
