"""Provider-neutral quota model.

Every provider plugin translates its own CLI output into these types, so the
rest of agent-hopper (thresholds, handover, the `quota` command) never needs to
know which provider it is looking at.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

# Well-known window ids. Providers should map their windows onto these when
# they mean the same thing, so a rule like "hand over at 95% weekly" works for
# every provider. Provider-specific windows may use any other id.
FIVE_HOUR = "five_hour"
WEEKLY = "weekly"


@dataclass(frozen=True)
class QuotaWindow:
    """One rate-limit window, e.g. the 5-hour or the weekly window."""

    id: str
    label: str
    used: float  # fraction consumed, 0.0 .. 1.0 (always normalized)
    window_minutes: int | None = None
    resets_at: datetime | None = None  # timezone-aware

    def __post_init__(self) -> None:
        if not 0.0 <= self.used <= 1.0:
            raise ValueError(f"used must be within 0..1, got {self.used!r}")
        if self.resets_at is not None and self.resets_at.tzinfo is None:
            raise ValueError("resets_at must be timezone-aware")

    @property
    def remaining(self) -> float:
        return 1.0 - self.used

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "used": self.used,
            "remaining": self.remaining,
            "window_minutes": self.window_minutes,
            "resets_at": self.resets_at.isoformat() if self.resets_at else None,
        }


@dataclass
class QuotaReport:
    """Everything a provider knows about its quota at one moment."""

    provider: str
    windows: list[QuotaWindow] = field(default_factory=list)
    blocked: bool = False  # the provider is refusing work right now
    source: str = ""  # how the data was obtained, for debugging
    error: str | None = None  # set when the quota could not be read
    note: str | None = None  # why the provider is blocked when no window explains it
    fetched_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    @property
    def ok(self) -> bool:
        return self.error is None

    @property
    def max_used(self) -> float | None:
        """The fullest window decides: a full weekly window blocks work even
        when the 5-hour window is empty."""
        if not self.windows:
            return None
        return max(w.used for w in self.windows)

    def window(self, window_id: str) -> QuotaWindow | None:
        return next((w for w in self.windows if w.id == window_id), None)

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "ok": self.ok,
            "blocked": self.blocked,
            "max_used": self.max_used,
            "source": self.source,
            "error": self.error,
            "note": self.note,
            "fetched_at": self.fetched_at.isoformat(),
            "windows": [w.to_dict() for w in self.windows],
        }


def from_epoch(seconds: float | int | None) -> datetime | None:
    """Unix epoch to aware datetime. Accepts milliseconds too."""
    if seconds is None:
        return None
    seconds = float(seconds)
    if seconds > 1e11:  # clearly milliseconds
        seconds /= 1000.0
    return datetime.fromtimestamp(seconds, tz=timezone.utc)


def clamp_fraction(value: float) -> float:
    return min(1.0, max(0.0, float(value)))
