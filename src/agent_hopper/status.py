"""The live status shown inside the receptionist's CLI, outside the chat.

Claude Code draws it as its status line (a command agent-hopper passes with
--settings), Codex as its footer (an MCP status line provider served by the
receptionist's MCP server). Neither puts anything into the conversation.

Three sources feed it, all read from files so drawing is fast:

- the team, from the config;
- quota, from a cache the receptionist's MCP server refreshes in the
  background, overlaid with the limits the CLI itself passes in (Claude Code
  and Codex both report their own 5-hour and weekly windows);
- jobs, from .agent-hopper/jobs/: every dispatched job and every subtask the
  lead delegates writes its state there (role, agent, last step).
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .config import Config

JOBS_DIR = Path(".agent-hopper") / "jobs"
KEEP_FINISHED = 12
QUOTA_CACHE = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "agent-hopper" / "quota.json"
QUOTA_REFRESH_S = 180

ROLE_ICONS = {"receptionist": "💁", "lead": "🧠", "mid": "👷", "simple": "⚡", "partner": "🤝"}
OTHER_ROLE_ICON = "🔹"  # a role with a name of its own


def role_icon(role: str) -> str:
    return ROLE_ICONS.get(role, OTHER_ROLE_ICON)
STATE_ICONS = {"running": "⏳", "done": "✅", "failed": "❌", "quota": "🛑", "stopped": "⛔"}
SHORT = {"antigravity": "agy"}

# ------------------------------------------------------------------------ jobs


def _write_json(path: Path, data: dict[str, Any]) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)  # readers never see half a file


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class Job:
    """One job's entry on the board. Updates are throttled; finish() always writes."""

    INTERVAL = 0.5  # at most two writes a second; a skipped update is written by a timer

    def __init__(self, path: Path, data: dict[str, Any]) -> None:
        self.path, self.data = path, data
        self._written = 0.0
        self._timer: threading.Timer | None = None
        self._lock = threading.Lock()
        self._save(force=True)

    def _save(self, force: bool = False) -> None:
        with self._lock:
            now = time.monotonic()
            wait = self.INTERVAL - (now - self._written)
            if not force and wait > 0:
                if self._timer is None:
                    self._timer = threading.Timer(wait, self._flush)
                    self._timer.daemon = True
                    self._timer.start()
                return
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            self._written = now
            try:
                _write_json(self.path, self.data)
            except OSError:
                pass  # the status is a nicety; never fail a job over it

    def _flush(self) -> None:
        with self._lock:
            self._timer = None
        self._save(force=True)

    def update(self, *, agent: str | None = None, step: str | None = None) -> None:
        if agent:
            self.data["agent"] = agent
        if step:
            self.data["step"] = " ".join(step.split())[:160]
        self._save()

    def finish(self, state: str) -> None:
        self.data.update(state=state, finished=time.time())
        self._save(force=True)


class JobBoard:
    def __init__(self, workdir: Path) -> None:
        self.dir = Path(workdir) / JOBS_DIR

    def start(self, role: str, task: str, *, parent: str | None = None) -> Job:
        self.dir.mkdir(parents=True, exist_ok=True)
        self._prune()
        job_id = f"{datetime.now(UTC):%Y%m%d-%H%M%S}-{role}-{uuid.uuid4().hex[:6]}"
        return Job(self.dir / f"{job_id}.json", {
            "id": job_id, "role": role, "task": " ".join(task.split())[:200], "parent": parent,
            "state": "running", "started": time.time(), "pid": os.getpid(), "agent": "", "step": ""})

    def jobs(self) -> list[dict[str, Any]]:
        """Every job on the board, newest first. A running job whose process
        is gone is reported as stopped."""
        out = []
        for path in self.dir.glob("*.json") if self.dir.is_dir() else []:
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if data.get("state") == "running" and not _alive(int(data.get("pid") or 0)):
                data["state"] = "stopped"
            out.append(data)
        return sorted(out, key=lambda d: d.get("started", 0), reverse=True)

    def _prune(self) -> None:
        finished = [j for j in self.jobs() if j.get("state") != "running"]
        for data in finished[KEEP_FINISHED:]:
            (self.dir / f"{data['id']}.json").unlink(missing_ok=True)


# ----------------------------------------------------------------------- quota


def save_quota(reports: Iterable, path: Path = QUOTA_CACHE) -> None:
    data = load_quota(path)
    for rep in reports:
        if rep.ok or rep.provider not in data:  # keep the last good reading over an error
            data[rep.provider] = {
                "fetched_at": time.time(), "blocked": rep.blocked, "error": rep.error, "note": rep.note,
                "windows": [{"id": w.id, "label": w.label, "used": w.used,
                             "resets_at": w.resets_at.timestamp() if w.resets_at else None} for w in rep.windows]}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        _write_json(path, data)
    except OSError:
        pass


