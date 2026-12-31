"""`agent-hopper configure` (or `init`): build a setup file by asking questions.

Three setups: a lead pair (two strong models that think every request through
together, the recommended one), a team (receptionist, lead, mid, simple), or
your own team (any roles; any of them a pair, handing work to the others).

Everything provider-specific (model lists, recommended models per role) comes
from the provider plugins, so the wizard works for any provider installed.
"""

from __future__ import annotations

from collections.abc import Callable

from .config import (
    ACCESS_LEVELS,
    RECEPTIONIST,
    ROLES,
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

    lead_name = chosen[0]
    if len(active) > 1:
        lead_name = choose(ask, say, "\nWhich subscription leads? (the others take over when it runs out of quota)",
                           [(n, p.display_name) for n, p in active.items()], lead_name)
    if not confirm(ask, say, DETAILS, False):
        return default_config(active, lead=lead_name)

    def pick_provider(prompt: str, default: str) -> Provider:
        while True:
            name = ask(prompt, default).strip() or default
            if name in active:
                return active[name]
            say(f"    '{name}' is not one of: {', '.join(active)}")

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
        if tier != RECEPTIONIST:
            hint = "full lets it run shell commands such as ffmpeg"
            answer = ask(f"    access (read-only / workspace-write / full; empty = run default; {hint})", "").strip()
            if answer and answer not in ACCESS_LEVELS:
                raise ConfigError(f"access must be one of {', '.join(ACCESS_LEVELS)}, got {answer!r}")
            access = answer or None

        critic, rounds = None, 2
        if tier != RECEPTIONIST:
            want = confirm(ask, say, "    add a critic that reviews this role's work?", tier == "lead" and bool(others))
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
    ("custom", "Your own team: roles you name, any of them a pair, handing work to each other."),
)

STRENGTHS = (  # how strong a custom role's agent should be: picks the suggested model
    ("strong", "design, hard problems, reviews (like lead)", "lead"),
    ("medium", "everyday coding (like mid)", "mid"),
    ("light", "mechanical jobs: scripts, commands, small fixes (like simple)", "simple"),
)

ACCESS_HELP = {
    "read-only": "they read files only and change nothing",
    "workspace-write": "they edit files in this folder; Claude asks you before it runs a command",
    "full": "they edit files and run any command without asking (tests, training, ffmpeg)",
    "auto": "they edit files and run commands; Claude Code checks each risky command before it runs "
            "(Codex: as workspace-write)",
}  # in the order they are offered: "auto" came last, so the numbers people know stay


def choose(ask: Ask, say: Say, question: str, options: list[tuple[str, str]], default: str,
           *, free_text: bool = False, recommended: str | None = None) -> str:
    """One choice. In a terminal (an `ask` with a `menu`, terminal.TerminalAsk)
    a menu for the arrow keys; otherwise a numbered list, answered with a
    number, an option's value, or (with free_text) any other value, such as a
    model the list does not know. `recommended` marks that option so."""
    if recommended:
        options = [(v, (f"{label}  (recommended)" if label else "(recommended)") if v == recommended else label)
                   for v, label in options]
    menu = getattr(ask, "menu", None)
    if menu is not None:
        return menu(question, options, default, free_text)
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


def confirm(ask: Ask, say: Say, question: str, default: bool) -> bool:
    """A yes/no question: a two-line menu in a terminal, else y/n."""
    menu = getattr(ask, "confirm", None)
    if menu is not None:
        return menu(question, default)
    return yes(ask(f"{question} (y/n)", "y" if default else "n"))


DETAILS = ("\nThat is all that is needed; everything else gets the suggested setting. Do you want to set the "
           "details yourself too? (models, how hard they think, who takes over when quota runs out, what the agents "
           "may do, review rounds, step limit)")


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


