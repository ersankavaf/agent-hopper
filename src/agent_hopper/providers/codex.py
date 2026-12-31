"""OpenAI Codex CLI provider.

Quota sources, in order (both free, neither calls a model):
1. `codex app-server` JSON-RPC: `account/rateLimits/read` returns live values.
2. The newest non-null `rate_limits` snapshot in Codex's own session logs
   (~/.codex/sessions/**/rollout-*.jsonl). May be stale; used only as fallback.

Note: `codex exec --json` does not print quota on stdout; when the limit is hit
it prints an error event instead (see `is_usage_limit_error`).
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .. import __version__
from ..proc import JsonRpcError, JsonRpcStdioClient
from ..quota import FIVE_HOUR, WEEKLY, QuotaReport, QuotaWindow, clamp_fraction, from_epoch
from ..run import (
    ERROR,
    MESSAGE,
    OTHER,
    SESSION,
    TOOL_CALL,
    TOOL_RESULT,
    AgentEvent,
    JsonlAgentRun,
    RunRequest,
    RunState,
    shorten,
)
from .base import AgentCheck, ModelInfo, Provider, Recommendation

_KNOWN_WINDOWS = {300: (FIVE_HOUR, "5h"), 10080: (WEEKLY, "weekly")}


def _window(raw: dict[str, Any] | None, *, minutes_key: str, used_key: str, reset_key: str) -> QuotaWindow | None:
    if not raw or raw.get(used_key) is None:
        return None
    minutes = raw.get(minutes_key)
    wid, label = _KNOWN_WINDOWS.get(minutes, (f"window_{minutes}m", f"{minutes}m"))
    return QuotaWindow(id=wid, label=label, used=clamp_fraction(float(raw[used_key]) / 100.0),
                       window_minutes=minutes, resets_at=from_epoch(raw.get(reset_key)))


def parse_app_server_limits(result: dict[str, Any]) -> tuple[list[QuotaWindow], bool]:
    """Parse the result of `account/rateLimits/read` (camelCase fields)."""
    limits = result.get("rateLimits") or {}
    windows = [w for w in (
        _window(limits.get(k), minutes_key="windowDurationMins", used_key="usedPercent", reset_key="resetsAt")
        for k in ("primary", "secondary")) if w]
    blocked = (result.get("ordinaryUsageAllowed") is False
               or limits.get("rateLimitReachedType") is not None
               or any(w.used >= 1.0 for w in windows))
    return windows, blocked


def parse_rollout_limits(rate_limits: dict[str, Any]) -> tuple[list[QuotaWindow], bool]:
    """Parse a `payload.rate_limits` snapshot from a session log (snake_case fields)."""
    windows = [w for w in (
        _window(rate_limits.get(k), minutes_key="window_minutes", used_key="used_percent", reset_key="resets_at")
        for k in ("primary", "secondary")) if w]
    blocked = rate_limits.get("rate_limit_reached_type") is not None or any(w.used >= 1.0 for w in windows)
    return windows, blocked


def is_usage_limit_error(event: dict[str, Any]) -> bool:
    """True for the `codex exec --json` error event emitted when quota is exhausted."""
    return event.get("type") == "error" and "usage limit" in str(event.get("message", "")).lower()


def parse_models(data: dict[str, Any], *, include_hidden: bool = False) -> list[ModelInfo]:
    """Parse `codex debug models` JSON, best (lowest priority number) first."""
    raw = [m for m in data.get("models", []) if include_hidden or m.get("visibility") == "list"]
    raw.sort(key=lambda m: m.get("priority", 1_000))
    models = []
    for m in raw:
        levels = tuple(lv.get("effort") if isinstance(lv, dict) else lv
                       for lv in m.get("supported_reasoning_levels") or [])
        models.append(ModelInfo(id=m["slug"], display_name=m.get("display_name") or m["slug"],
                                description=m.get("description") or "", efforts=tuple(l for l in levels if l),
                                default_effort=m.get("default_reasoning_level")))
    return models


def _recommend(models: list[ModelInfo], tier: str) -> Recommendation | None:
    if not models:
        return None
    # Codex names model families; pick the newest of the family that fits the tier.
    family = {"lead": None, "mid": "sol", "simple": "luna", "receptionist": "luna"}.get(tier)
    effort = {"lead": "high", "mid": "medium", "simple": "low", "receptionist": "low"}.get(tier)
    if tier not in ("lead", "mid", "simple", "receptionist"):
        return None
    pick = models[0] if family is None else next((m for m in models if family in m.id), models[0])
    if effort not in pick.efforts and pick.efforts:
        effort = pick.default_effort
    return Recommendation(pick.id, effort)


# request.access -> Codex sandbox. `codex exec` never prompts for approval;
# commands the sandbox does not allow simply fail.
# "auto" has no own mode here: Codex's sandbox already decides what a command may reach.
_SANDBOX = {"read-only": "read-only", "workspace-write": "workspace-write", "auto": "workspace-write",
            "full": "danger-full-access"}


def _toml_str(text: str) -> str:
    return json.dumps(text)  # a JSON string is a valid TOML basic string


def mcp_flags(servers) -> list[str]:
    args: list[str] = []
    for server in servers:
        key = f"mcp_servers.{server.name}"
        args += ["-c", f"{key}.command={_toml_str(server.command)}",
                 "-c", f"{key}.args=[{', '.join(_toml_str(a) for a in server.args)}]",
                 "-c", f"{key}.tool_timeout_sec={server.tool_timeout_s}",
                 "-c", f"{key}.startup_timeout_sec=30",
                 # Codex asks before every MCP tool call, and `codex exec` rejects what it cannot
                 # ask; these servers are agent-hopper's own, given for this run only.
                 "-c", f'{key}.default_tools_approval_mode="approve"']
        if server.env:
            pairs = ", ".join(f"{k} = {_toml_str(v)}" for k, v in server.env)
            args += ["-c", f"{key}.env={{ {pairs} }}"]
    return args


# access -> flags for the interactive CLI (a lead working with the user).
_INTERACTIVE_ACCESS = {
    "read-only": ["--sandbox", "read-only"],
    "workspace-write": ["--sandbox", "workspace-write"],
    "auto": ["--sandbox", "workspace-write", "--ask-for-approval", "on-request"],  # it asks the user to go further
    "full": ["--sandbox", "danger-full-access", "--ask-for-approval", "never"],
}


def interactive_argv(*, instructions: str, mcp_servers, model: str | None, effort: str | None,
                     status=None, resume: str | None = None, access: str | None = None,
                     hooks: dict[str, str] | None = None) -> list[str]:
    args = ["codex", "resume"] if resume else ["codex"]
    if status is not None:
        # Codex's custom status line (experimental): the footer is drawn from an MCP
        # server's resource. Both settings apply to this session only.
        args += ["-c", "features.tui_extensions_statusline=true",
                 "-c", f"tui.status_line_provider={{ server = {_toml_str(status.mcp_server)}, "
                       f"tool = {_toml_str(status.mcp_tool)} }}"]
    if model:
        args += ["--model", model]
    if effort:
        args += ["-c", f'model_reasoning_effort="{effort}"']
    args += ["-c", f"developer_instructions={_toml_str(instructions)}", *mcp_flags(mcp_servers)]
    if hooks:
        # Hooks for this session only. Codex runs hooks from config only once the user
        # has trusted them; these are agent-hopper's own, so trust is skipped for this run.
        for event, command in hooks.items():
            args += ["-c", f"hooks.{event}=[{{ hooks = [{{ type = \"command\", command = {_toml_str(command)} }}] }}]"]
        args += ["--dangerously-bypass-hook-trust"]
    # The receptionist talks and dispatches; its sandbox keeps it from changing the project.
    args += _INTERACTIVE_ACCESS[access] if access is not None else ["--sandbox", "read-only"]
    if resume:  # `codex resume [OPTIONS] <id>`; "--last" picks this folder's latest
        args += ["--last"] if resume == "last" else [resume]
    return args


def build_run_command(req: RunRequest) -> list[str]:
    args = ["codex", "exec", "--json", "--skip-git-repo-check", "--cd", str(req.workdir),
            "--sandbox", _SANDBOX[req.access]]
    if req.model:
        args += ["--model", req.model]
    if req.effort:
        args += ["-c", f'model_reasoning_effort="{req.effort}"']
    args += mcp_flags(req.mcp_servers)
    prompt = req.prompt
    if req.system_prompt:  # codex exec has no system-prompt flag
        prompt = f"<instructions>\n{req.system_prompt}\n</instructions>\n\n{prompt}"
    if prompt.startswith("-"):  # would be read as a flag ("-" alone means stdin)
        prompt = " " + prompt
    if req.resume:
        args += ["resume", req.resume]  # global flags must come before `resume`
    return args + [prompt]


def parse_exec_line(event: dict[str, Any], state: RunState) -> list[AgentEvent]:
    res, kind, out = state.result, event.get("type"), []
    item = event.get("item") or {}
    itype = item.get("type")
    if kind == "thread.started":
        res.session_id = event.get("thread_id")
        out.append(AgentEvent(SESSION, data={"session_id": res.session_id}, raw=event))
    elif kind == "item.started":
        if itype == "command_execution":
            out.append(AgentEvent(TOOL_CALL, f"shell {item.get('command', '')}",
                                  {"name": "shell", "input": {"command": item.get("command")}, "id": item.get("id")},
                                  raw=event))
        elif itype == "mcp_tool_call":
            name = f"{item.get('server', '?')}.{item.get('tool', '?')}"
            args = item.get("arguments") if isinstance(item.get("arguments"), dict) else {}
            from .claude import _describe_tool
            out.append(AgentEvent(TOOL_CALL, _describe_tool(name, args), {"name": name, "input": args,
                                                                         "id": item.get("id")}, raw=event))
        elif itype == "web_search":
            out.append(AgentEvent(TOOL_CALL, f"web_search {item.get('query', '')}",
                                  {"name": "web_search", "input": {"query": item.get("query")}}, raw=event))
    elif kind == "item.completed":
        if itype == "agent_message":
            res.final_text = item.get("text") or ""
            out.append(AgentEvent(MESSAGE, res.final_text, raw=event))
        elif itype == "command_execution":
            code = item.get("exit_code")
            out.append(AgentEvent(TOOL_RESULT, shorten(item.get("aggregated_output") or ""),
                                  {"id": item.get("id"), "ok": code == 0, "exit_code": code}, raw=event))
        elif itype == "file_change":
            changes = item.get("changes") or []
            text = ", ".join(f"{c.get('kind', 'change')} {c.get('path', '?')}" for c in changes)
            out.append(AgentEvent(TOOL_RESULT, text, {"id": item.get("id"), "name": "file_change",
                                                      "ok": item.get("status") != "failed", "changes": changes},
                                  raw=event))
        elif itype == "mcp_tool_call":
            out.append(AgentEvent(TOOL_RESULT, shorten(json.dumps(item.get("result"))[:2000]),
                                  {"id": item.get("id"), "ok": item.get("status") != "failed"}, raw=event))
        elif itype == "error":
            out.append(AgentEvent(OTHER, item.get("message", ""), {"warning": True}, raw=event))
    elif kind == "turn.completed":
        state.finished = True
        res.ok = res.error is None
        res.usage = event.get("usage") or {}
    elif kind in ("turn.failed", "error"):
        message = (event.get("error") or {}).get("message") if kind == "turn.failed" else event.get("message")
        message = message or kind
        if is_usage_limit_error({"type": "error", "message": message}):
            res.quota_exhausted = True
        if kind == "turn.failed":
            state.finished = True
        res.ok = False
        if message != res.error:  # Codex repeats the error in turn.failed
            out.append(AgentEvent(ERROR, message, raw=event))
        res.error = res.error or message
    return out


def _codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


class CodexProvider(Provider):
    name = "codex"
    display_name = "OpenAI Codex CLI"
    executable = "codex"
    supports_mcp = True

    def __init__(self, runner=None, *, rpc_factory: Callable[[], Any] | None = None,
                 codex_home: Path | None = None) -> None:
        super().__init__(runner)
        self._rpc_factory = rpc_factory or (lambda: JsonRpcStdioClient(["codex", "app-server"]))
        self._codex_home = codex_home
        self._models: list[ModelInfo] | None = None
        self._all_models: list[ModelInfo] | None = None

    def count_tokens(self, usage: dict) -> dict[str, int]:
        """Codex counts what it read from the cache inside input_tokens."""
        if "output_tokens" not in usage:
            return {}
        n = lambda key: int(usage.get(key) or 0)  # noqa: E731
        cached = n("cached_input_tokens")
        return {"input": max(0, n("input_tokens") - cached), "cached": cached, "output": n("output_tokens")}

    def _load_models(self) -> None:
        if self._models is not None:
            return
        self._models, self._all_models = [], []
        if not self.is_installed():
            return
        res = self.runner(["codex", "debug", "models"], timeout=30)
        try:
            data = json.loads(res.stdout)
        except json.JSONDecodeError:
            return
        self._models = parse_models(data)
        self._all_models = parse_models(data, include_hidden=True)

    def list_models(self) -> list[ModelInfo] | None:
        self._load_models()
        return self._models or None

    def recommend(self, tier: str) -> Recommendation | None:
        return _recommend(self.list_models() or [], tier)

    def check_agent(self, model, effort):
        self._load_models()
        visible = {m.id for m in self._models or []}
        hidden = next((m for m in self._all_models or [] if m.id == model), None)
        if model and model not in visible and hidden:
            # A real model that is just not shown in Codex's picker: accept it.
            if effort and hidden.efforts and effort not in hidden.efforts:
                return [AgentCheck("error", f"effort '{effort}' is not supported by {model} "
                                            f"(choose: {', '.join(hidden.efforts)})")]
            return []
        return super().check_agent(model, effort)

    def run(self, request: RunRequest) -> JsonlAgentRun:
        return JsonlAgentRun(self.name, build_run_command(request), parse_exec_line,
                             cwd=request.workdir, timeout=request.timeout)

    status_line = "mcp"
    can_resume_interactive = True

    supports_lead_cli = True
    install_commands = (
        (("brew", "install", "--cask", "codex"), "brew"),
        (("npm", "install", "-g", "@openai/codex"), "npm"),
    )
    usage_is_session_total = True  # turn.completed in `codex exec resume` gives the session's totals
    sign_in_hint = "run codex login and sign in with your ChatGPT subscription"

    def interactive_command(self, *, instructions, mcp_servers, model=None, effort=None, status=None,
                            resume=None, session_id=None, access=None, hooks=None):
        from .base import InteractiveCommand
        return InteractiveCommand(interactive_argv(instructions=instructions, mcp_servers=mcp_servers,
                                                   model=model, effort=effort, status=status, resume=resume,
                                                   access=access, hooks=hooks), {})

    def read_quota(self, *, allow_spend: bool = False) -> QuotaReport:
        if not self.is_installed():
            return QuotaReport(self.name, error="codex CLI not found on PATH")
        report = self._from_app_server()
        if report.ok and report.windows:
            return report
        fallback = self._from_session_logs()
        if fallback.ok:
            fallback.error = None
            fallback.source += f" (app-server failed: {report.error})"
            return fallback
        return report

    def _from_app_server(self) -> QuotaReport:
        source = "codex app-server account/rateLimits/read"
        try:
            with self._rpc_factory() as rpc:
                rpc.request("initialize", {"clientInfo": {"name": "agent-hopper", "version": __version__}})
                rpc.notify("initialized")
                result = rpc.request("account/rateLimits/read")
        except (JsonRpcError, OSError) as exc:
            return QuotaReport(self.name, source=source, error=str(exc)[:300])
        windows, blocked = parse_app_server_limits(result or {})
        if not windows:
            return QuotaReport(self.name, source=source, blocked=blocked,
                               error="no rate-limit windows in response (signed in with ChatGPT?)")
        return QuotaReport(self.name, windows=windows, blocked=blocked, source=source)

    def _from_session_logs(self, max_files: int = 20) -> QuotaReport:
        root = (self._codex_home or _codex_home()) / "sessions"
        source = f"session logs ({root})"
        files = sorted(root.glob("*/*/*/rollout-*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
        for path in files[:max_files]:
            snapshot = None
            try:
                with path.open(encoding="utf-8") as fh:
                    for line in fh:
                        if '"rate_limits"' not in line:
                            continue
                        try:
                            rl = json.loads(line).get("payload", {}).get("rate_limits")
                        except json.JSONDecodeError:
                            continue
                        if rl and (rl.get("primary") or rl.get("secondary")):
                            snapshot = rl
            except OSError:
                continue
            if snapshot:
                windows, blocked = parse_rollout_limits(snapshot)
                # A window whose reset time has passed says nothing about now.
                now = datetime.now(UTC)
                fresh = [w for w in windows if w.resets_at is None or w.resets_at > now]
                if not fresh:
                    return QuotaReport(self.name, source=source,
                                       error="newest session-log snapshot has expired")
                return QuotaReport(self.name, windows=fresh,
                                   blocked=blocked and len(fresh) == len(windows),
                                   source=f"{source}, possibly stale: {path.name}")
        return QuotaReport(self.name, source=source, error="no rate-limit snapshot in recent session logs")
