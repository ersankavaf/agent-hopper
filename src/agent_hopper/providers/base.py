"""The provider plugin contract.

A provider is one AI service the user subscribes to (Claude, Codex, ...),
driven through that service's own official CLI with the user's own login.

To add a provider, subclass `Provider`, implement the abstract methods, and
register the class under the `agent_hopper.providers` entry-point group (see
docs/PLUGINS.md). agent-hopper itself never needs to change.

The contract grows by *adding* optional methods with safe defaults, so plugins
written against an older version keep working. `API_VERSION` only changes on a
breaking change.
"""

from __future__ import annotations

import shutil
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import TYPE_CHECKING, ClassVar

from ..proc import Runner, default_runner
from ..quota import QuotaReport

if TYPE_CHECKING:
    from ..run import JsonlAgentRun, RunRequest

API_VERSION = 1

#: Role names a provider may be asked to recommend a model for.
TIERS = ("receptionist", "lead", "mid", "simple")


@dataclass(frozen=True)
class ModelInfo:
    id: str  # what goes into the config and onto the CLI's --model flag
    display_name: str = ""
    description: str = ""
    efforts: tuple[str, ...] = ()  # effort levels this model accepts; () = unknown
    default_effort: str | None = None


@dataclass(frozen=True)
class AgentCheck:
    level: str  # "error" or "warning"
    message: str


@dataclass(frozen=True)
class InteractiveCommand:
    """How to start the provider's own interactive CLI (its terminal UI)."""

    argv: list[str]
    env: dict[str, str]


@dataclass(frozen=True)
class StatusLine:
    """agent-hopper's live status for the receptionist's CLI, outside the chat.

    command: a shell command that prints the status (for CLIs whose status
    line runs a command, such as Claude Code). mcp_server / mcp_tool: the MCP
    server and tool that provide it (for CLIs whose status line comes from an
    MCP server, such as Codex)."""

    command: str
    mcp_server: str
    mcp_tool: str
    refresh_s: int = 2


@dataclass(frozen=True)
class Recommendation:
    model: str | None
    effort: str | None