def _pick_subscription(ask: Ask, say: Say, providers: dict[str, Provider], label: str,
                       default: AgentSpec | None, *, quota: dict[str, QuotaReport | None] | None = None,
                       lead: bool = False) -> str:
    names = list(providers)
    fallback_default = next((n for n in names if _usable(n, quota)), names[0])
    return choose(ask, say, f"\n{label}: which subscription?",
                  [(n, _label(providers[n], quota, lead=lead)) for n in names],
                  default.provider if default and default.provider in providers else fallback_default)


def _model_default(provider: Provider, same: AgentSpec | None, tier: str) -> str:
    rec = provider.recommend(tier)
    models = provider.list_models() or []
    return (same.model if same else None) or (rec.model if rec else None) or (models[0].id if models else "")


def _effort_default(provider: Provider, same: AgentSpec | None, model: str, tier: str) -> str:
    rec = provider.recommend(tier)
    info = next((m for m in provider.list_models() or [] if m.id == model), None)
    efforts = list(info.efforts) if info and info.efforts else []
    effort = (same.effort if same and same.model == model else None) or (rec.effort if rec else None) \
        or (info.default_effort if info else None) or (efforts[-1] if efforts else "")
    return efforts[-1] if effort and efforts and effort not in efforts else effort


def _suggested(provider: Provider, old: AgentSpec | None, tier: str) -> AgentSpec:
    """The model and effort without asking: as in the old file, if it used
    this subscription, else what the provider recommends for the tier."""
    same = old if old and old.provider == provider.name else None
    model = _model_default(provider, same, tier)
    return AgentSpec(provider.name, model or None, _effort_default(provider, same, model, tier) or None)


def _pick_model(ask: Ask, say: Say, provider: Provider, label: str, old: AgentSpec | None,
                tier: str = "lead") -> AgentSpec:
    name = provider.name
    same = old if old and old.provider == name else None
    models = provider.list_models() or []
    model_default = _model_default(provider, same, tier)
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
    effort_default = _effort_default(provider, same, model, tier)
    if efforts:
        effort = choose(ask, say, f"{label}: how hard should it think?", [(e, "") for e in efforts], effort_default)
    else:
        effort = ask(f"{label}: effort (empty = the CLI's default)", effort_default or "").strip()
    return AgentSpec(name, model or None, effort or None)


def _pick_agent(ask: Ask, say: Say, providers: dict[str, Provider], label: str,
                default: AgentSpec | None, *, quota: dict[str, QuotaReport | None] | None = None,
                lead: bool = False, tier: str = "lead") -> AgentSpec:
    name = _pick_subscription(ask, say, providers, label, default, quota=quota, lead=lead)
    return _pick_model(ask, say, providers[name], label, default, tier)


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
        if not confirm(ask, say, "Add another fallback after it?", False):
            return picked


PARTNER_WHEN_HELP = [
    ("auto", "the lead decides for each message: small things alone, risky work checked by the partner, hard "
             "problems thought through together"),
    ("always", "every message goes to both models: the most thorough, and it uses the most quota"),
]
PARTNER_WHEN = "auto"  # the suggested one, and the default for a new setup
MAX_TURNS = 200  # suggested turn limit for one headless Claude Code run: a long job, not a runaway one


def _ask_when(ask: Ask, say: Say, name: str, old: RoleConfig | None) -> str:
    return choose(ask, say, f"\nShould every message go to both models, or should {name} decide when to bring in "
                            "its partner?", PARTNER_WHEN_HELP,
                  old.partner_when if old else PARTNER_WHEN, recommended=PARTNER_WHEN)


def _partner_default(others: dict[str, Provider], providers: dict[str, Provider],
                     quota: dict[str, QuotaReport | None] | None) -> str:
    """Another subscription with quota; else any with quota (same provider as
    the lead: shared quota, but it works); else just another one."""
    for name in [*others, *providers]:
        if _usable(name, quota):
            return name
    return next(iter(others))


