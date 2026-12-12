"""Google Antigravity CLI provider (`agy`), the successor of Gemini CLI.

Sign-in: `agy login` with the user's own Google account (free, AI Pro or
Ultra). Google's terms (section 6) and FAQ allow running the unmodified `agy`
headless, including as a subagent of another harness; they forbid using its
OAuth tokens outside agy, using agy as a raw model proxy, and sharing a plan
between users. This plugin only ever runs the official binary.

- Runs: `agy -p "<prompt>" --output-format stream-json`; events are `init`,
  `step_update` (user_input / agent_response with text deltas / tool) and
  `result` (status SUCCESS, ERROR, ...).
- Quota: `agy usage --json` (free, no model call): weekly buckets with a
  remaining fraction and reset time.
- Models: `agy models` (live list). Model ids carry their effort level
  (gemini-4-hydrogen-low ... -xhigh); a separate --effort flag also exists.
- Access: read-only = accept-edits + a per-run deny rule for every write
  (shell needs approval, which headless mode auto-denies); workspace-write =
  accept-edits; full = --dangerously-skip-permissions. --mode plan is not used:
  it makes the agent write a plan and ask for review instead of answering.
- A shell command that needs approval is auto-denied in headless mode, and agy
  then ends the turn with status SUCCESS and an empty answer. Restricted runs
  tell the agent shell is unavailable, and an empty answer counts as a failure.
- No per-run MCP servers (only persistent mcp_config.json files), so an agy
  lead cannot get agent-hopper's delegate tool. No system-prompt flag either;
  extra instructions are put in front of the prompt.

Checked against agy 1.5.30.
"""

from __future__ import annotations

import json
import re
from typing import Any

from ..quota import WEEKLY, QuotaReport, QuotaWindow, clamp_fraction
from ..run import (ERROR, MESSAGE, SESSION, TOOL_CALL, TOOL_RESULT, AgentEvent, JsonlAgentRun, RunRequest,
                   RunState, shorten)
from . import claude
from .base import ModelInfo, Provider, Recommendation

EFFORTS = ("none", "low", "medium", "high", "xhigh", "max")  # from `agy --help`
_ACCESS = {
    "read-only": ["--mode", "accept-edits", "--settings", json.dumps({"permissions": {"deny": ["write_file(/)"]}})],
    "workspace-write": ["--mode", "accept-edits"],
    "full": ["--dangerously-skip-permissions"],
}
_LIMIT_HINTS = ("quota", "rate limit", "resource_exhausted", "429", "usage limit", "limit reached",
                "weekly limit")
_TIER_SUFFIX = {"lead": "-high", "mid": "-medium", "simple": "-low", "receptionist": "-low"}
_PATH_KEYS = ("Path", "TargetFile", "AbsolutePath", "FilePath", "path", "file_path")


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")


def parse_usage(data: dict[str, Any]) -> list[QuotaWindow]:
    """Windows from `agy usage --json` (command.data.groups[].buckets[])."""
    from datetime import datetime

    groups = (((data.get("command") or {}).get("data") or {}).get("groups")) or []
    windows: list[QuotaWindow] = []
    for gi, group in enumerate(groups):
        for bucket in group.get("buckets") or []:
            if bucket.get("remaining_fraction") is None:
                continue
            window = bucket.get("window") or "window"
            base = WEEKLY if window == "weekly" else _slug(window)
            wid = base if gi == 0 else f"{base}_{_slug(group.get('name', str(gi)))}"
            label = window if gi == 0 else f"{window} ({group.get('name')})"
            reset = bucket.get("reset_time")
            try:
                resets_at = datetime.fromisoformat(reset.replace("Z", "+00:00")) if reset else None
            except ValueError:
                resets_at = None
            windows.append(QuotaWindow(
                id=wid, label=label, used=clamp_fraction(1.0 - float(bucket["remaining_fraction"])),
                window_minutes=10080 if window == "weekly" else None, resets_at=resets_at))
    return windows


def parse_models(text: str) -> list[ModelInfo]:
    models = []
    for line in text.splitlines():
        parts = line.strip().split("\t")
        if len(parts) >= 2 and parts[0] and " " not in parts[0]:
            models.append(ModelInfo(parts[0], parts[1], parts[1], EFFORTS))
    return models


# In headless mode a shell command that needs approval is auto-denied, and agy
# then ends the whole turn with an empty answer. Tell the agent up front.
NO_SHELL_NOTE = ("Shell commands (run_command) are not available in this run: using one ends the run "
                 "without an answer. Use the file tools instead (view_file, list_dir, grep_search, "
                 "find_by_name).")
EMPTY_ANSWER = ("agy ended without an answer; this usually means a tool needed a permission that "
                "headless mode cannot grant (for example a shell command), and agy stopped the turn")


def build_run_command(req: RunRequest) -> list[str]:
    prompt = req.prompt
    notes = [n for n in (req.system_prompt, NO_SHELL_NOTE if req.access != "full" else None) if n]
    if notes:  # agy has no system-prompt flag
        prompt = "<instructions>\n" + "\n\n".join(notes) + f"\n</instructions>\n\n{prompt}"
    if prompt.startswith("-"):
        prompt = " " + prompt
    args = ["agy", "-p", prompt, "--output-format", "stream-json"]
    if req.model:
        args += ["--model", req.model]
    if req.effort:
        args += ["--effort", req.effort]
    if req.resume:
        args += ["--conversation", req.resume]
    return args + _ACCESS[req.access]