def load_quota(path: Path = QUOTA_CACHE) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def refresh_quota_forever(providers: dict, interval: float = QUOTA_REFRESH_S,
                          stop: threading.Event | None = None) -> threading.Thread:
    """Read every provider's quota now and then every `interval` seconds, in a
    daemon thread, into the cache the status line reads."""
    stop = stop or threading.Event()

    def loop() -> None:
        while not stop.is_set():
            reports = []
            for provider in list(providers.values()):
                try:
                    reports.append(provider.read_quota())
                except Exception:  # noqa: BLE001 - one bad provider must not stop the others
                    continue
            save_quota(reports)
            stop.wait(interval)

    thread = threading.Thread(target=loop, name="agent-hopper-quota", daemon=True)
    thread.start()
    return thread


def _window(label: str, used: float, wid: str) -> dict[str, Any]:
    return {"id": wid, "label": label, "used": max(0.0, min(1.0, used))}


def live_claude(stdin: dict[str, Any]) -> list[dict[str, Any]] | None:
    """Claude Code's own limits, from the JSON it passes to the status line."""
    limits = stdin.get("rate_limits") if isinstance(stdin, dict) else None
    if not isinstance(limits, dict):
        return None
    out = []
    for key, label, wid in (("five_hour", "5h", "five_hour"), ("seven_day", "wk", "weekly")):
        pct = (limits.get(key) or {}).get("used_percentage")
        if isinstance(pct, (int, float)):
            out.append(_window(label, pct / 100, wid))
    return out or None


def live_codex(snapshot: dict[str, Any]) -> list[dict[str, Any]] | None:
    """Codex's own limits, from the state it passes to its status line provider."""
    try:
        limits = snapshot["account"]["rate_limits"]
    except (KeyError, TypeError):
        return None
    for limit in limits or []:
        if limit.get("limit_id") not in (None, "codex"):
            continue
        out = []
        for key in ("primary_limit", "secondary_limit"):
            win = limit.get(key) or {}
            pct, minutes = win.get("used_percent"), win.get("window_minutes")
            if isinstance(pct, (int, float)):
                weekly = (minutes or 0) >= 7 * 24 * 60
                out.append(_window("wk" if weekly else "5h", pct / 100, "weekly" if weekly else "five_hour"))
        return out or None
    return None


# ---------------------------------------------------------------------- model
# The status is built once as lines of colored segments, then drawn as ANSI
# text (Claude Code) or as a UI tree (Codex).


@dataclass
class Seg:
    text: str
    color: str | None = None  # a name from PALETTE
    bold: bool = False


PALETTE = {  # name: (256-color code, hex)
    "brand": (213, "#ff87ff"), "gray": (245, "#8a8a8a"), "green": (114, "#87d787"), "yellow": (221, "#ffd75f"),
    "red": (203, "#ff5f5f"), "cyan": (117, "#87d7ff"),
    "receptionist": (117, "#87d7ff"), "lead": (213, "#ff87ff"), "mid": (111, "#87afff"), "simple": (221, "#ffd75f"),
    "claude": (209, "#ff875f"), "codex": (79, "#5fd7af"), "antigravity": (75, "#5fafff"), "qwen": (141, "#af87ff"),
    "muse": (205, "#ff5faf"),
}


@dataclass
class Status:
    lines: list[list[Seg]] = field(default_factory=list)


def _usage_color(used: float, warn_at: float) -> str:
    if used >= warn_at:
        return "red"
    return "green" if used < 0.6 else "yellow"


