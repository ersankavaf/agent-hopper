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
from typing import ClassVar

from ..proc import Runner, default_runner
from ..quota import QuotaReport

API_VERSION = 1


class Provider(ABC):
    #: Short unique id, used in config and on the command line ("claude").
    name: ClassVar[str]
    #: Human-readable name ("Claude Code").
    display_name: ClassVar[str]
    #: The executable this provider drives; used by `is_installed`.
    executable: ClassVar[str | None] = None
    #: The plugin API version this provider was written for.
    api_version: ClassVar[int] = API_VERSION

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
