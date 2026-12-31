"""Claude Code provider.

Quota sources, in order:
1. `claude -p /usage` (free: a local slash command, no model call). Its output
   is human-readable text, parsed here.
2. With allow_spend: a one-word Haiku call with `--output-format stream-json`,
   reading the `rate_limit_event` it emits. Costs a tiny amount of quota.

`parse_rate_limit_event` is public: when agent-hopper itself runs Claude agents
in stream-json mode it can update quota from those events for free.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..quota import FIVE_HOUR, WEEKLY, QuotaReport, QuotaWindow, clamp_fraction, from_epoch
from ..run import (
    ERROR,
    MESSAGE,
    QUOTA,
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

# From `claude --help`: --effort <low, medium, high, xhigh, max>; --model takes
# an alias for the latest model of a family, or a full model name.
EFFORTS = ("low", "medium", "high", "xhigh", "max")
MODELS = [
    ModelInfo("fable", "Fable (latest)", "alias for the latest Fable model", EFFORTS),
    ModelInfo("opus", "Opus (latest)", "alias for the latest Opus model", EFFORTS),
    ModelInfo("sonnet", "Sonnet (latest)", "alias for the latest Sonnet model", EFFORTS),
    ModelInfo("haiku", "Haiku (latest)", "alias for the latest Haiku model; fast and cheap", EFFORTS),
    # Full names pin one model; an alias follows whatever the installed Claude Code maps it to,
    # which can lag behind a new release. Update this list when Anthropic releases models.
    ModelInfo("claude-fable-5-2", "Claude Fable 5.2", "Fable 5.2 by its full name: the most capable", EFFORTS),
    ModelInfo("claude-opus-5-6", "Claude Opus 5.6", "Opus 5.6 by its full name", EFFORTS),
    ModelInfo("claude-sonnet-5-6", "Claude Sonnet 5.6", "Sonnet 5.6 by its full name", EFFORTS),
    ModelInfo("claude-haiku-5-5", "Claude Haiku 5.5", "Haiku 5.5 by its full name", EFFORTS),
]
_RECOMMENDED = {
    "receptionist": Recommendation("haiku", "low"),
    "lead": Recommendation("opus", "high"),
    "mid": Recommendation("sonnet", "medium"),
    "simple": Recommendation("haiku", "low"),
}

_MONTHS = {m: i for i, m in enumerate(
    ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"], start=1)}

# "Current session: 7% used · 55m of 5h · resets Dec 12 at 12:20pm (Europe/London)"
_USAGE_LINE = re.compile(r"^\s*Current (?P<what>session|week)(?:\s*\((?P<scope>[^)]*)\))?\s*:\s*"
                         r"(?P<pct>\d+(?:\.\d+)?)%\s*used(?P<rest>.*)$", re.IGNORECASE)
_RESETS = re.compile(r"resets\s+(?:(?P<mon>[A-Z][a-z]{2})\s+(?P<day>\d{1,2})(?:,?\s+at)?\s+)?"
                     r"(?P<hour>\d{1,2})(?::(?P<min>\d{2}))?\s*(?P<ampm>am|pm)"
                     r"(?:\s*\((?P<tz>[^)]+)\))?", re.IGNORECASE)


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")


def parse_reset(text: str, now: datetime | None = None) -> datetime | None:
    """Parse '... resets Dec 12 at 12:20pm (Europe/London)' into an aware datetime."""
    m = _RESETS.search(text)
    if not m:
        return None
    try:
        tz = ZoneInfo(m["tz"]) if m["tz"] else datetime.now().astimezone().tzinfo
    except (ZoneInfoNotFoundError, ValueError):
        tz = datetime.now().astimezone().tzinfo
    now = (now or datetime.now(UTC)).astimezone(tz)

    hour = int(m["hour"]) % 12 + (12 if m["ampm"].lower() == "pm" else 0)
    minute = int(m["min"] or 0)
    if m["mon"]:
        month = _MONTHS.get(m["mon"].title())
        if month is None:
            return None
        try:
            candidate = now.replace(month=month, day=int(m["day"]), hour=hour, minute=minute,
                                    second=0, microsecond=0)
        except ValueError:  # impossible date such as "Feb 30"
            return None
        if candidate < now - timedelta(days=1):  # e.g. "resets Jan 2" seen in December
            candidate = candidate.replace(year=candidate.year + 1)
    else:  # time only: the next occurrence
        candidate = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if candidate < now:
            candidate += timedelta(days=1)
    return candidate.astimezone(UTC)


def parse_usage_text(text: str, now: datetime | None = None) -> list[QuotaWindow]:
    windows: list[QuotaWindow] = []
    for line in text.splitlines():
        m = _USAGE_LINE.match(line)
        if not m:
            continue
        scope = (m["scope"] or "").strip()
        if m["what"].lower() == "session":
            wid, label, minutes = FIVE_HOUR, "5h session", 300
        elif not scope or scope.lower() == "all models":
            wid, label, minutes = WEEKLY, "weekly", 10080
        else:  # e.g. "Current week (Opus only)"
            wid, label, minutes = f"{WEEKLY}_{_slug(scope)}", f"weekly ({scope})", 10080
        windows.append(QuotaWindow(
            id=wid, label=label, used=clamp_fraction(float(m["pct"]) / 100.0),
            window_minutes=minutes, resets_at=parse_reset(m["rest"], now),
        ))
    return windows


def parse_rate_limit_event(event: dict[str, Any]) -> tuple[list[QuotaWindow], bool] | None:
    """Turn a stream-json `rate_limit_event` into windows + blocked flag."""
    if event.get("type") != "rate_limit_event":
        return None
    info = event.get("rate_limit_info") or {}
    names = {"five_hour": (FIVE_HOUR, "5h session", 300), "seven_day": (WEEKLY, "weekly", 10080)}
    windows: list[QuotaWindow] = []
    blocked = info.get("status") == "rejected"
    for key, win in (info.get("unifiedWindows") or {}).items():
        if win.get("utilization") is None:  # can be missing, see DESIGN.md
            continue
        wid, label, minutes = names.get(key, (key, key.replace("_", " "), None))
        windows.append(QuotaWindow(id=wid, label=label, used=clamp_fraction(win["utilization"]),
                                   window_minutes=minutes, resets_at=from_epoch(win.get("resetsAt"))))
        blocked = blocked or win.get("status") == "rejected"
    return windows, blocked


class ClaudeProvider(Provider):
    name = "claude"
    display_name = "Claude Code"
    executable = "claude"
    supports_mcp = True

    def count_tokens(self, usage: dict) -> dict[str, int]:
        """Claude counts what it wrote to the cache apart from input_tokens."""
        out = super().count_tokens(usage)
        if out:
            out["input"] += int(usage.get("cache_creation_input_tokens") or 0)
        return out

    def list_models(self) -> list[ModelInfo]:
        return list(MODELS)

    def recommend(self, tier: str) -> Recommendation | None:
        return _RECOMMENDED.get(tier)

    def check_agent(self, model: str | None, effort: str | None) -> list[AgentCheck]:
        if model and model.startswith("claude-"):  # full model name, e.g. claude-opus-5-5
            model = None  # accept as-is; still check the effort
        return super().check_agent(model, effort)

    def run(self, request: RunRequest) -> JsonlAgentRun:
        return JsonlAgentRun(self.name, build_run_command(request), parse_stream_line,
                             cwd=request.workdir, timeout=request.timeout, env=run_env(request))

    status_line = "command"
    can_resume_interactive = True

    supports_lead_cli = True
    install_commands = (  # the official installer first, as the Claude Code docs advise; then npm
        (("bash", "-c", "curl -fsSL https://claude.ai/install.sh | bash"), "curl"),
        (("npm", "install", "-g", "@anthropic-ai/claude-code"), "npm"),
    )
    sign_in_hint = "run claude once and sign in with your Claude subscription"
    supports_guard = True

    def interactive_command(self, *, instructions, mcp_servers, model=None, effort=None, status=None,
                            resume=None, session_id=None, access=None, hooks=None, deny=(), sandbox=False):
        from .base import InteractiveCommand
        timeout = max((s.tool_timeout_s for s in mcp_servers), default=0)
        return InteractiveCommand(
            interactive_argv(instructions=instructions, mcp_servers=mcp_servers, model=model, effort=effort,
                             status=status, resume=resume, session_id=session_id, access=access, hooks=hooks,
                             deny=deny, sandbox=sandbox),
            {"MCP_TOOL_TIMEOUT": str(timeout * 1000)} if timeout else {})

    def read_quota(self, *, allow_spend: bool = False) -> QuotaReport:
        if not self.is_installed():
            return QuotaReport(self.name, error="claude CLI not found on PATH")

        report = self._from_usage_command()
        if report.ok and report.windows:
            return report
        if allow_spend:
            probe = self._from_probe_call()
            if probe.ok:
                return probe
        return report

    def _from_usage_command(self) -> QuotaReport:
        res = self.runner(["claude", "-p", "/usage", "--output-format", "json"], timeout=60)
        source = "claude -p /usage"
        if res.returncode != 0:
            return QuotaReport(self.name, source=source,
                               error=(res.stderr or res.stdout).strip()[:300] or f"exit {res.returncode}")
        try:
            text = json.loads(res.stdout).get("result") or ""
        except (json.JSONDecodeError, AttributeError):
            text = res.stdout
        windows = parse_usage_text(text)
        if not windows:
            hint = "not signed in with a subscription?" if "subscription" not in text else "output format changed?"
            return QuotaReport(self.name, source=source, error=f"no usage lines in /usage output ({hint})")
        return QuotaReport(self.name, windows=windows, blocked=any(w.used >= 1.0 for w in windows),
                           source=source)

    def _from_probe_call(self) -> QuotaReport:
        source = "claude -p (haiku probe, stream-json)"
        res = self.runner(["claude", "-p", "Reply with just: ok", "--model", "haiku",
                           "--output-format", "stream-json", "--verbose"], timeout=120)
        latest = None
        for line in res.stdout.splitlines():
            try:
                parsed = parse_rate_limit_event(json.loads(line))
            except (json.JSONDecodeError, ValueError):
                continue
            if parsed and parsed[0]:
                latest = parsed
        if latest is None:
            return QuotaReport(self.name, source=source, error="no rate_limit_event with utilization in output")
        windows, blocked = latest
        return QuotaReport(self.name, windows=windows, blocked=blocked, source=source)


# ------------------------------------------------------------------------- run

# request.access -> Claude Code permission flags. dontAsk denies every tool
# that is not explicitly allowed, so a headless run never waits for a prompt.
# Edit/Write are limited to the working directory by Claude Code itself.
_ACCESS_FLAGS = {
    "read-only": ["--permission-mode", "dontAsk", "--allowedTools", "Read Grep Glob WebSearch WebFetch"],
    "workspace-write": ["--permission-mode", "dontAsk", "--allowedTools",
                        "Read Grep Glob WebSearch WebFetch Edit Write NotebookEdit"],
    # Claude Code's auto mode: a classifier checks every action beyond reading and editing project
    # files. A refused action is denied and the run goes on (RunResult.denied).
    "auto": ["--permission-mode", "auto"],
    "full": ["--permission-mode", "bypassPermissions"],
}
_LIMIT_HINTS = ("usage limit", "limit reached", "rate limit")


def build_run_command(req: RunRequest) -> list[str]:
    args = ["claude", "-p", req.prompt, "--output-format", "stream-json", "--verbose"]
    if req.model:
        args += ["--model", req.model]
    if req.effort:
        args += ["--effort", req.effort]
    if req.resume:
        args += ["--resume", req.resume]
    if req.system_prompt:
        args += ["--append-system-prompt", req.system_prompt]
    if req.max_turns:
        args += ["--max-turns", str(req.max_turns)]
    if settings := session_settings(deny=req.deny, sandbox=req.sandbox):
        args += ["--settings", json.dumps(settings)]
    access = list(_ACCESS_FLAGS[req.access])
    if req.mcp_servers:
        args += ["--mcp-config", mcp_config_json(req.mcp_servers)]
        if "--allowedTools" in access:  # dontAsk would deny the MCP tools otherwise
            i = access.index("--allowedTools") + 1
            access[i] += "".join(f" mcp__{s.name}__{t}" for s in req.mcp_servers for t in s.tools)
    return args + access


def session_settings(*, deny=(), sandbox: bool = False) -> dict[str, Any]:
    """Settings for one session (--settings): rules it must refuse, which hold in
    every permission mode, and the OS-level sandbox for shell commands. Nothing
    is written to the user's own settings."""
    settings: dict[str, Any] = {}
    if deny:
        settings["permissions"] = {"deny": list(deny)}
    if sandbox:
        # Strict: a command the sandbox stops is not retried outside it.
        settings["sandbox"] = {"enabled": True, "allowUnsandboxedCommands": False}
    return settings