def guided(providers: dict[str, Provider], ask: Ask, say: Say, current: Config | None = None,
           quota: dict[str, QuotaReport | None] | None = None, suggest_checks: list[str] | None = None) -> Config:
    """The setup questions. `current` (the file being replaced) gives the
    defaults; `quota` (each provider's report, None: unknown) is shown next to
    the subscriptions; `suggest_checks`: test commands the project points to."""
    if not providers:
        raise ConfigError("no provider CLI is installed; install one first, such as Claude Code or Codex "
                          "(see: agent-hopper providers)")
    # Providers that can open their own CLI as the lead (Claude Code, Codex) come first.
    providers = dict(sorted(providers.items(), key=lambda kv: not kv[1].supports_lead_cli))
    say("Subscriptions found on this machine: " + ", ".join(f"{p.display_name} ({n})" for n, p in providers.items()))
    old_lead = current.roles.get("lead") if current else None
    custom_now = bool(current and (current.front or any(n not in ROLES for n in current.roles)
                                     or any(r.partner for n, r in current.roles.items() if n != "lead")))
    setup = choose(ask, say, "\nWhich setup?", list(SETUPS),
                   "custom" if custom_now else "team" if current and "receptionist" in current.roles else "pair")
    if setup == "team":
        say("")
        return interactive(providers, ask, say, quota)
    if setup == "custom":
        return custom(providers, ask, say, current, quota, suggest_checks)
    if len(providers) < 2:
        say("\nOnly one subscription is installed: both members of the pair will use it. "
            "Install a second CLI (such as Codex) for two different models.")

    old_chair = old_lead.primary if old_lead else None
    chair_name = _pick_subscription(ask, say, providers, "Lead (writes the answer and does the work)", old_chair,
                                    quota=quota, lead=True)
    others = {n: p for n, p in providers.items() if n != chair_name} or providers
    old_partner = old_lead.partner if old_lead and old_lead.partner else None
    partner_default = old_partner
    if partner_default is None and chair_name in others:  # one provider only
        partner_default = AgentSpec(chair_name)
    pool = {**others, **providers}  # the other subscription first
    partner_name = _pick_subscription(ask, say, pool, "Partner (thinks it through with the lead and checks the result)",
                                      partner_default or AgentSpec(_partner_default(others, providers, quota)),
                                      quota=quota)
    checks = ask_checks(ask, say, list(old_lead.checks) if old_lead else list(suggest_checks or []))
    detail = confirm(ask, say, DETAILS, False)

    if detail:
        chair = _pick_model(ask, say, providers[chair_name], "Lead", old_chair)
        partner = _pick_model(ask, say, pool[partner_name], "Partner", old_partner)
        lead_fallbacks = pick_fallbacks(ask, say, providers, quota, "the lead",
                                        alone="the partner carries on alone, and takes over the lead's CLI",
                                        current=old_lead.fallbacks if old_lead else None,
                                        avoid=(chair.provider, partner.provider))
        partner_fallbacks = pick_fallbacks(ask, say, providers, quota, "the partner",
                                           alone="the lead carries on alone, without a second opinion",
                                           current=old_lead.partner_fallbacks if old_lead else None,
                                           avoid=(partner.provider, chair.provider))
        when = _ask_when(ask, say, "the lead", old_lead)
        suggested_access = _access_default(None, chair, partner)
        access = choose(ask, say, "\nWhat may the agents do in this project?",
                        [(a, ACCESS_HELP[a]) for a in ACCESS_HELP], _access_default(old_lead, chair, partner),
                        recommended=suggested_access)
        rounds = ask_rounds(ask, say, old_lead.critic_rounds if old_lead else 2)
        max_turns = ask_max_turns(ask, say, old_lead, chair, partner)
    else:
        chair = _suggested(providers[chair_name], old_chair, "lead")
        partner = _suggested(pool[partner_name], old_partner, "lead")
        lead_fallbacks = list(old_lead.fallbacks) if old_lead else []
        partner_fallbacks = list(old_lead.partner_fallbacks) if old_lead else []
        when = old_lead.partner_when if old_lead else PARTNER_WHEN
        access = _access_default(old_lead, chair, partner)
        rounds = old_lead.critic_rounds if old_lead else 2
        max_turns = _max_turns_default(old_lead, chair, partner)

    handover = current.handover if current else HandoverRules()
    used = dict.fromkeys(s.provider for s in [chair, partner, *lead_fallbacks, *partner_fallbacks])
    return Config(providers={n: (current.providers.get(n) if current and n in current.providers else None)
                             or ProviderSettings() for n in used},
                  roles={"lead": RoleConfig("lead", chair, lead_fallbacks, None, rounds, access, partner,
                                            partner_fallbacks, partner_when=when, checks=checks,
                                            max_turns=max_turns)},
                  handover=handover)


