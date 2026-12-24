"""`agent-hopper configure` (or `init`): build a setup file by asking questions.

Two setups: a lead pair (two strong models that think every request through
together, the recommended one) or a team (receptionist, lead, mid, simple).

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
from .quota import QuotaReport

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


def yes(answer: str) -> bool:
    return answer.strip().lower() in ("y", "yes", "e", "evet")


def interactive(providers: dict[str, Provider], ask: Ask, say: Say,
                quota: dict[str, QuotaReport | None] | None = None) -> Config:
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
        suggested = [_spec(p, tier) for p in others]
        fallbacks = pick_fallbacks(ask, say, active, quota, f"the {tier} agent",
                                   alone="the work waits until its quota is back",
                                   suggested=suggested, tier=tier, avoid=(provider.name,))

        access = None
        if tier in ROLES_WITH_ACCESS:
            hint = "full lets it run shell commands such as ffmpeg"
            answer = ask(f"    access (read-only / workspace-write / full; empty = run default; {hint})", "").strip()
            if answer and answer not in ACCESS_LEVELS:
                raise ConfigError(f"access must be one of {', '.join(ACCESS_LEVELS)}, got {answer!r}")
            access = answer or None

        critic, rounds = None, 2
        if tier in ROLES_WITH_CRITIC:
            want = yes(ask("    add a critic that reviews this role's work? (y/n)",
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


# ------------------------------------------------------------ guided setup

SETUPS = (
    ("pair", "Lead pair (recommended): you talk to one lead made of two strong models. Both think "
             "every request through, check each other, and one does the work."),
    ("team", "Team: a cheap receptionist routes each request to a lead, mid or simple agent."),
)

ACCESS_HELP = {
    "read-only": "may read files, never change them",
    "workspace-write": "may edit files in the project folder (asks before other commands)",
    "full": "may run any command (tests, training, ffmpeg) without asking",
}


def choose(ask: Ask, say: Say, question: str, options: list[tuple[str, str]], default: str,
           *, free_text: bool = False) -> str:
    """A numbered question. The answer is a number, an option's value, or
    (with free_text) any other value, such as a model the list does not know."""
    say(question)
    for i, (value, label) in enumerate(options, 1):
        mark = "*" if value == default else " "
        say(f"  {mark}{i}. {value}" + (f"  - {label}" if label else ""))
    hint = "number" + (", name or your own" if free_text else " or name")
    while True:
        answer = ask(f"  choose ({hint})", default).strip() or default
        if answer.isdigit():
            if 1 <= int(answer) <= len(options):
                return options[int(answer) - 1][0]
            say(f"  pick a number from 1 to {len(options)}")
            continue
        if answer in (v for v, _ in options) or (free_text and answer):
            return answer
        say(f"  '{answer}' is not one of the choices")


def _status(name: str, quota: dict[str, QuotaReport | None] | None) -> str:
    """How a subscription stands right now, for the choices: quota left, out
    of quota, or unknown (often: not signed in)."""
    if quota is None:
        return ""
    report = quota.get(name)
    if report is None:
        return "  [quota unknown]"
    if not report.ok:
        reason = " ".join((report.error or "").split())
        return f"  [quota unknown: {reason[:60]}{'...' if len(reason) > 60 else ''}]"
    used = report.max_used
    full = [w for w in report.windows if w.used >= 1]
    if report.blocked and not full and report.note:  # not a quota window: no plan, not signed in, ...
        return f"  [not available: {report.note}]"
    if report.blocked or full:
        resets = [w.resets_at for w in full if w.resets_at]
        when = f", back {min(resets).astimezone().strftime('%b %d %H:%M')}" if resets else ""
        return f"  [out of quota{when}]"
    return f"  [{used:.0%} of quota used]" if used is not None else "  [signed in]"


def _usable(name: str, quota: dict[str, QuotaReport | None] | None) -> bool:
    status = _status(name, quota)
    return "out of quota" not in status and "not available" not in status


def _label(provider: Provider, quota: dict[str, QuotaReport | None] | None = None, *, lead: bool = False) -> str:
    note = "" if provider.supports_lead_cli or not lead else \
        "  (no own CLI as the lead: you talk to it through agent-hopper chat)"
    return provider.display_name + _status(provider.name, quota) + note


def _pick_agent(ask: Ask, say: Say, providers: dict[str, Provider], label: str,
                default: AgentSpec | None, *, quota: dict[str, QuotaReport | None] | None = None,
                lead: bool = False, tier: str = "lead") -> AgentSpec:
    names = list(providers)
    fallback_default = next((n for n in names if _usable(n, quota)), names[0])
    name = choose(ask, say, f"\n{label}: which subscription?",
                  [(n, _label(providers[n], quota, lead=lead)) for n in names],
                  default.provider if default and default.provider in providers else fallback_default)
    provider = providers[name]
    rec = provider.recommend(tier)
    same = default if default and default.provider == name else None
    models = provider.list_models() or []
    model_default = (same.model if same else None) or (rec.model if rec else None) or (models[0].id if models else "")
    options = [(m.id, m.description or m.display_name) for m in models]
    if model_default and model_default not in (v for v, _ in options):
        options.insert(0, (model_default, "current setting"))
    if options:
        model = choose(ask, say, f"{label}: which model? (any model name the CLI accepts works too)",
                       options, model_default, free_text=True)
    else:
        model = ask(f"{label}: model (empty = the CLI's default)", model_default or "").strip()
    info = next((m for m in models if m.id == model), None)
    efforts = list(info.efforts) if info and info.efforts else []
    effort_default = (same.effort if same and same.model == model else None) or (rec.effort if rec else None) \
        or (info.default_effort if info else None) or (efforts[-1] if efforts else "")
    if effort_default and efforts and effort_default not in efforts:
        effort_default = efforts[-1]
    if efforts:
        effort = choose(ask, say, f"{label}: how hard should it think?", [(e, "") for e in efforts], effort_default)
    else:
        effort = ask(f"{label}: effort (empty = the CLI's default)", effort_default or "").strip()
    return AgentSpec(name, model or None, effort or None)


def pick_fallbacks(ask: Ask, say: Say, providers: dict[str, Provider],
                   quota: dict[str, QuotaReport | None] | None, who: str, *, alone: str,
                   current: list[AgentSpec] | None = None, suggested: list[AgentSpec] | None = None,
                   tier: str = "lead", avoid: tuple[str, ...] = ()) -> list[AgentSpec]:
    """Who takes over, in order, when `who` runs out of quota. `alone` says
    what happens with no fallback; `current` (from the old file) or
    `suggested` is offered as it is. `avoid`: providers already in use (the
    one that ran out first); they are listed last, since a fallback on them
    shares their quota."""
    options = [("none", f"no fallback: {alone}")]
    default = "none"
    if current:
        options.insert(0, ("keep", "as now: " + "; ".join(f.describe() for f in current)))
        default = "keep"
    elif suggested:
        options.insert(0, ("suggested", "; ".join(f.describe() for f in suggested)))
        default = "suggested"
    options.append(("choose", "choose them yourself, in order"))
    answer = choose(ask, say, f"\nWhen {who} runs out of quota, who takes over?", options, default)
    if answer == "keep":
        return list(current or [])
    if answer == "suggested":
        return list(suggested or [])
    if answer == "none":
        return []
    rank = {name: len(avoid) - i for i, name in enumerate(avoid)}  # the first one goes very last
    ordered = dict(sorted(providers.items(), key=lambda kv: rank.get(kv[0], 0)))
    picked: list[AgentSpec] = []
    while True:
        picked.append(_pick_agent(ask, say, ordered, f"Fallback {len(picked) + 1} for {who}", None,
                                  quota=quota, tier=tier))
        if not yes(ask("Add another fallback after it? (y/n)", "n")):
            return picked


def _partner_default(others: dict[str, Provider], providers: dict[str, Provider],
                     quota: dict[str, QuotaReport | None] | None) -> str:
    """Another subscription with quota; else any with quota (same provider as
    the lead: shared quota, but it works); else just another one."""
    for name in [*others, *providers]:
        if _usable(name, quota):
            return name
    return next(iter(others))


def guided(providers: dict[str, Provider], ask: Ask, say: Say, current: Config | None = None,
           quota: dict[str, QuotaReport | None] | None = None) -> Config:
    """The setup questions. `current` (the file being replaced) gives the
    defaults; `quota` (each provider's report, None: unknown) is shown next to
    the subscriptions."""
    if not providers:
        raise ConfigError("no provider CLI is installed; install one first, such as Claude Code or Codex "
                          "(see: agent-hopper providers)")
    # Providers that can open their own CLI as the lead (Claude Code, Codex) come first.
    providers = dict(sorted(providers.items(), key=lambda kv: not kv[1].supports_lead_cli))
    say("Subscriptions found on this machine: " + ", ".join(f"{p.display_name} ({n})" for n, p in providers.items()))
    old_lead = current.roles.get("lead") if current else None
    setup = choose(ask, say, "\nWhich setup?", list(SETUPS),
                   "team" if current and "receptionist" in current.roles else "pair")
    if setup == "team":
        say("")
        return interactive(providers, ask, say, quota)
    if len(providers) < 2:
        say("\nOnly one subscription is installed: both members of the pair will use it. "
            "Install a second CLI (such as Codex) for two different models.")

    chair = _pick_agent(ask, say, providers, "Lead (writes the answer and does the work)",
                        old_lead.primary if old_lead else None, quota=quota, lead=True)
    others = {n: p for n, p in providers.items() if n != chair.provider} or providers
    partner_default = old_lead.partner if old_lead and old_lead.partner else None
    if partner_default is None and chair.provider in others:  # one provider only
        partner_default = chair
    partner = _pick_agent(ask, say, {**others, **providers},  # the other subscription first
                          "Partner (thinks it through with the lead and checks the result)",
                          partner_default or AgentSpec(_partner_default(others, providers, quota)), quota=quota)
    lead_fallbacks = pick_fallbacks(ask, say, providers, quota, "the lead",
                                    alone="the partner carries on alone, and takes over the lead's CLI",
                                    current=old_lead.fallbacks if old_lead else None, avoid=(chair.provider, partner.provider))
    partner_fallbacks = pick_fallbacks(ask, say, providers, quota, "the partner",
                                       alone="the lead carries on alone, without a second opinion",
                                       current=old_lead.partner_fallbacks if old_lead else None,
                                       avoid=(partner.provider, chair.provider))

    access = choose(ask, say, "\nWhat may they do in your project?",
                    [(a, ACCESS_HELP[a]) for a in ACCESS_LEVELS],
                    (old_lead.access if old_lead and old_lead.access else "workspace-write"))
    rounds_default = str(old_lead.critic_rounds if old_lead else 2)
    while True:
        rounds = ask("\nHow many times may the partner send the work back for fixes? (1-10)", rounds_default).strip()
        if rounds.isdigit() and 1 <= int(rounds) <= 10:
            break
        say("  a number from 1 to 10, please")

    handover = current.handover if current else HandoverRules()
    used = dict.fromkeys(s.provider for s in [chair, partner, *lead_fallbacks, *partner_fallbacks])
    return Config(providers={n: (current.providers.get(n) if current and n in current.providers else None)
                             or ProviderSettings() for n in used},
                  roles={"lead": RoleConfig("lead", chair, lead_fallbacks, None, int(rounds), access, partner,
                                            partner_fallbacks)},
                  handover=handover)
