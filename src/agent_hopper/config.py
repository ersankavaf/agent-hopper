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
    partner_when = "auto"   # the lead decides per request; "always" (default): every request

    # Commands agent-hopper runs itself after the role's work (see checks.py).
    checks = ["python3 -m unittest", "ruff check src"]

Roles can have any name. A role says what it is for (`does`), may hand
subtasks to the roles in `delegates_to`, and any role but the receptionist
can be a pair. `[team] front` names the role you talk to:

    [team]
    front = "architect"

    [roles.architect]
    does = "designs, splits the work, reviews results"
    provider = "claude"
    partner = { provider = "codex" }
    delegates_to = ["video"]

    [roles.video]
    does = "ffmpeg and video jobs"
    provider = "claude"
    model = "haiku"
    access = "full"

The built-in names keep their meaning: `receptionist` routes requests to the
other roles, and `lead` delegates to `mid` and `simple` unless it says
otherwise.

Parsing (`parse`) only checks the file's shape. Whether providers, models and
efforts exist is checked by `validate`, which asks the provider plugins.
"""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .checks import split_command

CONFIG_VERSION = 1
FILE_NAME = "agent-hopper.toml"
USER_CONFIG = Path.home() / ".config" / "agent-hopper" / "config.toml"

# Built-in role names and what they are for. Any other name works too; it then
# says what it is for with `does`. Order: the order of summaries and the wizard.
ROLES: dict[str, str] = {
    "receptionist": "talks to the user and routes each request to a role",
    "lead": "finds the problem, designs, splits work, reviews results",
    "mid": "medium-difficulty subtasks",
    "simple": "mechanical subtasks (small code, scripts, commands)",
}
RECEPTIONIST = "receptionist"  # the one role that routes instead of working
LEAD_DELEGATES = ("mid", "simple")  # who `lead` delegates to when it does not say
ROLE_NAME = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
ACCESS_LEVELS = ("read-only", "workspace-write", "auto", "full")  # least to most; same as run.ACCESS_LEVELS
ISOLATION = ("worktree",)

# Actions an agent is refused unless [safety] guard = false: what cannot be
# taken back (lost work, a forced push, a merge) and secrets, including the
# provider CLIs' own sign-ins. Claude Code's permission-rule syntax; they are
# given per session (--settings), never written to the user's settings.
GUARD_RULES = (
    "Read(**/.env)", "Read(**/.env.local)", "Read(**/.env.production)",
    "Read(~/.ssh/**)", "Read(~/.aws/**)", "Read(~/.gnupg/**)",
    "Read(~/.claude/.credentials.json)", "Read(~/.codex/auth.json)",
    "Bash(git reset --hard*)", "Bash(git * --hard*)", "Bash(git clean *)", "Bash(git checkout -- *)",
    "Bash(git stash drop*)", "Bash(git stash clear*)", "Bash(git push --force*)", "Bash(git push -f*)",
    "Bash(git push * --force*)", "Bash(git push * -f*)", "Bash(gh pr merge *)", "Bash(gh api *merge*)",
)
PARTNER_WHEN = ("always", "auto")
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
    partner: AgentSpec | None = None  # a second agent the role thinks with (pair.py)
    partner_fallbacks: list[AgentSpec] = field(default_factory=list)  # who stands in for the partner
    does: str | None = None  # what the role is for; built-in roles have a default (ROLES)
    partner_when: str = "always"  # "always": the partner gets every request; "auto": the role decides per request
    checks: list[str] = field(default_factory=list)  # commands agent-hopper runs after the work (checks.py)
    delegates_to: list[str] | None = None  # roles it may hand subtasks to; None: the default
    max_turns: int | None = None  # the most agent turns of one headless run (Claude Code)
    sandbox: bool = False  # shell commands in Claude Code's OS-level sandbox
    isolation: str | None = None  # "worktree": its subtasks run in a git worktree of their own (worktree.py)
    acceptance: str | None = None  # the user's acceptance tests (a file or folder): agents make them pass, never edit

    def acceptance_rules(self) -> tuple[str, ...]:
        """Permission rules that keep agents from changing the acceptance tests."""
        if not self.acceptance:
            return ()
        target = self.acceptance.strip("/")
        pattern = f"**/{target}/**"
        exact = f"**/{target}"
        return tuple(f"{tool}({p})" for tool in ("Edit", "Write", "NotebookEdit") for p in (exact, pattern))

    @property
    def about(self) -> str:
        return self.does or ROLES.get(self.name, "")


@dataclass
class HandoverRules:
    wrap_up_remaining: float = 0.05
    switch_remaining: float = 0.03
    windows: list[str] = field(default_factory=lambda: ["five_hour", "weekly"])


@dataclass
class Safety:
    guard: bool = True  # refuse GUARD_RULES, plus `deny`
    deny: list[str] = field(default_factory=list)  # more rules of the user's own
    max_parallel: int = 3  # subtasks that may run at the same time, each in its own worktree

    def rules(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys([*(GUARD_RULES if self.guard else ()), *self.deny]))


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
    front: str | None = None  # [team] front: the role you talk to; None: see front_role()
    safety: Safety = field(default_factory=Safety)

    def work_roles(self) -> list[str]:
        """Every role that does work (all but the receptionist), in file order."""
        return [n for n in self.roles if n != RECEPTIONIST]

    def default_role(self) -> str | None:
        """The role for work nobody picked a role for: lead, else the first one."""
        work = self.work_roles()
        return "lead" if "lead" in work else (work[0] if work else None)

    def front_role(self) -> str | None:
        """The role `agent-hopper` opens: [team] front, else the receptionist,
        else lead, else the first role."""
        if self.front:
            return self.front
        for name in (RECEPTIONIST, "lead"):
            if name in self.roles:
                return name
        return next(iter(self.roles), None)

    def delegates(self, role: str) -> list[str]:
        """The roles `role` may hand subtasks to."""
        rc = self.roles.get(role)
        if rc is None or role == RECEPTIONIST:
            return []
        if rc.delegates_to is not None:
            return [r for r in rc.delegates_to if r in self.roles]
        return [r for r in LEAD_DELEGATES if r in self.roles] if role == "lead" else []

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
    unknown = set(data) - {"version", "providers", "roles", "handover", "team", "safety"}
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
        if not ROLE_NAME.match(name):
            raise ConfigError(f"{where}: a role name is lowercase letters, digits, - and _ (up to 32)")
        if not isinstance(raw, dict):
            raise ConfigError(f"{where}: expected a table")
        allowed = {"provider", "model", "effort", "fallbacks", "critic", "critic_rounds", "access", "partner",
                   "partner_fallbacks", "partner_when", "checks", "does", "delegates_to", "max_turns", "sandbox",
                   "isolation", "acceptance"}
        extra = set(raw) - allowed
        if extra:
            raise ConfigError(f"{where}: unknown key(s) {', '.join(sorted(extra))}")
        routes = name == RECEPTIONIST
        primary = _agent({k: raw[k] for k in ("provider", "model", "effort") if k in raw}, where)
        fallbacks_raw = raw.get("fallbacks", [])
        if not isinstance(fallbacks_raw, list):
            raise ConfigError(f"{where}.fallbacks: expected a list")
        fallbacks = [_agent(fb, f"{where}.fallbacks[{i}]") for i, fb in enumerate(fallbacks_raw)]
        critic = _agent(raw["critic"], f"{where}.critic") if "critic" in raw else None
        if critic and routes:
            raise ConfigError(f"{where}.critic: the receptionist has no critic")
        rounds = raw.get("critic_rounds", 2)
        if not isinstance(rounds, int) or isinstance(rounds, bool) or not 1 <= rounds <= 10:
            raise ConfigError(f"{where}.critic_rounds: expected a whole number from 1 to 10")
        access = raw.get("access")
        if access is not None:
            if routes:
                raise ConfigError(f"{where}.access: the receptionist always runs read-only")
            if access not in ACCESS_LEVELS:
                raise ConfigError(f"{where}.access: expected one of {', '.join(ACCESS_LEVELS)}, got {access!r}")
        partner = _agent(raw["partner"], f"{where}.partner") if "partner" in raw else None
        if partner and routes:
            raise ConfigError(f"{where}.partner: the receptionist routes requests; it cannot be a pair")
        partner_fb_raw = raw.get("partner_fallbacks", [])
        if not isinstance(partner_fb_raw, list):
            raise ConfigError(f"{where}.partner_fallbacks: expected a list")
        if partner_fb_raw and not partner:
            raise ConfigError(f"{where}.partner_fallbacks: there is no partner to stand in for")
        partner_fallbacks = [_agent(fb, f"{where}.partner_fallbacks[{i}]") for i, fb in enumerate(partner_fb_raw)]
        when = raw.get("partner_when", "always")
        if when not in PARTNER_WHEN:
            raise ConfigError(f"{where}.partner_when: expected one of {', '.join(PARTNER_WHEN)}, got {when!r}")
        if "partner_when" in raw and not partner:
            raise ConfigError(f"{where}.partner_when: this role has no partner")
        checks = raw.get("checks", [])
        if not (isinstance(checks, list) and all(isinstance(c, str) for c in checks)):
            raise ConfigError(f"{where}.checks: expected a list of commands")
        if checks and routes:
            raise ConfigError(f"{where}.checks: the receptionist does no work to check")
        for i, command in enumerate(checks):
            try:
                split_command(command)
            except ValueError as exc:
                raise ConfigError(f"{where}.checks[{i}]: {exc}") from None
        does = raw.get("does")
        if does is not None and (not isinstance(does, str) or not does.strip()):
            raise ConfigError(f"{where}.does: expected a short sentence")
        delegates_to = raw.get("delegates_to")
        if delegates_to is not None:
            if not (isinstance(delegates_to, list) and all(isinstance(r, str) for r in delegates_to)):
                raise ConfigError(f"{where}.delegates_to: expected a list of role names")
            if routes:
                raise ConfigError(f"{where}.delegates_to: the receptionist routes every request already")
        max_turns = raw.get("max_turns")
        if max_turns is not None and (not isinstance(max_turns, int) or isinstance(max_turns, bool)
                                      or not 1 <= max_turns <= 1000):
            raise ConfigError(f"{where}.max_turns: expected a whole number from 1 to 1000")
        sandbox = raw.get("sandbox", False)
        if not isinstance(sandbox, bool):
            raise ConfigError(f"{where}.sandbox: expected true or false")
        isolation = raw.get("isolation")
        if isolation is not None:
            if isolation not in ISOLATION:
                raise ConfigError(f"{where}.isolation: expected one of {', '.join(ISOLATION)}, got {isolation!r}")
            if routes:
                raise ConfigError(f"{where}.isolation: the receptionist does no work")
        acceptance = raw.get("acceptance")
        if acceptance is not None:
            if routes:
                raise ConfigError(f"{where}.acceptance: the receptionist does no work")
            if not isinstance(acceptance, str) or not acceptance.strip("/ "):
                raise ConfigError(f"{where}.acceptance: expected the path of a file or folder, such as \"tests/acceptance\"")
            parts = Path(acceptance).parts
            if Path(acceptance).is_absolute() or ".." in parts or any(c in acceptance for c in "*?[]"):
                raise ConfigError(f"{where}.acceptance: a path inside the project, without .. or wildcards")
            acceptance = acceptance.strip().rstrip("/")
        roles[name] = RoleConfig(name, primary, fallbacks, critic, rounds, access, partner, partner_fallbacks,
                                 does.strip() if does else None, partner_when=when, checks=list(checks),
                                 delegates_to=list(delegates_to) if delegates_to is not None else None,
                                 max_turns=max_turns, sandbox=sandbox, isolation=isolation, acceptance=acceptance)
    # Built-in roles first in their usual order, then the others as written.
    roles = {**{n: roles[n] for n in ROLES if n in roles}, **{n: r for n, r in roles.items() if n not in ROLES}}

    raw_t = data.get("team") or {}
    if not isinstance(raw_t, dict):
        raise ConfigError("team: expected a table")
    extra = set(raw_t) - {"front"}
    if extra:
        raise ConfigError(f"team: unknown key(s) {', '.join(sorted(extra))}")
    front = raw_t.get("front")
    if front is not None and not isinstance(front, str):
        raise ConfigError("team.front: expected a role name")

    raw_s = data.get("safety") or {}
    if not isinstance(raw_s, dict):
        raise ConfigError("safety: expected a table")
    extra = set(raw_s) - {"guard", "deny", "max_parallel"}
    if extra:
        raise ConfigError(f"safety: unknown key(s) {', '.join(sorted(extra))}")
    guard = raw_s.get("guard", True)
    if not isinstance(guard, bool):
        raise ConfigError("safety.guard: expected true or false")
    deny = raw_s.get("deny", [])
    if not (isinstance(deny, list) and all(isinstance(r, str) and r.strip() for r in deny)):
        raise ConfigError('safety.deny: expected a list of rules such as "Bash(terraform apply*)"')
    for rule in deny:
        if not re.match(r"^[A-Za-z][A-Za-z0-9_]*(\(.+\))?$", rule.strip()):
            raise ConfigError(f"safety.deny: {rule!r} is not a rule: write Tool(pattern), e.g. \"Bash(make deploy*)\"")
    max_parallel = raw_s.get("max_parallel", 3)
    if not isinstance(max_parallel, int) or isinstance(max_parallel, bool) or not 1 <= max_parallel <= 16:
        raise ConfigError("safety.max_parallel: expected a whole number from 1 to 16")
    safety = Safety(guard, [r.strip() for r in deny], max_parallel)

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
    return Config(providers=providers, roles=roles, handover=handover, version=version, path=path, front=front,
                  safety=safety)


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


def _delegation_cycle(config: Config) -> list[str] | None:
    """A circle of delegation (a -> b -> a), or None."""
    state: dict[str, int] = {}  # 1: on the current path, 2: done
    path: list[str] = []

    def visit(role: str) -> list[str] | None:
        state[role] = 1
        path.append(role)
        for nxt in config.delegates(role):
            if state.get(nxt) == 1:
                return path[path.index(nxt):] + [nxt]
            if state.get(nxt) is None and (found := visit(nxt)):
                return found
        path.pop()
        state[role] = 2
        return None

    for role in config.roles:
        if state.get(role) is None and (found := visit(role)):
            return found
    return None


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

    if not config.work_roles():
        err("roles", "add at least one role that does the work (such as [roles.lead])")
    if config.front is not None and config.front not in config.roles:
        err("team.front", f"no role named '{config.front}' (roles: {', '.join(config.roles) or 'none'})")
    for name, rc in config.roles.items():
        if name not in ROLES and not rc.does and name != RECEPTIONIST:
            warn(f"roles.{name}.does", "say what this role is for: the receptionist and the roles that "
                                       "delegate to it pick it by this sentence")
        for target in rc.delegates_to or []:
            if target == name:
                err(f"roles.{name}.delegates_to", "a role cannot delegate to itself")
            elif target == RECEPTIONIST:
                err(f"roles.{name}.delegates_to", "the receptionist does no work; delegate to a working role")
            elif target not in config.roles:
                err(f"roles.{name}.delegates_to", f"no role named '{target}'")
    cycle = _delegation_cycle(config)
    if cycle:
        err("roles", "roles delegate to each other in a circle: " + " -> ".join(cycle))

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
        where = f"roles.{role.name}"
        if role.access == "full":
            warn(f"{where}.access", "full access: this role's agents may run any command, "
                                    "outside the sandbox on some providers" +
                 ("" if config.safety.guard else ", and [safety] guard is off"))
        agents = [role.primary, *role.fallbacks, *([role.partner] if role.partner else []), *role.partner_fallbacks]
        if role.sandbox and not any(a.provider == "claude" for a in agents):
            warn(f"{where}.sandbox", "only Claude Code has this sandbox; Codex sandboxes every run below full "
                                     "access on its own")
        if role.access == "auto" and not any(a.provider == "claude" for a in agents):
            warn(f"{where}.access", "auto works like workspace-write here: only Claude Code has an auto mode")
        if role.isolation and role.partner:
            err(f"{where}.isolation", "a pair keeps its state in the project, so it cannot work in a worktree yet")
        if role.isolation and not any(role.name in config.delegates(r) for r in config.roles):
            warn(f"{where}.isolation", "nobody delegates to this role, and only subtasks run in a worktree")
        if role.acceptance and config.path and not (Path(config.path).parent / role.acceptance).exists():
            warn(f"{where}.acceptance", f"{role.acceptance} does not exist yet; write the acceptance tests first")
        if any(a.effort == "max" for a in agents):
            warn(where, "effort max tends to overthink everyday work; xhigh or high is usually better")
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

    if config.front is not None:
        out += ["# The role you talk to when you run agent-hopper.", "[team]", f"front = {_q(config.front)}", ""]

    s = config.safety
    if s != Safety():
        out += ["# What agents are refused (see the README: Safety).", "[safety]"]
        if not s.guard:
            out.append("guard = false")
        if s.deny:
            out.append("deny = [" + ", ".join(_q(r) for r in s.deny) + "]")
        if s.max_parallel != Safety().max_parallel:
            out.append(f"max_parallel = {s.max_parallel}")
        out.append("")

    for role in config.roles.values():
        about = role.about
        if role.partner:
            about = (about + "; " if about else "") + (
                "a pair of two models: the first decides which requests its partner joins"
                if role.partner_when == "auto" else
                "a pair of two models: both think every request through, the first does the work, its partner checks it")
        if about:
            out.append(f"# {role.name}: {about}")
        out.append(f"[roles.{role.name}]")
        if role.does:
            out.append(f"does = {_q(role.does)}")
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
        if role.partner and role.partner_when != "always":
            out.append(f"partner_when = {_q(role.partner_when)}")
        if role.critic:
            out.append(f"critic = {role.critic.to_toml_inline()}")
        if role.critic or role.partner:
            out.append(f"critic_rounds = {role.critic_rounds}")
        if role.access:
            out.append(f"access = {_q(role.access)}")
        if role.checks:
            out.append("checks = [" + ", ".join(_q(c) for c in role.checks) + "]")
        if role.delegates_to is not None:
            out.append("delegates_to = [" + ", ".join(_q(r) for r in role.delegates_to) + "]")
        if role.max_turns is not None:
            out.append(f"max_turns = {role.max_turns}")
        if role.sandbox:
            out.append("sandbox = true")
        if role.isolation:
            out.append(f"isolation = {_q(role.isolation)}")
        if role.acceptance:
            out.append(f"acceptance = {_q(role.acceptance)}")
        out.append("")
    return "\n".join(out).rstrip() + "\n"


def set_checks(path: Path, role: str, commands: list[str]) -> None:
    """Write `checks = [...]` into [roles.<role>] of the file at `path`,
    keeping its other lines and comments as they are. The old file is kept as
    <name>.bak. ConfigError when it cannot be done safely."""
    for i, command in enumerate(commands):
        try:
            split_command(command)
        except ValueError as exc:
            raise ConfigError(f"checks[{i}]: {exc}") from None
    path = Path(path)
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    header = re.compile(rf"^\s*\[\s*roles\.{re.escape(role)}\s*\]\s*(#.*)?$")
    start = next((i for i, line in enumerate(lines) if header.match(line)), None)
    if start is None:
        raise ConfigError(f"{path}: no [roles.{role}] table to add checks to")
    end = next((i for i in range(start + 1, len(lines)) if lines[i].lstrip().startswith("[")), len(lines))
    new = "checks = [" + ", ".join(_q(c) for c in commands) + "]"
    at = next((i for i in range(start + 1, end) if re.match(r"^\s*checks\s*=", lines[i])), None)
    if at is not None:
        if not lines[at].split("#")[0].rstrip().endswith("]"):
            raise ConfigError(f"{path}: the checks of [roles.{role}] span several lines; change them by hand")
        lines[at] = new
    else:
        last = end
        while last > start + 1 and not lines[last - 1].strip():
            last -= 1  # before the blank lines that end the table
        lines.insert(last, new)
    out = "\n".join(lines) + ("\n" if text.endswith("\n") or not text else "")
    try:
        parsed = parse(tomllib.loads(out), path)
    except (tomllib.TOMLDecodeError, ConfigError) as exc:
        raise ConfigError(f"{path}: adding the checks would break the file ({exc}); change it by hand") from None
    if parsed.roles[role].checks != commands:
        raise ConfigError(f"{path}: could not add the checks safely; change the file by hand")
    path.with_name(path.name + ".bak").write_text(text, encoding="utf-8")
    path.write_text(out, encoding="utf-8")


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
