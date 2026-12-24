"""The setup file: which providers, which agent for each role, handover rules.

File format is TOML. Looked up in this order:
  1. --config PATH
  2. $AGENT_HOPPER_CONFIG
  3. ./agent-hopper.toml           (per project)
  4. ~/.config/agent-hopper/config.toml (per user)

Example (see `agent-hopper configure` to generate one):

    version = 1

    [providers.claude]
    enabled = true

    [handover]
    wrap_up_remaining = "5%"   # start wrapping up when 5% is left
    switch_remaining = "3%"    # hand over to the fallback when 3% is left
    windows = ["five_hour", "weekly"]

    [roles.lead]
    provider = "claude"
    model = "opus"
    effort = "high"
    fallbacks = [{ provider = "codex", model = "gpt-6.3-astra", effort = "high" }]
    critic = { provider = "codex", model = "gpt-6.3-astra", effort = "high" }
    critic_rounds = 2

    # Or the lead as a pair: two agents that think every request through
    # together and agree on what to do (see pair.py). The partner also reviews
    # the work the pair implements.
    partner = { provider = "codex", model = "gpt-6.3-astra", effort = "high" }

Parsing (`parse`) only checks the file's shape. Whether providers, models and
efforts exist is checked by `validate`, which asks the provider plugins.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

CONFIG_VERSION = 1
FILE_NAME = "agent-hopper.toml"
USER_CONFIG = Path.home() / ".config" / "agent-hopper" / "config.toml"

# Order matters: it is the order used in summaries and in the wizard.
ROLES: dict[str, str] = {
    "receptionist": "talks to the user and routes each request to a role",
    "lead": "finds the problem, designs, splits work, reviews results",
    "mid": "medium-difficulty subtasks",
    "simple": "mechanical subtasks (small code, scripts, commands)",
}
ROLES_WITH_CRITIC = ("lead", "mid", "simple")
ROLES_WITH_ACCESS = ("lead", "mid", "simple")  # the receptionist and critics always run read-only
ACCESS_LEVELS = ("read-only", "workspace-write", "full")  # least to most; same as run.ACCESS_LEVELS
DEFAULT_ACCESS = "workspace-write"


def effective_access(role_access: str | None, run_access: str | None) -> str:
    """What one role may touch in a run.

    A role's own `access` sets its level; a role without one uses the run's
    --access (default workspace-write). An --access given on the command line
    is also a ceiling: no role gets more than it, so `--access read-only`
    always means nothing is written.
    """
    level = role_access or run_access or DEFAULT_ACCESS
    if run_access and ACCESS_LEVELS.index(level) > ACCESS_LEVELS.index(run_access):
        level = run_access
    return level
REQUIRED_ROLES = ("lead",)


class ConfigError(Exception):
    """The file cannot be read or does not have the expected shape."""


@dataclass(frozen=True)
class AgentSpec:
    provider: str
    model: str | None = None  # None: the provider CLI's own default
    effort: str | None = None

    def describe(self) -> str:
        parts = [self.provider, self.model or "(default model)"]
        if self.effort:
            parts.append(f"effort={self.effort}")
        return " ".join(parts)

    def to_toml_inline(self) -> str:
        items = [f"provider = {_q(self.provider)}"]
        if self.model:
            items.append(f"model = {_q(self.model)}")
        if self.effort:
            items.append(f"effort = {_q(self.effort)}")
        return "{ " + ", ".join(items) + " }"


@dataclass
class RoleConfig:
    name: str
    primary: AgentSpec
    fallbacks: list[AgentSpec] = field(default_factory=list)
    critic: AgentSpec | None = None
    critic_rounds: int = 2
    access: str | None = None  # None: the run's --access (see effective_access)
    partner: AgentSpec | None = None  # lead only: a second agent the lead thinks with (pair.py)
    partner_fallbacks: list[AgentSpec] = field(default_factory=list)  # who stands in for the partner


@dataclass
class HandoverRules:
    wrap_up_remaining: float = 0.05
    switch_remaining: float = 0.03
    windows: list[str] = field(default_factory=lambda: ["five_hour", "weekly"])


@dataclass
class ProviderSettings:
    enabled: bool = True
    options: dict[str, Any] = field(default_factory=dict)  # free-form, for the plugin


@dataclass
class Config:
    providers: dict[str, ProviderSettings] = field(default_factory=dict)
    roles: dict[str, RoleConfig] = field(default_factory=dict)
    handover: HandoverRules = field(default_factory=HandoverRules)
    version: int = CONFIG_VERSION
    path: Path | None = None

    @property
    def enabled_providers(self) -> list[str]:
        return [n for n, p in self.providers.items() if p.enabled]

    def agents(self):
        """Every (role, kind, spec) in the file; kind is primary/fallback/critic."""
        for role in self.roles.values():
            yield role.name, "primary", role.primary
            for fb in role.fallbacks:
                yield role.name, "fallback", fb
            if role.critic:
                yield role.name, "critic", role.critic
            if role.partner:
                yield role.name, "partner", role.partner
            for fb in role.partner_fallbacks:
                yield role.name, "partner_fallback", fb


# --------------------------------------------------------------------- parsing

def parse_fraction(value: Any, where: str) -> float:
    """Accept 0.05, "5%" or "0.05"."""
    try:
        if isinstance(value, str):
            text = value.strip()
            number = float(text.rstrip("%")) / (100.0 if text.endswith("%") else 1.0)
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            number = float(value)
        else:
            raise ValueError
    except ValueError:
        raise ConfigError(f"{where}: expected a fraction like 0.05 or \"5%\", got {value!r}") from None
    if not 0.0 <= number <= 1.0:
        raise ConfigError(f"{where}: must be between 0% and 100%, got {value!r}")
    return number


def _agent(raw: Any, where: str) -> AgentSpec:
    if not isinstance(raw, dict):
        raise ConfigError(f"{where}: expected a table with provider/model/effort")
    unknown = set(raw) - {"provider", "model", "effort"}
    if unknown:
        raise ConfigError(f"{where}: unknown key(s) {', '.join(sorted(unknown))}")
    provider = raw.get("provider")
    if not isinstance(provider, str) or not provider:
        raise ConfigError(f"{where}: 'provider' is required")
    for key in ("model", "effort"):
        if key in raw and not isinstance(raw[key], str):
            raise ConfigError(f"{where}.{key}: expected a string")
    return AgentSpec(provider=provider, model=raw.get("model"), effort=raw.get("effort"))


def parse(data: dict[str, Any], path: Path | None = None) -> Config:
    version = data.get("version", CONFIG_VERSION)
    if version != CONFIG_VERSION:
        hint = ("this file was written by a newer agent-hopper; update it with: uv tool upgrade agent-hopper"
                if isinstance(version, int) and version > CONFIG_VERSION else
                "see CHANGELOG.md for what changed, or write a new one with: agent-hopper configure")
        raise ConfigError(f"version: this agent-hopper reads config version {CONFIG_VERSION}, "
                          f"the file has {version!r}; {hint}")
    unknown = set(data) - {"version", "providers", "roles", "handover"}
    if unknown:
        raise ConfigError(f"unknown top-level key(s): {', '.join(sorted(unknown))}")

    providers: dict[str, ProviderSettings] = {}
    for name, raw in (data.get("providers") or {}).items():
        if not isinstance(raw, dict):
            raise ConfigError(f"providers.{name}: expected a table")
        enabled = raw.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ConfigError(f"providers.{name}.enabled: expected true or false")
        providers[name] = ProviderSettings(enabled=enabled,
                                           options={k: v for k, v in raw.items() if k != "enabled"})

    roles: dict[str, RoleConfig] = {}
    for name, raw in (data.get("roles") or {}).items():
        where = f"roles.{name}"
        if name not in ROLES:
            raise ConfigError(f"{where}: unknown role (known: {', '.join(ROLES)})")
        if not isinstance(raw, dict):
            raise ConfigError(f"{where}: expected a table")
        allowed = {"provider", "model", "effort", "fallbacks", "critic", "critic_rounds", "access", "partner",
                   "partner_fallbacks"}
        extra = set(raw) - allowed
        if extra:
            raise ConfigError(f"{where}: unknown key(s) {', '.join(sorted(extra))}")
        primary = _agent({k: raw[k] for k in ("provider", "model", "effort") if k in raw}, where)
        fallbacks_raw = raw.get("fallbacks", [])
        if not isinstance(fallbacks_raw, list):
            raise ConfigError(f"{where}.fallbacks: expected a list")
        fallbacks = [_agent(fb, f"{where}.fallbacks[{i}]") for i, fb in enumerate(fallbacks_raw)]
        critic = _agent(raw["critic"], f"{where}.critic") if "critic" in raw else None
        if critic and name not in ROLES_WITH_CRITIC:
            raise ConfigError(f"{where}.critic: the {name} role has no critic")
        rounds = raw.get("critic_rounds", 2)
        if not isinstance(rounds, int) or isinstance(rounds, bool) or not 1 <= rounds <= 10:
            raise ConfigError(f"{where}.critic_rounds: expected a whole number from 1 to 10")
        access = raw.get("access")
        if access is not None:
            if name not in ROLES_WITH_ACCESS:
                raise ConfigError(f"{where}.access: the {name} role always runs read-only")
            if access not in ACCESS_LEVELS:
                raise ConfigError(f"{where}.access: expected one of {', '.join(ACCESS_LEVELS)}, got {access!r}")
        partner = _agent(raw["partner"], f"{where}.partner") if "partner" in raw else None
        if partner and name != "lead":
            raise ConfigError(f"{where}.partner: only the lead role can work as a pair")
        partner_fb_raw = raw.get("partner_fallbacks", [])
        if not isinstance(partner_fb_raw, list):
            raise ConfigError(f"{where}.partner_fallbacks: expected a list")
        if partner_fb_raw and not partner:
            raise ConfigError(f"{where}.partner_fallbacks: there is no partner to stand in for")
        partner_fallbacks = [_agent(fb, f"{where}.partner_fallbacks[{i}]") for i, fb in enumerate(partner_fb_raw)]
        roles[name] = RoleConfig(name, primary, fallbacks, critic, rounds, access, partner, partner_fallbacks)
    roles = {n: roles[n] for n in ROLES if n in roles}  # canonical order

    raw_h = data.get("handover") or {}
    if not isinstance(raw_h, dict):
        raise ConfigError("handover: expected a table")
    extra = set(raw_h) - {"wrap_up_remaining", "switch_remaining", "windows"}
    if extra:
        raise ConfigError(f"handover: unknown key(s) {', '.join(sorted(extra))}")
    defaults = HandoverRules()
    windows = raw_h.get("windows", defaults.windows)
    if not (isinstance(windows, list) and all(isinstance(w, str) for w in windows)):
        raise ConfigError("handover.windows: expected a list of window ids")
    handover = HandoverRules(
        wrap_up_remaining=parse_fraction(raw_h.get("wrap_up_remaining", defaults.wrap_up_remaining),
                                         "handover.wrap_up_remaining"),
        switch_remaining=parse_fraction(raw_h.get("switch_remaining", defaults.switch_remaining),
                                        "handover.switch_remaining"),
        windows=windows,
    )
    return Config(providers=providers, roles=roles, handover=handover, version=version, path=path)


def find_config(explicit: str | os.PathLike[str] | None = None, cwd: Path | None = None) -> Path | None:
    if explicit:
        return Path(explicit)
    if env := os.environ.get("AGENT_HOPPER_CONFIG"):
        return Path(env)
    local = (cwd or Path.cwd()) / FILE_NAME
    if local.exists():
        return local
    if USER_CONFIG.exists():
        return USER_CONFIG
    return None


def load(path: str | os.PathLike[str] | None = None) -> Config | None:
    """Load the config, or return None when there is none anywhere."""
    found = find_config(path)
    if found is None:
        return None
    try:
        data = tomllib.loads(found.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError(f"{found}: file not found") from None
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{found}: invalid TOML: {exc}") from None
    try:
        return parse(data, found)
    except ConfigError as exc:
        raise ConfigError(f"{found}: {exc}") from None


# ------------------------------------------------------------------ validation

@dataclass(frozen=True)
class Issue:
    level: str  # "error" or "warning"
    where: str
    message: str

    def __str__(self) -> str:
        return f"{self.level}: {self.where}: {self.message}"


def validate(config: Config, providers: dict[str, Any] | None = None) -> list[Issue]:
    """Check the config against the installed provider plugins.

    `providers` maps provider name to an instance; defaults to every
    registered plugin. Each plugin checks its own models and efforts.
    """
    if providers is None:
        from . import registry
        providers = {name: cls() for name, cls in registry.available().items()}

    issues: list[Issue] = []
    err = lambda where, msg: issues.append(Issue("error", where, msg))  # noqa: E731
    warn = lambda where, msg: issues.append(Issue("warning", where, msg))  # noqa: E731

    for name in config.providers:
        if name not in providers:
            err(f"providers.{name}", f"no provider plugin named '{name}' (installed: {', '.join(providers) or 'none'})")
        elif config.providers[name].enabled and not providers[name].is_installed():
            warn(f"providers.{name}", "enabled, but its CLI is not installed on this machine")

    for role in REQUIRED_ROLES:
        if role not in config.roles:
            err(f"roles.{role}", "this role is required")

    enabled = set(config.enabled_providers)
    for role, kind, spec in config.agents():
        where = f"roles.{role}" + ("" if kind == "primary" else f".{kind}")
        if spec.provider not in providers:
            err(where, f"unknown provider '{spec.provider}'")
            continue
        if spec.provider not in enabled:
            err(where, f"provider '{spec.provider}' is not enabled under [providers]")
        for issue in providers[spec.provider].check_agent(spec.model, spec.effort):
            issues.append(Issue(issue.level, where, issue.message))

    for role in config.roles.values():
        where = f"roles.{role.name}"
        if not role.fallbacks and not role.partner:
            warn(where, "no fallbacks: this role cannot hand over when its quota runs out")
        if role.partner:
            if role.partner.provider == role.primary.provider:
                warn(f"{where}.partner", "same provider as the lead: both share one quota, and a model "
                                         "from another company catches different mistakes")
            if role.critic:
                warn(f"{where}.critic", "not used: in a pair, the partner reviews the work")
        for i, fb in enumerate(role.fallbacks):
            if fb.provider == role.primary.provider:
                warn(f"{where}.fallbacks[{i}]", "same provider as the primary, so it shares the same quota")
        for i, fb in enumerate(role.partner_fallbacks):
            if role.partner and fb.provider == role.partner.provider:
                warn(f"{where}.partner_fallbacks[{i}]", "same provider as the partner, so it shares the same quota")
        if role.critic and role.critic.provider == role.primary.provider:
            warn(f"{where}.critic", "same provider as the actor; a different provider catches different mistakes")

    for role in config.roles.values():
        if role.access == "full":
            warn(f"roles.{role.name}.access", "full access: this role's agents may run any command, "
                                               "outside the sandbox on some providers")
    h = config.handover
    if h.switch_remaining > h.wrap_up_remaining:
        err("handover", "switch_remaining must not be above wrap_up_remaining "
                        "(wrap up first, then switch)")
    known_windows = {"five_hour", "weekly"}
    for w in h.windows:
        if w not in known_windows and not w.startswith("weekly_"):
            warn("handover.windows", f"'{w}' is not a standard window id; only providers that report it will use it")
    return issues


# --------------------------------------------------------------------- writing

def _q(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _pct(value: float) -> str:
    return _q(f"{value * 100:g}%")


def render(config: Config) -> str:
    """Serialize to commented TOML. parse(tomllib.loads(render(c))) == c."""
    out = [
        "# agent-hopper setup. Check it with: agent-hopper config check",
        f"version = {config.version}",
        "",
        "# Subscriptions to use. Each name is a provider plugin (agent-hopper providers).",
    ]
    for name, p in config.providers.items():
        out += [f"[providers.{name}]", f"enabled = {'true' if p.enabled else 'false'}"]
        for key, value in p.options.items():
            out.append(f"{key} = {_toml_value(value)}")
        out.append("")

    h = config.handover
    out += [
        "# When a provider's quota is nearly used up, the agent wraps up its work",
        "# and hands it to the role's first fallback whose provider still has quota.",
        "[handover]",
        f"wrap_up_remaining = {_pct(h.wrap_up_remaining)}",
        f"switch_remaining = {_pct(h.switch_remaining)}",
        "windows = [" + ", ".join(_q(w) for w in h.windows) + "]",
        "",
    ]

    for role in config.roles.values():
        about = ("a pair of two models: both think every request through, the first one does the work "
                 "and its partner checks the result") if role.partner else ROLES[role.name]
        out.append(f"# {role.name}: {about}")
        out.append(f"[roles.{role.name}]")
        out.append(f"provider = {_q(role.primary.provider)}")
        if role.primary.model:
            out.append(f"model = {_q(role.primary.model)}")
        if role.primary.effort:
            out.append(f"effort = {_q(role.primary.effort)}")
        if role.fallbacks:
            out.append("fallbacks = [" + ", ".join(fb.to_toml_inline() for fb in role.fallbacks) + "]")
        if role.partner:
            out.append(f"partner = {role.partner.to_toml_inline()}")
        if role.partner_fallbacks:
            out.append("partner_fallbacks = [" + ", ".join(fb.to_toml_inline() for fb in role.partner_fallbacks) + "]")
        if role.critic:
            out.append(f"critic = {role.critic.to_toml_inline()}")
        if role.critic or role.partner:
            out.append(f"critic_rounds = {role.critic_rounds}")
        if role.access:
            out.append(f"access = {_q(role.access)}")
        out.append("")
    return "\n".join(out).rstrip() + "\n"


def _toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        return _q(value)
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(v) for v in value) + "]"
    raise ConfigError(f"cannot write option value {value!r}")
