"""Command line: `agent-hopper providers`, `agent-hopper quota`."""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from pathlib import Path

from . import __version__, registry, wizard
from . import config as config_mod
from . import delegate as delegate_mod
from . import handover as handover_mod
from . import review as review_mod
from . import router as router_mod
from . import run as run_mod
from .quota import QuotaReport


def _human_delta(when: datetime, now: datetime) -> str:
    minutes = int((when - now).total_seconds() // 60)
    if minutes < 0:
        return "passed"
    days, rem = divmod(minutes, 1440)
    hours, mins = divmod(rem, 60)
    if days:
        return f"in {days}d {hours}h"
    if hours:
        return f"in {hours}h {mins:02d}m"
    return f"in {mins}m"


def _format_reset(when: datetime | None, now: datetime) -> str:
    if when is None:
        return "?"
    local = when.astimezone()
    stamp = local.strftime("%H:%M") if local.date() == now.astimezone().date() else local.strftime("%b %d %H:%M")
    return f"{stamp} ({_human_delta(when, now)})"


def _bar(used: float, width: int = 10) -> str:
    filled = round(used * width)
    return "#" * filled + "." * (width - filled)


def _print_table(reports: list[QuotaReport]) -> None:
    now = datetime.now(timezone.utc)
    rows = [("PROVIDER", "WINDOW", "USED", "", "RESETS", "")]
    for rep in reports:
        if not rep.ok:
            rows.append((rep.provider, "-", "-", "", "-", f"ERROR: {rep.error}"))
            continue
        if not rep.windows:
            rows.append((rep.provider, "-", "-", "", "-",
                         ("BLOCKED" if rep.blocked else "no limits reported") + (f": {rep.note}" if rep.note else "")))
            continue
        for i, w in enumerate(rep.windows):
            note = "BLOCKED" if rep.blocked and i == 0 else ""
            rows.append((rep.provider if i == 0 else "", w.label, f"{w.used * 100:.0f}%",
                         _bar(w.used), _format_reset(w.resets_at, now), note))
    widths = [max(len(r[c]) for r in rows) for c in range(len(rows[0]) - 1)]
    for r in rows:
        print("  ".join(cell.ljust(widths[c]) for c, cell in enumerate(r[:-1])) + ("  " + r[-1] if r[-1] else ""))


def cmd_providers(args: argparse.Namespace) -> int:
    providers = registry.available()
    if args.json:
        print(json.dumps([{"name": n, "display_name": c.display_name, "installed": c().is_installed(),
                           "module": c.__module__} for n, c in providers.items()], indent=2))
        return 0
    for name, cls in providers.items():
        mark = "installed" if cls().is_installed() else "not installed"
        print(f"{name:<10} {cls.display_name:<22} {mark}")
    return 0


def _load_config(args: argparse.Namespace) -> config_mod.Config | None:
    try:
        return config_mod.load(args.config)
    except config_mod.ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        raise SystemExit(2)


def cmd_quota(args: argparse.Namespace) -> int:
    available = registry.available()
    cfg = _load_config(args)
    if args.providers:
        names = args.providers
    elif cfg and cfg.enabled_providers:
        names = cfg.enabled_providers
    else:
        names = [n for n, c in available.items() if c().is_installed()]
    if not names:
        print("no installed providers found (try: agent-hopper providers)", file=sys.stderr)
        return 1

    instances = []
    for name in names:
        try:
            instances.append(registry.get(name)())
        except registry.ProviderLoadError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2

    with ThreadPoolExecutor(max_workers=len(instances)) as pool:
        reports = list(pool.map(lambda p: p.read_quota(allow_spend=args.allow_spend), instances))

    if args.json:
        print(json.dumps([r.to_dict() for r in reports], indent=2))
    else:
        _print_table(reports)
        if args.verbose:
            for r in reports:
                print(f"  {r.provider}: source = {r.source}")
    return 0 if any(r.ok for r in reports) else 1


def _installed_providers() -> dict:
    return {n: c() for n, c in registry.available().items() if c().is_installed()}


def _print_issues(issues: list[config_mod.Issue]) -> None:
    for issue in issues:
        print(f"  {issue}")


def cmd_init(args: argparse.Namespace) -> int:
    target = Path(args.path) if args.path else (config_mod.USER_CONFIG if args.user else Path(config_mod.FILE_NAME))
    if target.exists() and not args.force:
        print(f"error: {target} already exists (use --force to overwrite)", file=sys.stderr)
        return 2
    providers = _installed_providers()
    try:
        if args.defaults:
            cfg = wizard.default_config(providers, lead=args.lead)
        else:
            def ask(prompt: str, default: str) -> str:
                answer = input(f"{prompt} [{default}]: " if default else f"{prompt}: ")
                return answer if answer.strip() else default
            cfg = wizard.interactive(providers, ask, print)
    except config_mod.ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except (EOFError, KeyboardInterrupt):
        print("\naborted, nothing written", file=sys.stderr)
        return 130

    issues = config_mod.validate(cfg, providers)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(config_mod.render(cfg), encoding="utf-8")
    print(f"wrote {target}")
    _print_issues(issues)
    return 1 if any(i.level == "error" for i in issues) else 0


def _summary(cfg: config_mod.Config) -> None:
    print(f"config: {cfg.path}")
    print(f"providers: {', '.join(cfg.enabled_providers) or 'none enabled'}")
    h = cfg.handover
    print(f"handover: wrap up at {h.wrap_up_remaining:.0%} left, switch at {h.switch_remaining:.0%} left "
          f"({', '.join(h.windows)})")
    for role in cfg.roles.values():
        print(f"\n{role.name:<13} {role.primary.describe()}")
        for fb in role.fallbacks:
            print(f"  fallback    {fb.describe()}")
        if role.critic:
            print(f"  critic      {role.critic.describe()}  (max {role.critic_rounds} rounds)")
        if role.name in config_mod.ROLES_WITH_ACCESS:
            print(f"  access      {role.access or f'run default ({config_mod.DEFAULT_ACCESS} unless --access)'}")


def cmd_config(args: argparse.Namespace) -> int:
    if args.action == "path":
        found = config_mod.find_config(args.config)
        print(found if found else f"no config (create one with: agent-hopper init)")
        return 0 if found else 1
    cfg = _load_config(args)
    if cfg is None:
        print("no config found; create one with: agent-hopper init", file=sys.stderr)
        return 1
    if args.action == "show":
        _summary(cfg)
        return 0
    issues = config_mod.validate(cfg)
    if not issues:
        print(f"{cfg.path}: ok")
        return 0
    print(f"{cfg.path}:")
    _print_issues(issues)
    return 1 if any(i.level == "error" for i in issues) else 0


EXIT_QUOTA = 3  # `run` exit code when the provider's quota ran out


def _agent_for_run(args: argparse.Namespace) -> config_mod.AgentSpec:
    return config_mod.AgentSpec(args.provider, args.model, args.effort)


def _print_event(event: run_mod.AgentEvent) -> None:
    if event.kind == run_mod.SESSION:
        print(f"· session {event.data.get('session_id')}" +
              (f" ({event.data['model']})" if event.data.get("model") else ""), file=sys.stderr)
    elif event.kind == run_mod.TOOL_CALL:
        print(f"→ {event.text[:200]}", file=sys.stderr)
    elif event.kind == run_mod.TOOL_RESULT:
        mark = "✓" if event.data.get("ok", True) else "✗"
        first = event.text.strip().splitlines()[0][:160] if event.text.strip() else ""
        print(f"  {mark} {first}", file=sys.stderr)
    elif event.kind == run_mod.QUOTA:
        rep = event.data["report"]
        windows = ", ".join(f"{w.label} {w.used:.0%}" for w in rep.windows)
        print(f"· quota {windows}" + (" BLOCKED" if rep.blocked else ""), file=sys.stderr)
    elif event.kind == run_mod.ERROR:
        print(f"! {event.text}", file=sys.stderr)
    elif event.kind == run_mod.MESSAGE:
        print(event.text)


def _read_prompt(args: argparse.Namespace) -> tuple[str, str]:
    """(task, prompt): the task as the user stated it, and what the first agent gets."""
    extra = sys.stdin.read() if args.prompt == "-" else (args.prompt or "")
    if args.from_handoff:
        text = Path(args.from_handoff).read_text(encoding="utf-8")
        prompt = handover_mod.prompt_from_handoff_file(text)
        m = handover_mod._TASK_SECTION.search(text)
        task = m["task"] if m else extra or "(continued from a handoff)"
        if extra:
            prompt += f"\n\n# Additional instructions from the user\n\n{extra}"
        return task, prompt
    if not extra.strip():
        raise SystemExit("error: give a task (or '-' to read it from stdin, or --from-handoff FILE)")
    return extra, extra


def cmd_run(args: argparse.Namespace) -> int:
    if not args.provider:  # a configured role: receptionist, handover, delegation
        return cmd_run_chain(args)
    spec = _agent_for_run(args)
    try:
        provider = registry.get(spec.provider)()
    except registry.ProviderLoadError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if not provider.can_run:
        print(f"error: provider '{provider.name}' cannot run agents yet", file=sys.stderr)
        return 2
    problems = [c for c in provider.check_agent(spec.model, spec.effort) if c.level == "error"]
    if problems:
        for c in problems:
            print(f"error: {c.message}", file=sys.stderr)
        return 2

    _, prompt = _read_prompt(args)
    request = run_mod.RunRequest(prompt=prompt, workdir=Path(args.cwd or "."), model=spec.model,
                                 effort=spec.effort, access=args.access or config_mod.DEFAULT_ACCESS,
                                 resume=args.resume,
                                 system_prompt=args.system, timeout=args.timeout)
    if not args.json:
        print(f"· {spec.describe()} access={request.access} in {request.workdir.resolve()}", file=sys.stderr)
    agent_run = provider.run(request)
    errors_shown: set[str] = set()
    try:
        for event in agent_run:
            if event.kind == run_mod.ERROR:
                errors_shown.add(event.text)
            if args.json:
                print(json.dumps({"event": event.to_dict()}), flush=True)
            else:
                _print_event(event)
    except KeyboardInterrupt:
        agent_run.cancel()
        print("\ncancelled", file=sys.stderr)
        return 130

    result = agent_run.result
    if args.json:
        print(json.dumps({"result": result.to_dict()}), flush=True)
    else:
        status = "done" if result.ok else ("QUOTA EXHAUSTED" if result.quota_exhausted else "failed")
        extra = f", session {result.session_id}" if result.session_id else ""
        print(f"· {status} in {result.duration_s:.0f}s{extra}", file=sys.stderr)
        if not result.ok and result.error and result.error not in errors_shown:
            print(f"! {result.error}", file=sys.stderr)
    if result.ok:
        return 0
    return EXIT_QUOTA if result.quota_exhausted else 1


def cmd_run_chain(args: argparse.Namespace) -> int:
    """Run a configured role with automatic handover down its fallback list."""
    cfg = _load_config(args)
    if cfg is None:
        raise SystemExit("error: no config found; pass --provider or create one with: agent-hopper init")
    errors = [i for i in config_mod.validate(cfg) if i.level == "error"]
    if errors:
        for issue in errors:
            print(f"error: {issue}", file=sys.stderr)
        return 2
    task, prompt = _read_prompt(args)
    workdir = Path(args.cwd or ".").resolve()
    providers = {}
    for _, _, spec in cfg.agents():
        if spec.provider not in providers:
            try:
                providers[spec.provider] = registry.get(spec.provider)()
            except registry.ProviderLoadError as exc:
                print(f"warning: {exc}", file=sys.stderr)

    def on_notice(text):
        if args.json:
            print(json.dumps({"notice": text}), flush=True)
        else:
            print(f"» {text}", file=sys.stderr)

    role_name = args.role
    if role_name == "auto":
        if args.from_handoff:
            role_name = "lead"
        else:
            chosen = router_mod.route(cfg, task, providers, workdir=workdir, on_notice=on_notice)
            role_name = chosen.role
            on_notice(f"receptionist: {chosen.role} ({chosen.reason})" if chosen.by_receptionist
                      else f"routing to {chosen.role}: {chosen.reason}")
    if role_name not in cfg.roles:
        raise SystemExit(f"error: the config has no [roles.{role_name}]")
    role = cfg.roles[role_name]
    if args.no_handover:
        role = dataclasses.replace(role, fallbacks=[])
    if args.model or args.effort:  # overrides apply to the primary agent only
        p = role.primary
        role = dataclasses.replace(role, primary=config_mod.AgentSpec(p.provider, args.model or p.model,
                                                                      args.effort or p.effort))

    def on_event(spec, event):
        if args.json:
            print(json.dumps({"agent": spec.describe(), "event": event.to_dict()}), flush=True)
        else:
            _print_event(event)

    system, servers = args.system, []
    lead_provider = providers.get(role.primary.provider)
    if (role.name == "lead" and not args.no_delegate and delegate_mod.delegate_roles(cfg)
            and lead_provider is not None and not lead_provider.supports_mcp):
        on_notice(f"lead runs on {lead_provider.name}, which cannot load MCP servers per run; "
                  "it will do every subtask itself")
    elif role.name == "lead" and not args.no_delegate and delegate_mod.delegate_roles(cfg):
        system = delegate_mod.lead_instructions(cfg) + (f"\n\n{args.system}" if args.system else "")
        servers = [delegate_mod.server_spec(cfg.path, workdir, args.access)]  # args.access: ceiling or None
        on_notice("lead can delegate to: " + ", ".join(delegate_mod.delegate_roles(cfg)))

    access = config_mod.effective_access(role.access, args.access)
    on_notice(f"{role.name} access: {access}" + (" (from the config)" if role.access and access == role.access
                                                  else ""))
    if role.critic and not args.no_review:
        on_notice(f"{role.name} work will be reviewed by {role.critic.describe()} "
                  f"(up to {role.critic_rounds} round(s))")
    runner = review_mod.ReviewedRunner(
        role, cfg.handover, providers, workdir=workdir, access=access,
        timeout=args.timeout, poll_interval=args.quota_poll, system_prompt=system, mcp_servers=servers,
        on_event=on_event, on_notice=on_notice)
    try:
        reviewed = runner.run(task, prompt=prompt, resume=args.resume, review=not args.no_review)
    except KeyboardInterrupt:
        print("\ncancelled", file=sys.stderr)
        return 130
    chain = reviewed.chain

    if args.json:
        print(json.dumps({"result": {
            "ok": chain.ok, "out_of_quota": chain.out_of_quota,
            "handoffs": [str(p) for p in reviewed.handoffs],
            "review": {"approved": reviewed.approved, "summary": reviewed.summary(),
                       "rounds": [{"round": r.round, "critic": r.critic.describe(), "verdict": r.verdict,
                                   "issues": r.issues, "note": r.note} for r in reviewed.reviews]},
            "final": chain.final.to_dict() if chain.final else None,
            "attempts": [{"agent": a.agent.describe(), "skipped": a.skipped,
                          "stopped": a.stopped.reason if a.stopped else None,
                          "ok": a.result.ok if a.result else None} for a in chain.attempts]}}), flush=True)
    else:
        used = list(dict.fromkeys(a.agent.describe() for c in reviewed.chains for a in c.attempts if a.result))
        status = "done" if chain.ok else ("OUT OF QUOTA" if chain.out_of_quota else "failed")
        handoffs = reviewed.handoffs
        print(f"· {status}; agents used: {', '.join(used) or 'none'}"
              + (f"; {len(handoffs)} handover(s)" if handoffs else "")
              + (f"; {reviewed.summary()}" if role.critic and not args.no_review else ""), file=sys.stderr)
        if not chain.ok and chain.final and chain.final.error and not chain.out_of_quota:
            print(f"! {chain.final.error}", file=sys.stderr)
    if chain.ok:
        return 0
    return EXIT_QUOTA if chain.out_of_quota else 1


def cmd_mcp_delegate(args: argparse.Namespace) -> int:
    cfg = _load_config(args)
    if cfg is None:
        print("agent-hopper mcp-delegate: no config", file=sys.stderr)
        return 2
    workdir = Path(args.cwd).resolve()
    nested = bool(os.environ.get(delegate_mod.SUBTASK_ENV))
    os.environ[delegate_mod.SUBTASK_ENV] = "1"  # inherited by every agent a subtask starts
    delegate_mod.serve(cfg, delegate_mod.make_subtask_runner(cfg, workdir, args.max_access), nested=nested)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agent-hopper", description=__doc__)
    parser.add_argument("--version", action="version", version=f"agent-hopper {__version__}")
    parser.add_argument("--config", metavar="PATH", help="setup file (default: ./agent-hopper.toml, "
                                                           "then ~/.config/agent-hopper/config.toml)")
    sub = parser.add_subparsers(dest="command", required=True)

    i = sub.add_parser("init", help="create a setup file (interactive)")
    i.add_argument("--defaults", action="store_true", help="no questions: use recommended settings")
    i.add_argument("--lead", metavar="PROVIDER", help="with --defaults: provider that runs the roles")
    i.add_argument("--path", help=f"where to write (default: ./{config_mod.FILE_NAME})")
    i.add_argument("--user", action="store_true", help=f"write the per-user file {config_mod.USER_CONFIG}")
    i.add_argument("--force", action="store_true", help="overwrite an existing file")
    i.set_defaults(func=cmd_init)

    r = sub.add_parser("run", help="run one agent headless and stream what it does")
    r.add_argument("prompt", nargs="?", help="the task; '-' reads it from stdin")
    r.add_argument("--role", default="auto", choices=["auto", *router_mod.WORK_ROLES],
                   help="which role does the task; auto (default) lets the receptionist decide")
    r.add_argument("--provider", help="run this provider directly instead of a configured role")
    r.add_argument("--model", help="override the model")
    r.add_argument("--effort", help="override the effort level")
    r.add_argument("--access", choices=list(run_mod.ACCESS_LEVELS),
                   help="what agents may touch. With a config this is the level for roles without their own "
                        "`access`, and a ceiling for all roles (default: each role's access, else workspace-write)")
    r.add_argument("--cwd", help="working directory for the agent (default: current)")
    r.add_argument("--resume", metavar="SESSION_ID", help="continue a previous session of the same provider")
    r.add_argument("--system", metavar="TEXT", help="extra instructions appended to the system prompt")
    r.add_argument("--timeout", type=float, help="stop after this many seconds")
    r.add_argument("--json", action="store_true", help="print normalized events and the result as JSONL")
    r.add_argument("--no-handover", action="store_true",
                   help="run only the role's primary agent, without moving to fallbacks")
    r.add_argument("--no-delegate", action="store_true",
                   help="do not give the lead agent the delegate tool")
    r.add_argument("--no-review", action="store_true",
                   help="skip the role's critic even if the config has one")
    r.add_argument("--from-handoff", metavar="FILE", help="continue a task from a saved handover note")
    r.add_argument("--quota-poll", type=float, default=60.0, metavar="SECONDS",
                   help="how often to check quota for providers that do not stream it (default: 60)")
    r.set_defaults(func=cmd_run)

    m = sub.add_parser("mcp-delegate", help=argparse.SUPPRESS)  # started by the lead agent's CLI
    m.add_argument("--cwd", required=True)
    m.add_argument("--max-access", choices=list(run_mod.ACCESS_LEVELS))
    m.set_defaults(func=cmd_mcp_delegate)

    c = sub.add_parser("config", help="inspect the setup file")
    c.add_argument("action", choices=["check", "show", "path"], help="check: validate; show: summary; path: location")
    c.set_defaults(func=cmd_config)

    p = sub.add_parser("providers", help="list provider plugins")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_providers)

    q = sub.add_parser("quota", help="show remaining quota per provider")
    q.add_argument("providers", nargs="*", help="provider names (default: every installed provider)")
    q.add_argument("--json", action="store_true", help="machine-readable output")
    q.add_argument("--allow-spend", action="store_true",
                   help="if no free method works, allow a tiny model call that costs a little quota")
    q.add_argument("-v", "--verbose", action="store_true", help="show where each number came from")
    q.set_defaults(func=cmd_quota)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