def ask_rounds(ask: Ask, say: Say, default: int) -> int:
    while True:
        rounds = ask("\nWhen the partner finds problems in finished work, the lead fixes them and the partner looks "
                     "again. How many such rounds at most? (1-10)", str(default)).strip()
        if rounds.isdigit() and 1 <= int(rounds) <= 10:
            return int(rounds)
        say("  a number from 1 to 10, please")


def _access_default(old: RoleConfig | None, *agents: AgentSpec) -> str:
    """A setting the user made stays. Otherwise "auto" where Claude Code works,
    whose own default is auto mode now; elsewhere "workspace-write", as Codex
    advises: start with the default permissions."""
    if old and old.access:
        return old.access
    return "auto" if any(a.provider == "claude" for a in agents) else "workspace-write"


def _max_turns_default(old: RoleConfig | None, *agents: AgentSpec) -> int | None:
    """Without asking: as in the old file; for a new setup with Claude, MAX_TURNS."""
    if old is not None or not any(a.provider == "claude" for a in agents):
        return old.max_turns if old else None
    return MAX_TURNS


def ask_max_turns(ask: Ask, say: Say, old: RoleConfig | None, *agents: AgentSpec) -> int | None:
    """A turn limit for headless Claude Code runs, where one of the agents is Claude."""
    if not any(a.provider == "claude" for a in agents):
        return old.max_turns if old else None
    default = str(old.max_turns) if old and old.max_turns else (str(MAX_TURNS) if old is None else "none")
    say("\nStep limit. When agent-hopper runs Claude Code on its own (not in the window you type in), it stops a "
        "run after this many steps, so one that goes in circles does not use up your quota. 200 is plenty for "
        "normal work. Type a number, or none for no limit.")
    while True:
        answer = ask("Steps at most", default).strip().lower()
        if answer in ("none", "-", "0"):
            return None
        if answer.isdigit() and 1 <= int(answer) <= 1000:
            return int(answer)
        say("  a number from 1 to 1000, or none")


def ask_checks(ask: Ask, say: Say, default: list[str]) -> list[str]:
    """The commands agent-hopper runs itself after the work (checks.py)."""
    from .checks import split_command
    say("\nHow do you run this project's tests? After the agents change files, agent-hopper runs this command "
        "itself and sends any failure back to them, so that \"it works\" is shown, not just said.\n"
        "Type the command as you would in a terminal, for example: uv run pytest -q\n"
        "Several commands: put ; between them. No tests yet: type none (add them later with: "
        "agent-hopper checks add \"<command>\").")
    if default:
        say("Suggested from your project's files (Enter accepts it): " + "; ".join(default))
    while True:
        answer = ask("Test command", "; ".join(default) if default else "none").strip()
        if answer.lower() in ("", "none", "-"):
            return []
        commands = [c.strip() for c in answer.split(";") if c.strip()]
        try:
            for c in commands:
                split_command(c)
        except ValueError as exc:
            say(f"  {exc}")
            continue
        return commands


# ------------------------------------------------------------- your own team

def _ask_name(ask: Ask, say: Say, taken: list[str], default: str) -> str:
    from .config import ROLE_NAME
    while True:
        name = ask("\nRole name (lowercase, such as architect, coder, video)", default).strip().lower()
        if not ROLE_NAME.match(name):
            say("  lowercase letters, digits, - and _ please, starting with a letter")
        elif name in taken:
            say(f"  there is a {name} role already")
        elif name == RECEPTIONIST:
            say("  the receptionist comes at the end, when you choose who you talk to")
        else:
            return name