def mcp_config_json(servers) -> str:
    return json.dumps({"mcpServers": {s.name: {"command": s.command, "args": list(s.args), "env": dict(s.env)}
                                      for s in servers}})


# access -> flags for the interactive CLI (a lead working with the user).
_INTERACTIVE_ACCESS = {
    "read-only": ["--disallowedTools", "Edit Write NotebookEdit Bash"],
    "workspace-write": ["--permission-mode", "acceptEdits"],
    "auto": ["--permission-mode", "auto"],
    "full": ["--dangerously-skip-permissions"],
}


def interactive_argv(*, instructions: str, mcp_servers, model: str | None, effort: str | None,
                     status=None, resume: str | None = None, session_id: str | None = None,
                     access: str | None = None, hooks: dict[str, str] | None = None, deny=(),
                     sandbox: bool = False) -> list[str]:
    args = ["claude"]
    if resume:
        args += ["--resume", resume]
    elif session_id:
        args += ["--session-id", session_id]
    # For this session only; the user's own settings files stay as they are.
    settings: dict[str, Any] = session_settings(deny=deny, sandbox=sandbox)
    if status is not None:
        settings["statusLine"] = {"type": "command", "command": status.command, "refreshInterval": status.refresh_s}
    if hooks:
        settings["hooks"] = {event: [{"hooks": [{"type": "command", "command": command}]}]
                             for event, command in hooks.items()}
    if settings:
        args += ["--settings", json.dumps(settings)]
    if model:
        args += ["--model", model]
    if effort:
        args += ["--effort", effort]
    args += ["--append-system-prompt", instructions]
    if mcp_servers:
        args += ["--mcp-config", mcp_config_json(mcp_servers),
                 "--allowedTools", " ".join(f"mcp__{s.name}__{t}" for s in mcp_servers for t in s.tools)]
    if access is not None:  # a lead: works in the project
        return args + _INTERACTIVE_ACCESS[access]
    # The receptionist talks and dispatches; it does not change the project itself.
    return args + ["--disallowedTools", "Edit Write NotebookEdit Bash"]