def _tool_input(info: dict[str, Any]) -> dict[str, Any]:
    params = dict(info.get("parameters") or {})
    for key in _PATH_KEYS:  # normalize, so handover notes can list written files
        if isinstance(params.get(key), str):
            params.setdefault("file_path", params[key])
            break
    if "CommandLine" in params:
        params.setdefault("command", params["CommandLine"])
    return params


def parse_stream_line(event: dict[str, Any], state: RunState) -> list[AgentEvent]:
    res, out = state.result, []
    kind = event.get("event")
    seen: set[int] = state.__dict__.setdefault("_agy_tools", set())
    texts: dict[int, str] = state.__dict__.setdefault("_agy_text", {})
    if kind == "init":
        init = event.get("init") or {}
        res.session_id = event.get("conversation_id")
        out.append(AgentEvent(SESSION, data={"session_id": res.session_id, "model": init.get("model"),
                                             "permission_mode": init.get("permission_mode")}, raw=event))
    elif kind == "step_update":
        step = event.get("step_update") or {}
        index, stype, done = step.get("step_index"), step.get("step_type"), step.get("state") == "DONE"
        if stype == "agent_response":
            texts[index] = texts.get(index, "") + (step.get("text_delta") or "")
            if done and texts.get(index, "").strip():
                out.append(AgentEvent(MESSAGE, texts.pop(index).strip(), raw=event))
        elif stype == "tool":
            info = step.get("tool_info") or {}
            name = info.get("name") or step.get("tool_name") or "?"
            inp = _tool_input(info)
            if index not in seen:
                seen.add(index)
                out.append(AgentEvent(TOOL_CALL, claude._describe_tool(name, inp),
                                      {"name": name, "input": inp, "id": index}, raw=event))
            if done:
                error = info.get("error")
                text = error or info.get("output") or ""
                out.append(AgentEvent(TOOL_RESULT, shorten(str(text)), {"id": index, "name": name, "ok": not error},
                                      raw=event))
    elif kind == "result":
        state.finished = True
        r = event.get("result") or {}
        res.session_id = r.get("conversation_id") or res.session_id
        res.final_text = r.get("response") or ""
        res.usage = {**(r.get("usage") or {}), "num_turns": r.get("num_turns")}
        res.ok = r.get("status") == "SUCCESS" and not r.get("error") and bool(res.final_text.strip())
        if r.get("status") == "SUCCESS" and not r.get("error") and not res.final_text.strip():
            res.error = EMPTY_ANSWER
            out.append(AgentEvent(ERROR, res.error, raw=event))
        elif not res.ok:
            err = r.get("error")
            message = (err.get("message") if isinstance(err, dict) else err) or res.final_text \
                or f"agy finished with status {r.get('status')}"
            res.error = str(message)
            if any(h in res.error.lower() for h in _LIMIT_HINTS):
                res.quota_exhausted = True
            out.append(AgentEvent(ERROR, res.error, raw=event))
    return out


class AntigravityProvider(Provider):
    name = "antigravity"
    display_name = "Google Antigravity CLI"
    executable = "agy"
    supports_mcp = False

    def __init__(self, runner=None) -> None:
        super().__init__(runner)
        self._models: list[ModelInfo] | None = None

    def read_quota(self, *, allow_spend: bool = False) -> QuotaReport:
        if not self.is_installed():
            return QuotaReport(self.name, error="agy not found on PATH")
        source = "agy usage --json"
        res = self.runner(["agy", "usage", "--json"], timeout=60)
        try:
            data = json.loads(res.stdout)
        except json.JSONDecodeError:
            return QuotaReport(self.name, source=source,
                               error=(res.stderr or res.stdout).strip()[:300] or f"exit {res.returncode}")
        windows = parse_usage(data)
        if not windows:
            return QuotaReport(self.name, source=source,
                               error=data.get("error") or "no quota buckets (signed in? try: agy login)")
        return QuotaReport(self.name, windows=windows, blocked=any(w.used >= 1.0 for w in windows), source=source)

    def list_models(self) -> list[ModelInfo] | None:
        if self._models is None:
            self._models = []
            if self.is_installed():
                res = self.runner(["agy", "models"], timeout=60)
                self._models = parse_models(res.stdout)
        return self._models or None

    def recommend(self, tier: str) -> Recommendation | None:
        models = self.list_models() or []
        suffix = _TIER_SUFFIX.get(tier)
        if not models or suffix is None:
            return None
        pick = next((m for m in models if m.id.endswith(suffix)), models[0])
        return Recommendation(pick.id, None)  # the effort is part of the model id

    def run(self, request: RunRequest) -> JsonlAgentRun:
        return JsonlAgentRun(self.name, build_run_command(request), parse_stream_line,
                             cwd=request.workdir, timeout=request.timeout)
