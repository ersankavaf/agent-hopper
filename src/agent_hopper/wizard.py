"""`agent-hopper init`: build a setup file, interactively or from defaults.

Everything provider-specific (model lists, recommended models per role) comes
from the provider plugins, so the wizard works for any provider installed.
"""

from __future__ import annotations

from collections.abc import Callable

from .config import (
    ACCESS_LEVELS,
    ROLES,
    ROLES_WITH_ACCESS,
    ROLES_WITH_CRITIC,
    AgentSpec,
    Config,
    ConfigError,
    HandoverRules,
    ProviderSettings,
    RoleConfig,
    parse_fraction,
)
from .providers.base import Provider

Ask = Callable[[str, str], str]  # (prompt, default) -> answer; empty answer means default
Say = Callable[[str], None]


def _spec(provider: Provider, tier: str) -> AgentSpec:
    rec = provider.recommend(tier)
    return AgentSpec(provider.name, rec.model if rec else None, rec.effort if rec else None)


def default_config(providers: dict[str, Provider], lead: str | None = None) -> Config:
    """A complete, sensible config from whatever providers are available.

    The lead provider runs every role; each other provider becomes a fallback
    for every role, and the lead gets a critic from another provider.
    """
    if not providers:
        raise ConfigError("no providers available to build a config from")
    names = list(providers)
    lead = lead or names[0]
    others = [n for n in names if n != lead]

    roles: dict[str, RoleConfig] = {}
    for tier in ROLES:
        roles[tier] = RoleConfig(
            name=tier,
            primary=_spec(providers[lead], tier),
            fallbacks=[_spec(providers[o], tier) for o in others],
            critic=_spec(providers[others[0]], tier) if tier == "lead" and others else None,
        )
    return Config(providers={n: ProviderSettings() for n in names}, roles=roles)


# ----------------------------------------------------------------- interactive

def _choose_model(provider: Provider, tier: str, ask: Ask, say: Say) -> AgentSpec:
    rec = provider.recommend(tier)
    models = provider.list_models() or []
    if models:
        say(f"    models for {provider.name}:")
        for i, m in enumerate(models, 1):
            say(f"      {i}. {m.id:<18} {m.description}")
    answer = ask("    model (number or name)", rec.model if rec and rec.model else "")
    model = answer.strip() or None
    if model and model.isdigit() and 1 <= int(model) <= len(models):
        model = models[int(model) - 1].id

    info = next((m for m in models if m.id == model), None)
    efforts = info.efforts if info else ()
    default_effort = (rec.effort if rec and (not efforts or rec.effort in efforts) else None) \
        or (info.default_effort if info else None) or ""
    hint = f" ({', '.join(efforts)})" if efforts else ""
    effort = ask(f"    effort{hint}", default_effort).strip() or None
    return AgentSpec(provider.name, model, effort)


def _yes(answer: str) -> bool:
    return answer.strip().lower() in ("y", "yes", "e", "evet")


def interactive(providers: dict[str, Provider], ask: Ask, say: Say) -> Config:
    if not providers:
        raise ConfigError("no provider is installed; install a provider CLI first (agent-hopper providers)")

    say("Providers found on this machine: " + ", ".join(providers))
    chosen_raw = ask("Which subscriptions should agent-hopper use? (comma separated)", ",".join(providers))
    chosen = [n.strip() for n in chosen_raw.split(",") if n.strip()]
    unknown = [n for n in chosen if n not in providers]
    if unknown or not chosen:
        raise ConfigError(f"unknown provider(s): {', '.join(unknown) or '(none chosen)'}")
    active = {n: providers[n] for n in chosen}

    def pick_provider(prompt: str, default: str) -> Provider:
        while True:
            name = ask(prompt, default).strip() or default
            if name in active:
                return active[name]
            say(f"    '{name}' is not one of: {', '.join(active)}")

    lead_name = chosen[0]
    defaults = default_config(active, lead=lead_name)
    roles: dict[str, RoleConfig] = {}
    for tier, purpose in ROLES.items():
        say(f"\n[{tier}] {purpose}")
        provider = pick_provider("    provider", lead_name)
        if tier == "lead":
            lead_name = provider.name
        primary = _choose_model(provider, tier, ask, say)

        others = [p for n, p in active.items() if n != provider.name]
        fallbacks = [_spec(p, tier) for p in others]
        if fallbacks:
            say("    fallbacks when quota runs low: " + "; ".join(f.describe() for f in fallbacks))
            if not _yes(ask("    use these fallbacks? (y/n)", "y")):
                fallbacks = []

        access = None
        if tier in ROLES_WITH_ACCESS:
            hint = "full lets it run shell commands such as ffmpeg"
            answer = ask(f"    access (read-only / workspace-write / full; empty = run default; {hint})", "").strip()
            if answer and answer not in ACCESS_LEVELS:
                raise ConfigError(f"access must be one of {', '.join(ACCESS_LEVELS)}, got {answer!r}")
            access = answer or None

        critic, rounds = None, 2
        if tier in ROLES_WITH_CRITIC:
            want = _yes(ask("    add a critic that reviews this role's work? (y/n)",
                            "y" if tier == "lead" and others else "n"))
            if want:
                critic_provider = pick_provider("    critic provider", (others[0] if others else provider).name)
                critic = _choose_model(critic_provider, tier, ask, say)
                rounds_raw = ask("    max review rounds (1-10)", "2").strip() or "2"
                if not rounds_raw.isdigit() or not 1 <= int(rounds_raw) <= 10:
                    raise ConfigError(f"review rounds must be a number from 1 to 10, got {rounds_raw!r}")
                rounds = int(rounds_raw)
        roles[tier] = RoleConfig(tier, primary, fallbacks, critic, rounds, access)

    say("\n[handover]")
    h = defaults.handover
    wrap = parse_fraction(ask("    start wrapping up when this much quota is left", f"{h.wrap_up_remaining:.0%}"),
                          "wrap_up_remaining")
    switch = parse_fraction(ask("    hand over when this much is left", f"{h.switch_remaining:.0%}"),
                            "switch_remaining")
    return Config(providers={n: ProviderSettings() for n in active}, roles=roles,
                  handover=HandoverRules(wrap_up_remaining=wrap, switch_remaining=switch, windows=h.windows))