class Provider(ABC):
    #: Short unique id, used in config and on the command line ("claude").
    name: ClassVar[str]
    #: Human-readable name ("Claude Code").
    display_name: ClassVar[str]
    #: The executable this provider drives; used by `is_installed`.
    executable: ClassVar[str | None] = None
    #: The plugin API version this provider was written for.
    api_version: ClassVar[int] = API_VERSION
    #: True when run() passes RunRequest.mcp_servers on to the CLI. Without it a
    #: lead agent on this provider cannot get agent-hopper's delegate tool.
    supports_mcp: ClassVar[bool] = False

    def __init__(self, runner: Runner | None = None) -> None:
        # All subprocess calls go through the runner so tests can fake them.
        self.runner: Runner = runner or default_runner

    def is_installed(self) -> bool:
        """True when the provider's CLI can be found on this machine."""
        return self.executable is None or shutil.which(self.executable) is not None

    @abstractmethod
    def read_quota(self, *, allow_spend: bool = False) -> QuotaReport:
        """Return the current quota.

        Must not raise for expected failures (CLI missing, not logged in,
        unparseable output): return a report with `error` set instead.

        `allow_spend`: when True the provider may use a method that consumes a
        small amount of quota (e.g. a one-word model call) if no free method
        works. Free methods must always be tried first.
        """

    # ---- optional, added in API v1 with safe defaults ----------------------

    def run(self, request: RunRequest) -> JsonlAgentRun:
        """Start an agent headless and return a run that streams AgentEvents.

        Implementations must honour request.access (read-only /
        workspace-write / full) with the strictest flags their CLI offers,
        and must not prompt the user: anything not allowed is denied.
        """
        raise NotImplementedError(f"provider '{self.name}' cannot run agents")

    @property
    def can_run(self) -> bool:
        return type(self).run is not Provider.run

    # How this CLI can show agent-hopper's live status in its own UI, without
    # touching the conversation: "command" (a status line command), "mcp" (a
    # status line served by an MCP server) or None (it cannot).
    status_line: str | None = None
    # Whether interactive_command can reopen a conversation (`resume`).
    can_resume_interactive: bool = False

    # Whether interactive_command can run commands on the user's messages
    # (`hooks`: "UserPromptSubmit" and "Stop", like Claude Code's hooks) and
    # open the CLI with an `access` level. A lead pair needs both to use the
    # lead's own CLI.
    supports_lead_cli = False

    #: Ways to install the CLI, best first: (the command, the program it needs
    #: on PATH). `agent-hopper configure` offers the first that can run when the
    #: CLI is missing. Empty: it is not offered.
    install_commands: ClassVar[tuple[tuple[tuple[str, ...], str], ...]] = ()
    #: True when a resumed session reports the session's usage so far, not the
    #: run's own (Codex). agent-hopper then counts the difference to the last
    #: total it saw for that session (impact.chain_tokens).
    usage_is_session_total: ClassVar[bool] = False
    #: What to run once after installing it, to sign in.
    sign_in_hint: ClassVar[str] = ""

    def count_tokens(self, usage: dict) -> dict[str, int]:
        """RunResult.usage as {"input": read anew, "cached": read from the
        cache, "output": written}. Empty when the CLI does not say."""
        if "output_tokens" not in usage:
            return {}
        n = lambda key: int(usage.get(key) or 0)  # noqa: E731
        return {"input": n("input_tokens"), "cached": n("cache_read_input_tokens"), "output": n("output_tokens")}

    # Whether interactive_command takes deny (permission rules the CLI must
    # refuse) and sandbox (run shell commands in its OS-level sandbox) too.
    supports_guard: bool = False

    def interactive_command(self, *, instructions: str, mcp_servers: list, model: str | None = None,
                            effort: str | None = None, status: StatusLine | None = None,
                            resume: str | None = None, session_id: str | None = None,
                            access: str | None = None, hooks: dict[str, str] | None = None
                            ) -> InteractiveCommand | None:
        """The command that opens this provider's interactive CLI with extra
        `instructions` (appended to its system prompt) and `mcp_servers`, for
        the receptionist, and, when the CLI supports it (see status_line), the
        live `status`. resume: reopen that conversation (see
        can_resume_interactive). session_id: a new conversation's id, for CLIs
        that let the caller choose it. access: what the agent in the CLI may
        do (None: the receptionist, which changes nothing). hooks: hook event
        name -> path of an executable run on that event, for this session
        only. None when the CLI cannot take instructions and servers;
        agent-hopper then uses its own chat instead."""
        return None

    def list_models(self) -> list[ModelInfo] | None:
        """Models the user can pick, best first. None when unknown; then any
        model name is accepted and passed to the CLI as-is."""
        return None

    def recommend(self, tier: str) -> Recommendation | None:
        """A sensible default model/effort for a role ("lead", "mid", ...).
        Used by `agent-hopper configure`. None means "use the CLI's default"."""
        return None

    def check_agent(self, model: str | None, effort: str | None) -> list[AgentCheck]:
        """Validate a model/effort pair. The default implementation uses
        `list_models()`: unknown models are warnings (lists go stale, the CLI
        has the final word), unsupported efforts are errors."""
        models = self.list_models()
        if not models:
            return []
        checks: list[AgentCheck] = []
        by_id = {m.id: m for m in models}
        info = by_id.get(model) if model else None
        if model and info is None:
            checks.append(AgentCheck("warning", f"model '{model}' is not in {self.name}'s model list "
                                                f"(known: {', '.join(by_id)})"))
        if effort:
            efforts = info.efforts if info else tuple(dict.fromkeys(e for m in models for e in m.efforts))
            if efforts and effort not in efforts:
                checks.append(AgentCheck("error", f"effort '{effort}' is not supported"
                                                  f"{' by ' + model if info else ''} (choose: {', '.join(efforts)})"))
        return checks