def run_env(req: RunRequest) -> dict[str, str] | None:
    """Claude Code reads the MCP tool timeout (milliseconds) from the environment."""
    if not req.mcp_servers:
        return None
    return {"MCP_TOOL_TIMEOUT": str(max(s.tool_timeout_s for s in req.mcp_servers) * 1000)}


def _describe_tool(name: str, tool_input: dict[str, Any]) -> str:
    if isinstance(tool_input.get("role"), str):  # agent-hopper's delegate / dispatch tools
        task = " ".join(str(tool_input.get("task", "")).split())
        return f"{name} → {tool_input['role']}" + (f": {task[:100]}" + ("…" if len(task) > 100 else "") if task else "")
    for key in ("command", "file_path", "path", "pattern", "url", "query"):
        if key in tool_input:
            return f"{name} {tool_input[key]}"
    return name


def parse_stream_line(event: dict[str, Any], state: RunState) -> list[AgentEvent]:
    res, kind, out = state.result, event.get("type"), []
    if kind == "system" and event.get("subtype") == "init":
        res.session_id = event.get("session_id")
        out.append(AgentEvent(SESSION, data={"session_id": res.session_id, "model": event.get("model")}, raw=event))
    elif kind == "assistant":
        for block in event.get("message", {}).get("content", []):
            if block.get("type") == "text" and block.get("text", "").strip():
                out.append(AgentEvent(MESSAGE, block["text"], raw=event))
            elif block.get("type") == "tool_use":
                inp = block.get("input") or {}
                out.append(AgentEvent(TOOL_CALL, _describe_tool(block.get("name", "?"), inp),
                                      {"name": block.get("name"), "input": inp, "id": block.get("id")}, raw=event))
    elif kind == "user":
        for block in event.get("message", {}).get("content", []):
            if isinstance(block, dict) and block.get("type") == "tool_result":
                content = block.get("content")
                if isinstance(content, list):
                    content = "\n".join(c.get("text", "") for c in content if isinstance(c, dict))
                out.append(AgentEvent(TOOL_RESULT, shorten(str(content or "")),
                                      {"id": block.get("tool_use_id"), "ok": not block.get("is_error")}, raw=event))
    elif kind == "rate_limit_event":
        parsed = parse_rate_limit_event(event)
        if parsed and parsed[0]:
            report = QuotaReport("claude", windows=parsed[0], blocked=parsed[1], source="stream-json rate_limit_event")
            state.saw_quota(report)
            out.append(AgentEvent(QUOTA, data={"report": report}, raw=event))
        elif parsed and parsed[1]:
            res.quota_exhausted = True
    elif kind == "result":
        state.finished = True
        res.final_text = event.get("result") or ""
        res.session_id = event.get("session_id") or res.session_id
        res.usage = {**(event.get("usage") or {}), "num_turns": event.get("num_turns"),
                     "total_cost_usd": event.get("total_cost_usd")}
        res.ok = not event.get("is_error") and event.get("subtype") == "success"
        res.denied = [_describe_tool(str(d.get("tool_name") or "?"), d.get("tool_input") or {})
                      for d in event.get("permission_denials") or [] if isinstance(d, dict)]
        if event.get("subtype") == "error_max_turns":
            res.error = ("stopped at the turn limit (max_turns in the setup file); the work may be unfinished"
                         + (f": {res.final_text}" if res.final_text else ""))
        elif not res.ok:
            res.error = res.final_text or event.get("subtype") or "claude reported an error"
            if any(h in res.error.lower() for h in _LIMIT_HINTS):
                res.quota_exhausted = True
        if not res.ok:
            out.append(AgentEvent(ERROR, res.error, raw=event))
    return out

