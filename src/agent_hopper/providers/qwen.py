"""Qwen Code provider (Alibaba's `qwen` CLI, npm @qwen-code/qwen-code).

Sign-in happens inside `qwen` itself (`/auth`): a Qwen account with a
chat.qwen.ai Plus/Pro subscription, or an Alibaba Cloud Coding Plan. The free
Qwen OAuth tier ended on 2026-04-15.

Headless runs use `qwen "<prompt>" --output-format stream-json`, whose events
follow the same shape as Claude Code's stream-json (system/assistant/user/
result), so the Claude parser is reused. Differences handled here:
- errors come in `result.error.message` instead of `result.result`
- tool names are Qwen's own (read_file, write_file, edit, run_shell_command, ...)
- there is no effort flag, and no command that reports remaining quota, so
  handover for Qwen relies on the quota error at the end of a run
- `--model` only accepts models configured in ~/.qwen/settings.json; any other
  name is silently replaced by the default, so the model list is read from there

Checked against qwen 0.29.10.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from ..quota import QuotaReport
from ..run import MESSAGE, TOOL_CALL, AgentEvent, JsonlAgentRun, RunRequest, RunState
from . import claude
from .base import AgentCheck, ModelInfo, Provider, Recommendation

READ_TOOLS = ("read_file", "read_many_files", "glob", "grep_search", "list_directory")
WRITE_TOOLS = ("write_file", "edit", "replace", "notebook_edit")

# request.access -> Qwen approval flags. In headless mode a tool that needs
# approval and is not allowed is refused, so a run never waits for a person.
_ACCESS = {
    "read-only": ("default", READ_TOOLS),
    "workspace-write": ("auto-edit", READ_TOOLS),  # auto-edit approves file edits, not shell
    "auto": ("auto-edit", READ_TOOLS),  # no auto mode: as workspace-write
    "full": ("yolo", ()),
}
_LIMIT_HINTS = ("quota", "rate limit", "429", "usage limit", "limit exceeded", "insufficient balance",
                "free tier")

# Used only for a Qwen account sign-in, whose models are not listed in settings.json.
MODELS = [
    ModelInfo("qwen4-max", "Qwen4-Max", "Alibaba's flagship (Nov 2026), 1M context"),
    ModelInfo("qwen3.8-max", "Qwen3.8-Max", "previous flagship"),
    ModelInfo("qwen3.8-flash", "Qwen3.8-Flash", "fast and cheap"),
    ModelInfo("coder-model", "Qwen account default", "the model behind a Qwen account sign-in"),
]
_RECOMMENDED = {
    "lead": Recommendation("qwen4-max", None),
    "mid": Recommendation("qwen3.8-max", None),
    "simple": Recommendation("qwen3.8-flash", None),
    "receptionist": Recommendation("qwen3.8-flash", None),
}


def _qwen_home() -> Path:
    return Path(os.environ.get("QWEN_HOME") or Path.home() / ".qwen")


def read_settings(home: Path | None = None) -> dict[str, Any]:
    try:
        return json.loads(((home or _qwen_home()) / "settings.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def configured_models(settings: dict[str, Any]) -> tuple[list[ModelInfo], str | None]:
    """The models the user's own Qwen Code setup can use, and its default.

    Qwen Code only accepts --model values from its configured providers; any
    other name is silently ignored and the default model is used instead.
    """
    default = (settings.get("model") or {}).get("name") or None
    models: dict[str, ModelInfo] = {}
    for provider, entries in (settings.get("modelProviders") or {}).items():
        for entry in entries if isinstance(entries, list) else []:
            if isinstance(entry, dict) and entry.get("id"):
                models[entry["id"]] = ModelInfo(entry["id"], entry.get("name") or entry["id"],
                                                f"configured {provider} provider")
    if default and default not in models:
        models[default] = ModelInfo(default, default, "default model in settings.json")
    ordered = sorted(models.values(), key=lambda m: m.id != default)  # default first
    return ordered, default


def mcp_config_json(servers) -> str:
    return json.dumps({"mcpServers": {s.name: {"command": s.command, "args": list(s.args), "env": dict(s.env),
                                               "timeout": s.tool_timeout_s * 1000, "trust": True}
                                      for s in servers}})


def interactive_argv(*, instructions: str, mcp_servers, model: str | None) -> list[str]:
    args = ["qwen", "--append-system-prompt", instructions]
    if model:
        args += ["--model", model]
    if mcp_servers:
        args += ["--mcp-config", mcp_config_json(mcp_servers)]
    args += ["--approval-mode", "default"]
    for s in mcp_servers:
        for t in s.tools:
            args += ["--allowed-tools", f"mcp__{s.name}__{t}"]
    return args


def build_run_command(req: RunRequest) -> list[str]:
    prompt = (" " + req.prompt) if req.prompt.startswith("-") else req.prompt
    # The prompt goes first: --allowed-tools takes a list and would swallow it.
    args = ["qwen", prompt, "--output-format", "stream-json"]
    if req.model:
        args += ["--model", req.model]
    if req.resume:
        args += ["--resume", req.resume]
    if req.system_prompt:
        args += ["--append-system-prompt", req.system_prompt]
    mode, allowed = _ACCESS[req.access]
    allowed = list(allowed)
    if req.mcp_servers:
        args += ["--mcp-config", mcp_config_json(req.mcp_servers)]
        allowed += [f"mcp__{s.name}__{t}" for s in req.mcp_servers for t in s.tools]
    args += ["--approval-mode", mode]
    for tool in allowed:
        args += ["--allowed-tools", tool]
    return args


def parse_stream_line(event: dict[str, Any], state: RunState) -> list[AgentEvent]:
    if event.get("type") == "result" and event.get("is_error"):
        message = (event.get("error") or {}).get("message")
        if message and not event.get("result"):
            event = {**event, "result": message}
    out = claude.parse_stream_line(event, state)
    # Qwen also prints API errors as an assistant message; the result event reports them.
    out = [e for e in out if not (e.kind == MESSAGE and e.text.lstrip().startswith("[API Error"))]
    out = [_unwrap_bridge(e) for e in out]
    res = state.result
    if res.error and not res.quota_exhausted and any(h in res.error.lower() for h in _LIMIT_HINTS):
        res.quota_exhausted = True
    return out


def _unwrap_bridge(event: AgentEvent) -> AgentEvent:
    """Qwen calls deferred tools (MCP tools among them) through a bridge tool,
    `tool_call {name, arguments}`. Show and track the real tool instead."""
    if event.kind != TOOL_CALL or event.data.get("name") != "tool_call":
        return event
    inp = event.data.get("input") or {}
    inner, args = inp.get("name"), inp.get("arguments")
    if not isinstance(inner, str) or not inner:
        return event
    args = args if isinstance(args, dict) else {}
    return AgentEvent(TOOL_CALL, claude._describe_tool(inner, args),
                      {**event.data, "name": inner, "input": args, "via": "tool_call"}, raw=event.raw)


class QwenProvider(Provider):
    name = "qwen"
    display_name = "Qwen Code"
    executable = "qwen"
    supports_mcp = True

    def read_quota(self, *, allow_spend: bool = False) -> QuotaReport:
        if not self.is_installed():
            return QuotaReport(self.name, error="qwen CLI not found on PATH")
        # Qwen Code has no command that prints remaining quota. Handover still
        # works: a run that hits the limit is flagged quota_exhausted.
        return QuotaReport(self.name, source="none", error="Qwen Code does not report remaining quota")

    def __init__(self, runner=None, *, home: Path | None = None) -> None:
        super().__init__(runner)
        self._home = home

    def _setup(self) -> tuple[list[ModelInfo], str | None, str | None]:
        settings = read_settings(self._home)
        auth = ((settings.get("security") or {}).get("auth") or {}).get("selectedType")
        models, default = configured_models(settings)
        return models, default, auth

    def list_models(self) -> list[ModelInfo]:
        models, _, _ = self._setup()
        return models or list(MODELS)

    def recommend(self, tier: str) -> Recommendation | None:
        models, default, _ = self._setup()
        if models:  # a custom provider setup: its default is the only safe pick
            return Recommendation(default or models[0].id, None)
        return _RECOMMENDED.get(tier)

    def check_agent(self, model: str | None, effort: str | None) -> list[AgentCheck]:
        checks: list[AgentCheck] = []
        models, default, auth = self._setup()
        if model and models and model not in {m.id for m in models}:
            # Not a mere stale list: qwen would silently run its default model instead.
            checks.append(AgentCheck("error", f"model '{model}' is not configured in Qwen Code "
                                              f"(~/.qwen/settings.json); qwen would silently use "
                                              f"'{default}' instead. Configured: {', '.join(m.id for m in models)}"))
        elif model and not models:
            checks += super().check_agent(model, None)
        if effort:
            checks.append(AgentCheck("warning", "Qwen Code has no effort setting; the effort is ignored"))
        if auth is None:
            checks.append(AgentCheck("warning", "Qwen Code is not signed in; run `qwen` and use /auth"))
        return checks

    def run(self, request: RunRequest) -> JsonlAgentRun:
        return JsonlAgentRun(self.name, build_run_command(request), parse_stream_line,
                             cwd=request.workdir, timeout=request.timeout)

    def interactive_command(self, *, instructions, mcp_servers, model=None, effort=None, status=None,
                            resume=None, session_id=None, access=None, hooks=None):
        from .base import InteractiveCommand
        return InteractiveCommand(interactive_argv(instructions=instructions, mcp_servers=mcp_servers,
                                                   model=model), {})
