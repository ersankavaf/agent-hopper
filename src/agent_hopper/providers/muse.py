"""Meta Muse Code provider (`muse`).

Sign-in: `muse login` (Meta account with a Muse Code plan) or META_API_KEY
(pay per token). There is no free tier; without a plan, `muse usage` reports
`no_allowance` and runs fail with a 402 billing error, so the provider reads
as blocked and handover moves the work on.

- Runs: `muse exec --json "<prompt>"`. Output is an event-sourced JSONL stream;
  each line has `payload_type` (run.output.delta, task.lifecycle.*,
  run.terminal.completed / failed, run.usage, ...). The session id is the id
  of the `session` stream.
- Resume: passing an existing `--session-id` continues that session.
- Quota: `muse usage --json` (free): a 5-hour-class window and a weekly block,
  both with usedPercent and a reset time.
- Models: muse-wonder-1.0 (flagship), muse-spark-1.3 (mid), muse-ember-1.1
  (smallest, for tool calls and subtasks); "-contributor" variants share data
  for training and cost less.
- Access: read-only = --disable-write --disable-shell; workspace-write =
  --disable-shell; full = --yolo. --approval-mode never keeps a headless run
  from waiting for approval; the OS sandbox stays on.
- MCP servers: `-c mcpServers.<name>={...}` for one run, which Muse only
  loads with --trust-workspace. Muse treats env values as secrets and accepts
  them only as `${VAR}`, so values go into the process environment and the
  config refers to them.

Checked against muse 1.4.28 with its offline `echo` provider and a real
(unpaid) Meta run. Tool-call events were not seen yet (echo calls no tools),
so tool parsing is generic.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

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
)
from .base import ModelInfo, Provider, Recommendation

EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")
_ACCESS = {
    "read-only": ["--disable-write", "--disable-shell", "--approval-mode", "never"],
    "workspace-write": ["--disable-shell", "--approval-mode", "never"],
    "auto": ["--disable-shell", "--approval-mode", "never"],  # no auto mode: as workspace-write
    "full": ["--yolo"],
}
_LIMIT_HINTS = ("402", "billing", "no_allowance", "allowance", "quota", "rate limit", "429", "usage limit")
_RECOMMENDED = {"lead": "muse-wonder-1.0", "mid": "muse-spark-1.3", "simple": "muse-ember-1.1",
                "receptionist": "muse-ember-1.1"}
_BACKGROUND_TASKS = ("model.", "reminder.")  # task kinds that are not tool calls
ENV_PREFIX = "AGENT_HOPPER_MCP_ENV_"
# `muse exec` refuses to start with the temp dir itself as its working dir
# ("TMPDIR produced process-lifetime tool-output root ..."), so helper calls run from home.
_HELPER_CWD = str(Path.home())


def _env_var(server: str, key: str) -> str:
    return ENV_PREFIX + re.sub(r"[^A-Za-z0-9]", "_", f"{server}_{key}").upper()


def mcp_config(req: RunRequest) -> tuple[list[str], dict[str, str]]:
    """-c flags and process environment for the request's MCP servers."""
    flags, env = [], {}
    for s in req.mcp_servers:
        refs = {}
        for key, value in s.env:
            var = _env_var(s.name, key)
            env[var] = value
            refs[key] = "${" + var + "}"
        conf = {"command": s.command, "args": list(s.args)}
        if refs:
            conf["env"] = refs
        flags += ["-c", f"mcpServers.{s.name}={json.dumps(conf)}"]
    return flags, env


def build_run_command(req: RunRequest) -> list[str]:
    prompt = req.prompt
    if req.system_prompt:  # muse exec has no system-prompt flag
        prompt = f"<instructions>\n{req.system_prompt}\n</instructions>\n\n{prompt}"
    if prompt.startswith("-"):
        prompt = " " + prompt
    args = ["muse", "exec", "--json"]
    if req.model:
        args += ["--model", req.model]
    if req.effort:
        args += ["--reasoning-effort", req.effort]
    if req.resume:
        args += ["--session-id", req.resume]  # an existing id continues that session
    args += _ACCESS[req.access]
    if req.mcp_servers:
        flags, _ = mcp_config(req)
        args += ["--trust-workspace", *flags]  # Muse loads -c MCP servers only in a trusted workspace
    return args + [prompt]


def parse_usage(data: dict[str, Any]) -> tuple[list[QuotaWindow], bool, str | None]:
    """(windows, blocked, problem) from `muse usage --json`."""
    allowance = data.get("allowance")
    if not allowance:
        reason = data.get("reason") or "no allowance"
        if os.environ.get("META_API_KEY"):  # pay per token: no plan limits to read
            return [], False, None
        return [], True, f"no Muse Code plan ({reason}); run `muse login` or buy a plan"
    windows = []
    for key, wid, label in (("window", FIVE_HOUR, "5h"), ("weekly", WEEKLY, "weekly")):
        w = allowance.get(key)
        if not w:
            continue
        used = w.get("usedPercent", w.get("used_percent"))
        if used is None:
            continue
        reset = w.get("resetsAtMs", w.get("resets_at_ms"))
        windows.append(QuotaWindow(wid, label, clamp_fraction(float(used) / 100.0),
                                   w.get("windowDurationMins") or (10080 if key == "weekly" else None),
                                   from_epoch(reset)))
    return windows, any(w.used >= 1.0 for w in windows), None