def _ask_role(ask: Ask, say: Say, providers: dict[str, Provider], quota, name: str,
              old: RoleConfig | None, suggest_checks: list[str] | None = None,
              details: list[bool] | None = None) -> RoleConfig:
    """One role of your own team. `details` holds the answer to DETAILS,
    asked once for the whole team (empty: not asked yet)."""
    details = [] if details is None else details
    does = ""
    while not does:
        does = ask(f"What does {name} do? One sentence: the others hand it work by what this says",
                   (old.about if old else ROLES.get(name, ""))).strip()
    tier_default = {"lead": "strong", "mid": "medium", "simple": "light"}.get(name, "strong")
    strength = choose(ask, say, f"\nHow strong should {name}'s agent be?", [(v, d) for v, d, _ in STRENGTHS],
                      tier_default)
    tier = next(t for v, _, t in STRENGTHS if v == strength)
    old_primary = old.primary if old else None
    primary_name = _pick_subscription(ask, say, providers, name, old_primary, quota=quota, lead=True)
    paired = confirm(ask, say, f"\nShould {name} work as a pair, with a partner from another subscription that "
                               f"thinks along and checks the result?", bool(old and old.partner))
    old_partner = old.partner if old and old.partner else None
    partner_name = None
    others = {n: p for n, p in providers.items() if n != primary_name} or providers
    pool = {**others, **providers}
    if paired:
        partner_name = _pick_subscription(ask, say, pool, f"{name}'s partner",
                                          old_partner or AgentSpec(_partner_default(others, providers, quota)),
                                          quota=quota)
    if not details:
        details.append(confirm(ask, say, DETAILS, False))
    detail = details[0]

    partner, partner_fallbacks = None, []
    if detail:
        primary = _pick_model(ask, say, providers[primary_name], name, old_primary, tier)
        if partner_name:
            partner = _pick_model(ask, say, pool[partner_name], f"{name}'s partner", old_partner, tier)
        fallbacks = pick_fallbacks(ask, say, providers, quota, name,
                                   alone=("the partner carries on alone" if paired else
                                          "the work waits until its quota is back"),
                                   current=old.fallbacks if old else None, tier=tier,
                                   avoid=(primary.provider, *([partner.provider] if partner else [])))
        if partner:
            partner_fallbacks = pick_fallbacks(ask, say, providers, quota, f"{name}'s partner",
                                               alone=f"{name} carries on alone, without a second opinion",
                                               current=old.partner_fallbacks if old else None, tier=tier,
                                               avoid=(partner.provider, primary.provider))
        when = _ask_when(ask, say, name, old) if partner else "always"
        agents = (primary, *([partner] if partner else []))
        access = choose(ask, say, f"\nWhat may {name} do in your project?",
                        [(a, ACCESS_HELP[a]) for a in ACCESS_HELP], _access_default(old, *agents),
                        recommended=_access_default(None, *agents))
    else:
        primary = _suggested(providers[primary_name], old_primary, tier)
        if partner_name:
            partner = _suggested(pool[partner_name], old_partner, tier)
        fallbacks = list(old.fallbacks) if old else []
        partner_fallbacks = list(old.partner_fallbacks) if old and partner else []
        when = (old.partner_when if old and old.partner else PARTNER_WHEN) if partner else "always"
        agents = (primary, *([partner] if partner else []))
        access = _access_default(old, *agents)
    checks = [] if access == "read-only" else \
        ask_checks(ask, say, list(old.checks) if old else list(suggest_checks or []))
    max_turns = ask_max_turns(ask, say, old, *agents) if detail else _max_turns_default(old, *agents)
    return RoleConfig(name, primary, fallbacks, None, old.critic_rounds if old else 2, access, partner,
                      partner_fallbacks, does=does, partner_when=when, checks=checks, max_turns=max_turns)