def _ago(seconds: float) -> str:
    seconds = int(max(0, seconds))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m{seconds % 60:02d}s" if seconds < 600 else f"{seconds // 60}m"
    return f"{seconds // 3600}h{(seconds % 3600) // 60:02d}m"


def _model(spec) -> str:
    return spec.model or spec.provider


def build(cfg: Config, workdir: Path, *, live: dict[str, list[dict[str, Any]]] | None = None,
          now: float | None = None, quota_path: Path = QUOTA_CACHE) -> Status:
    now = time.time() if now is None else now
    gray = lambda t: Seg(t, "gray")  # noqa: E731
    status = Status()

    # 1. the team
    team = [Seg("🐇 agent-hopper", "brand", True)]
    for name, role in cfg.roles.items():
        team += [gray("  "), Seg(f"{role_icon(name)} ", None), Seg(_model(role.primary), role.primary.provider)]
        if role.partner:
            team += [gray("⇄"), Seg(_model(role.partner), role.partner.provider)]
    status.lines.append(team)

    # 2. quota of every provider the team uses
    cached, live = load_quota(quota_path), live or {}
    warn_at = 1 - cfg.handover.wrap_up_remaining
    used_providers = list(dict.fromkeys(s.provider for r in cfg.roles.values()
                                        for s in [r.primary, *r.fallbacks, *([r.critic] if r.critic else []),
                                                  *([r.partner] if r.partner else []),
                                                  *r.partner_fallbacks]))
    quota = [Seg("📊", None)]
    for name in used_providers:
        entry = cached.get(name) or {}
        windows = live.get(name) or entry.get("windows") or []
        quota += [gray("  "), Seg(SHORT.get(name, name), name, True)]
        if entry.get("blocked") and not live.get(name):
            quota.append(Seg(" BLOCKED", "red", True))
        elif not windows:
            quota.append(gray(" ?" if not entry else " –"))
        for w in windows:
            label = {"five_hour": "5h", "weekly": "wk"}.get(w.get("id"), w.get("label", ""))
            quota += [gray(f" {label} "), Seg(f"{w['used']:.0%}", _usage_color(w["used"], warn_at))]
    status.lines.append(quota)

    # 3. jobs: what runs now, else the last one
    jobs = JobBoard(workdir).jobs()
    running = [j for j in jobs if j.get("state") == "running"]
    children: dict[str | None, list[dict[str, Any]]] = {}
    for j in running:
        children.setdefault(j.get("parent"), []).append(j)
    top = [j for j in running if not j.get("parent") or j.get("parent") not in {r["id"] for r in running}]
    if top:
        for j in top[:2]:
            status.lines.append(_job_line(j, now, indent=""))
            for child in sorted(children.get(j["id"], []), key=lambda c: c.get("started", 0))[:3]:
                status.lines.append(_job_line(child, now, indent="   ↳ "))
    elif jobs:
        last = next((j for j in jobs if not j.get("parent")), jobs[0])
        status.lines.append(_job_line(last, now, indent=""))
    else:
        status.lines.append([gray("💤 no jobs yet · ask the receptionist for something")])
    return status


def _job_line(job: dict[str, Any], now: float, indent: str) -> list[Seg]:
    role, state = job.get("role", "?"), job.get("state", "running")
    segs = [Seg(indent, "gray")] if indent else []
    segs += [Seg(f"{STATE_ICONS.get(state, '•')} "), Seg(f"{role_icon(role)} {role}", role, True)]
    agent = job.get("agent") or ""
    if agent:
        provider = agent.split(" ", 1)[0]
        segs += [Seg(" · ", "gray"), Seg(agent, provider)]
    if state == "running":
        segs.append(Seg(f" · {_ago(now - job.get('started', now))}", "gray"))
        step = job.get("step") or (job.get("task") or "")
    else:
        when = job.get("finished") or job.get("started") or now
        segs.append(Seg(f" · {state} {_ago(now - when)} ago", "green" if state == "done" else "red"))
        step = job.get("task") or ""
    if step:
        segs.append(Seg(f" · {step[:70]}{'…' if len(step) > 70 else ''}", "gray"))
    return segs


# --------------------------------------------------------------------- drawing


def to_ansi(status: Status, color: bool = True) -> str:
    out = []
    for line in status.lines:
        parts = []
        for seg in line:
            codes = []
            if seg.bold:
                codes.append("1")
            if seg.color and seg.color in PALETTE:
                codes.append(f"38;5;{PALETTE[seg.color][0]}")
            parts.append(f"\033[{';'.join(codes)}m{seg.text}\033[0m" if color and codes else seg.text)
        out.append("".join(parts))
    return "\n".join(out)


def to_codex_tree(status: Status) -> dict[str, Any]:
    """Codex's status line UI tree: one row per line."""
    rows = []
    for line in status.lines:
        children: list[Any] = []
        for seg in line:
            props: dict[str, Any] = {}
            if seg.color and seg.color in PALETTE:
                props["color"] = PALETTE[seg.color][1]
            if seg.bold:
                props["weight"] = "bold"
            children.append({"type": "text", "props": {**props, "preserveWhitespace": True}, "children": [seg.text]})
        rows.append({"type": "text", "props": {"preserveWhitespace": True, "maxLines": 1}, "children": children})
    return {"type": "col", "props": {"gap": 0}, "children": rows}


# ------------------------------------------------------------- step texts

_TOOL_EMOJI = {"delegate": "🤝", "read": "📖", "search": "🔎", "edit": "📝", "shell": "💻", "web": "🌐", "tool": "🔧"}


def step_text(event) -> str | None:
    """A short 'last step' for the status from an agent event (None: keep the old one)."""
    from . import display
    from .run import ERROR, TOOL_CALL

    if event.kind == TOOL_CALL:
        name = str(event.data.get("name") or event.text.split(" ", 1)[0])
        kind = display._tool_icon(name)
        text = " ".join(event.text.split())
        if kind == "delegate" and " → " in text:
            text = "delegate → " + text.partition(" → ")[2]
        return f"{_TOOL_EMOJI[kind]} {text}"
    if event.kind == ERROR:
        return f"❌ {event.text}"
    return None


def notice_step(text: str) -> str | None:
    """Notices worth showing as the last step: handover and review."""
    first = text.split("\n", 1)[0]
    if any(k in first for k in ("handover", "critic", "starting", "no agent with quota")):
        from . import display
        name, _ = display._notice_kind(first)
        return f"{display.ICONS[name][0].strip()} {first}"
    return None
