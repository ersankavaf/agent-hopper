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
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..quota import FIVE_HOUR, WEEKLY, QuotaReport, QuotaWindow, clamp_fraction, from_epoch
from .base import AgentCheck, ModelInfo, Provider, Recommendation

# From `claude --help`: --effort <low, medium, high, xhigh, max>; --model takes
# an alias for the latest model of a family, or a full model name.
EFFORTS = ("low", "medium", "high", "xhigh", "max")
MODELS = [
    ModelInfo("fable", "Fable (latest)", "alias for the latest Fable model", EFFORTS),
    ModelInfo("opus", "Opus (latest)", "alias for the latest Opus model", EFFORTS),
    ModelInfo("sonnet", "Sonnet (latest)", "alias for the latest Sonnet model", EFFORTS),
    ModelInfo("haiku", "Haiku (latest)", "alias for the latest Haiku model; fast and cheap", EFFORTS),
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
    now = (now or datetime.now(timezone.utc)).astimezone(tz)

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
    return candidate.astimezone(timezone.utc)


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

    def list_models(self) -> list[ModelInfo]:
        return list(MODELS)

    def recommend(self, tier: str) -> Recommendation | None:
        return _RECOMMENDED.get(tier)

    def check_agent(self, model: str | None, effort: str | None) -> list[AgentCheck]:
        if model and model.startswith("claude-"):  # full model name, e.g. claude-opus-5-5
            model = None  # accept as-is; still check the effort
        return super().check_agent(model, effort)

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