def custom(providers: dict[str, Provider], ask: Ask, say: Say, current: Config | None = None,
           quota: dict[str, QuotaReport | None] | None = None, suggest_checks: list[str] | None = None) -> Config:
    """Your own team: roles one by one, who hands work to whom, who you talk to."""
    old_roles = {n: r for n, r in (current.roles.items() if current else []) if n != RECEPTIONIST}
    say("\nAdd your roles one by one. A role is one job in the team, done by one agent or a pair.")
    if old_roles:
        say("Roles in your file now: " + ", ".join(old_roles) + " (type a name to keep its settings as defaults)")
    roles: dict[str, RoleConfig] = {}
    details: list[bool] = []  # asked once, with the first role
    defaults = list(old_roles) or ["lead"]  # only the first new role gets a suggested name
    while True:
        default = next((n for n in defaults if n not in roles), "") if old_roles or not roles else ""
        name = _ask_name(ask, say, list(roles), default)
        roles[name] = _ask_role(ask, say, providers, quota, name, old_roles.get(name), suggest_checks, details)
        if not confirm(ask, say, "\nAdd another role?", any(n not in roles for n in defaults)):
            break

    if len(roles) > 1:
        say("\nWho may hand work to whom? A role that delegates gets a tool to give subtasks to the roles you "
            "list. Circles (a gives to b, b gives back to a) are not allowed.")
        for name, rc in roles.items():
            others = [n for n in roles if n != name]
            old = old_roles.get(name)
            default = ",".join(r for r in (old.delegates_to or []) if r in others) if old and old.delegates_to \
                else (",".join(others) if name == next(iter(roles)) else "")
            while True:
                answer = ask(f"  {name} may hand work to (comma separated: {', '.join(others)}; empty: nobody)",
                             default).strip()
                picked = [r.strip() for r in answer.split(",") if r.strip()]
                wrong = [r for r in picked if r not in others]
                if not wrong:
                    break
                say(f"  not a role here: {', '.join(wrong)}")
            # Nobody is the default for every role but lead, so it is written only for lead.
            rc.delegates_to = picked if picked or name == "lead" else None
        from .config import _delegation_cycle
        while cycle := _delegation_cycle(Config(roles=roles)):
            giver, back = cycle[-2], cycle[-1]
            say(f"  that makes a circle ({' -> '.join(cycle)}), so {giver} no longer hands work to {back}")
            left = [r for r in roles[giver].delegates_to or [] if r != back]
            roles[giver].delegates_to = left if left or giver == "lead" else None

    front_options = [(n, roles[n].about + ("  (a pair)" if roles[n].partner else "")) for n in roles]
    front_options.append((RECEPTIONIST, "a cheap agent that sends each request to the role that fits"))
    old_front = current.front_role() if current else None
    front = choose(ask, say, "\nWho do you talk to when you run agent-hopper?", front_options,
                   old_front if old_front in dict(front_options) else next(iter(roles)))
    if front == RECEPTIONIST:
        old_rec = current.roles.get(RECEPTIONIST) if current else None
        old_spec = old_rec.primary if old_rec else None
        if details and details[0]:
            rec_agent = _pick_agent(ask, say, providers, "The receptionist", old_spec, quota=quota, lead=True,
                                    tier="receptionist")
        else:
            rec_name = _pick_subscription(ask, say, providers, "The receptionist", old_spec, quota=quota, lead=True)
            rec_agent = _suggested(providers[rec_name], old_spec, "receptionist")
        roles = {RECEPTIONIST: RoleConfig(RECEPTIONIST, rec_agent), **roles}

    handover = current.handover if current else HandoverRules()
    used = dict.fromkeys(spec.provider for r in roles.values()
                         for spec in [r.primary, *r.fallbacks, *([r.partner] if r.partner else []),
                                      *r.partner_fallbacks])
    return Config(providers={n: (current.providers.get(n) if current and n in current.providers else None)
                             or ProviderSettings() for n in used},
                  roles=roles, handover=handover, front=front)