def parse_exec_line(event: dict[str, Any], state: RunState) -> list[AgentEvent]:
    res, out = state.result, []
    kind, payload = event.get("payload_type", ""), event.get("payload") or {}
    stream = event.get("stream") or {}
    text_parts: list[str] = state.__dict__.setdefault("_muse_text", [])
    tasks: dict[str, str] = state.__dict__.setdefault("_muse_tasks", {})

    if stream.get("kind") == "session" and stream.get("id") and res.session_id is None:
        res.session_id = stream["id"]
        out.append(AgentEvent(SESSION, data={"session_id": res.session_id}, raw=event))
    if kind == "run.model.configured":
        out.append(AgentEvent(OTHER, f"model {payload.get('model_id')}", {"model": payload.get("model_id")}, raw=event))
    elif kind == "run.output.delta":
        text_parts.append(payload.get("text") or "")
    elif kind.startswith("task.lifecycle."):
        ev = payload.get("event") or {}
        task_id = payload.get("task_id") or ev.get("task_id")
        if ev.get("kind") == "proposed":
            task_kind = ev.get("task_kind") or ""
            if task_kind and not task_kind.startswith(_BACKGROUND_TASKS):
                tasks[task_id] = task_kind
                out.append(AgentEvent(TOOL_CALL, task_kind, {"name": task_kind, "input": {}, "id": task_id},
                                      raw=event))
        elif task_id in tasks and ev.get("kind") in ("completed", "failed", "cancelled"):
            failed = ev.get("kind") != "completed"
            out.append(AgentEvent(TOOL_RESULT, ev.get("reason") or "", {"id": task_id, "name": tasks.pop(task_id),
                                                                       "ok": not failed}, raw=event))
    elif kind == "run.usage":
        res.usage = {k: payload.get(k) for k in ("calls", "completed_calls", "failed_calls", "models")}
    elif kind.startswith("run.terminal."):
        state.finished = True
        res.final_text = payload.get("text") or "".join(text_parts)
        if text_parts or res.final_text:
            out.append(AgentEvent(MESSAGE, res.final_text, raw=event))
        terminal = payload.get("terminal") or kind.rsplit(".", 1)[-1]
        res.ok = terminal == "completed"
        if not res.ok:
            res.error = payload.get("reason") or f"muse run ended: {terminal}"
            if any(h in res.error.lower() for h in _LIMIT_HINTS):
                res.quota_exhausted = True
            out.append(AgentEvent(ERROR, res.error, raw=event))
    return out


class MuseProvider(Provider):
    name = "muse"
    display_name = "Meta Muse Code"
    executable = "muse"
    supports_mcp = True

    def __init__(self, runner=None) -> None:
        super().__init__(runner)
        self._models: list[ModelInfo] | None = None

    def read_quota(self, *, allow_spend: bool = False) -> QuotaReport:
        if not self.is_installed():
            return QuotaReport(self.name, error="muse not found on PATH")
        source = "muse usage --json"
        res = self.runner(["muse", "usage", "--json"], timeout=60, cwd=_HELPER_CWD)
        try:
            data = json.loads(res.stdout)
        except json.JSONDecodeError:
            return QuotaReport(self.name, source=source,
                               error=(res.stderr or res.stdout).strip()[:300] or f"exit {res.returncode}")
        windows, blocked, problem = parse_usage(data)
        if problem:  # no plan: the provider cannot work, which handover must know
            return QuotaReport(self.name, blocked=True, source=source, note=problem)
        if not windows and not blocked:
            return QuotaReport(self.name, source=source, error="no plan limits reported (META_API_KEY in use?)")
        return QuotaReport(self.name, windows=windows, blocked=blocked, source=source)

    def list_models(self) -> list[ModelInfo] | None:
        if self._models is None:
            self._models = []
            if self.is_installed():
                res = self.runner(["muse", "exec", "--list-models"], timeout=60, cwd=_HELPER_CWD)
                self._models = [ModelInfo(line.strip(), line.strip(), "", EFFORTS)
                                for line in res.stdout.splitlines() if re.fullmatch(r"[a-z0-9][a-z0-9.\-]*", line.strip())]
        return self._models or None

    def recommend(self, tier: str) -> Recommendation | None:
        model = _RECOMMENDED.get(tier)
        known = {m.id for m in self.list_models() or []}
        return Recommendation(model, None) if model and (not known or model in known) else None

    def run(self, request: RunRequest) -> JsonlAgentRun:
        _, env = mcp_config(request)
        return JsonlAgentRun(self.name, build_run_command(request), parse_exec_line,
                             cwd=request.workdir, timeout=request.timeout, env=env or None)
