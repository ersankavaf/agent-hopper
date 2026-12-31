"""agent-hopper: one team of AI agents across the subscriptions you already have.

  agent-hopper                 talk to the lead (or the receptionist) in its own CLI (Claude Code, Codex, ...)
  agent-hopper chat            the same in agent-hopper's own simple chat
  agent-hopper run "task"      one task, headless
  agent-hopper configure       set up this folder by answering a few questions
  agent-hopper config check    validate it
  agent-hopper quota           remaining quota per provider
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

from . import __version__, display, orchestrator, registry, wizard
from . import config as config_mod
from . import delegate as delegate_mod
from . import handover as handover_mod
from . import proc as proc_mod
from . import router as router_mod
from . import run as run_mod
from .providers.base import StatusLine
from .quota import QuotaReport
from .sessions import SessionStore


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


def _clip(text: str, limit: int = 48) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _quota_table(reports: list[QuotaReport], out=None) -> str:
    now = datetime.now(UTC)
    out = out or sys.stdout
    rows = []
    for rep in reports:
        name = display.provider_name(rep.provider, out)
        if not rep.ok:
            rows.append([name, "-", "", "-", display.style(f"{display.icon('warn', out)} {_clip(rep.error or '')}",
                                                           display.YELLOW, stream=out)])
            continue
        if not rep.windows:
            if rep.blocked:
                note = display.style(f"{display.icon('stop', out)} BLOCKED", display.BOLD, display.RED, stream=out)
            else:
                note = display.style("no limits reported", display.GRAY, stream=out)
            if rep.note:
                note += display.style(f"  {_clip(rep.note)}", display.GRAY, stream=out)
            rows.append([name, "-", "", "-", note])
            continue
        for i, w in enumerate(rep.windows):
            pct = display.style(f"{w.used * 100:>3.0f}%", display.BOLD, display.usage_color(w.used), stream=out)
            note = ""
            if rep.blocked and i == 0:
                note = display.style(f"{display.icon('stop', out)} BLOCKED", display.BOLD, display.RED, stream=out)
            elif w.used >= 0.95:
                note = display.style(f"{display.icon('warn', out)} almost out", display.YELLOW, stream=out)
            rows.append([name if i == 0 else "", w.label, f"{display.bar(w.used, stream=out)} {pct}",
                         display.style(_format_reset(w.resets_at, now), display.GRAY, stream=out), note])
    if all(not r[4] for r in rows):
        rows = [r[:4] for r in rows]
        headers = ["provider", "window", "used", "resets"]
    else:
        headers = ["provider", "window", "used", "resets", ""]
    return (f"{display.icon('quota', out)} " + display.style("Quota", display.BOLD, stream=out) + "\n"
            + display.table(headers, rows, out))


def _print_table(reports: list[QuotaReport]) -> None:
    print(_quota_table(reports))


def cmd_providers(args: argparse.Namespace) -> int:
    providers = registry.available()
    if args.json:
        print(json.dumps([{"name": n, "display_name": c.display_name, "installed": c().is_installed(),
                           "module": c.__module__} for n, c in providers.items()], indent=2))
        return 0
    out = sys.stdout
    rows = []
    for name, cls in providers.items():
        installed = cls().is_installed()
        mark = display.icon("installed" if installed else "missing", out) + " " + \
            display.style("installed" if installed else "not installed",
                          display.GREEN if installed else display.GRAY, stream=out)
        rows.append([display.provider_name(name, out), cls.display_name, mark])
    print(display.table(["provider", "CLI", "status"], rows, out))
    return 0


def _load_config(args: argparse.Namespace) -> config_mod.Config | None:
    try:
        return config_mod.load(args.config)
    except config_mod.ConfigError as exc:
        display.error(str(exc))
        raise SystemExit(2) from None


def cmd_stats(args: argparse.Namespace) -> int:
    """Read what was recorded; runs no agent."""
    from . import impact

    events = impact.Ledger(Path(args.cwd or ".")).events()
    if getattr(args, "lessons", False):
        print(impact.lessons(events))
        return 0
    if args.json:
        work = [{"id": i.id, "at": i.at, "task": i.task, "doer": i.doer, "reviewer": i.reviewer, "outcome": i.outcome,
                 "issues": i.issues} for i in impact.items(events)]
        print(json.dumps({"reviewers": impact.summarize(events), "work": work}, indent=2, ensure_ascii=False))
    else:
        print(impact.render(events, detail=args.list))
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    from . import doctor

    cfg = _checked_config(args)
    findings = doctor.examine(cfg, Path(args.cwd or ".").resolve())
    print(doctor.render(findings))
    return 1 if any(f.level == doctor.WARN for f in findings) else 0


def cmd_jobs(args: argparse.Namespace) -> int:
    """Long jobs (longjobs.py): list, add, forget, wait."""
    from . import longjobs
    workdir = Path(args.cwd or ".").resolve()
    store = longjobs.Store(workdir)
    if args.action == "add":
        if not args.name:
            display.error("say the job's name: agent-hopper jobs add <name> --pid N --log FILE --result FILE")
            return 2
        try:
            job = store.add(args.name, pid=args.pid, log=args.log, result=args.result, note=args.note or "")
        except ValueError as exc:
            display.error(str(exc))
            return 2
        display.success(f"registered {job.describe()}")
        return 0
    if args.action == "forget":
        if not args.name or not store.forget(args.name):
            display.error(f"no job named {args.name!r}")
            return 2
        display.success(f"forgot {args.name}")
        return 0
    if args.action == "wait":
        if args.name and store.get(args.name) is None:
            display.error(f"no job named {args.name!r}")
            return 2
        display.notice("waiting for " + (args.name or "every running job") + " (Ctrl-C to stop waiting; the jobs "
                       "go on)")
        try:
            ended = store.wait(args.name, poll=args.poll)
        except KeyboardInterrupt:
            print(file=sys.stderr)
            return 130
        for job in ended:
            print(job.describe())
        if args.review and ended:
            return _review_jobs(args, store, ended)
        return 0
    jobs = store.all()
    if not jobs:
        print("No long jobs here. Agents register theirs with: agent-hopper jobs add <name> --pid N --log FILE "
              "--result FILE")
        return 0
    for job in jobs:
        print(job.describe() + f"  (started {job.started[:16].replace('T', ' ')})")
        if last := longjobs.tail(workdir, job):
            print("    " + last.replace("\n", "\n    "))
    return 0


def _review_jobs(args: argparse.Namespace, store, ended) -> int:
    """After `jobs wait --review`: the role you talk to reads the results."""
    from . import longjobs
    cfg = _checked_config(args)
    role = _main_role(cfg)
    if not role:
        display.error("the config has no role to read the results")
        return 2
    code = 0
    for job in ended:
        task = longjobs.review_task(store.workdir, job)
        run_args = build_parser().parse_args([*(["--config", str(cfg.path)] if cfg.path else []), "run", "--role",
                                              role, "--cwd", str(store.workdir), task])
        code = run_args.func(run_args) or code
        store.mark_told([job])
    return code


def cmd_review_guide(args: argparse.Namespace) -> int:
    """Draft REVIEW.md from the project's own files; runs no model."""
    from . import standards

    workdir = Path(args.cwd or ".").resolve()
    try:
        cfg = _load_config(args)
    except config_mod.ConfigError:
        cfg = None
    text = standards.draft(workdir, cfg)
    if not args.write:
        print(text, end="")
        return 0
    existing = standards.find(workdir)
    if existing and not args.force:
        display.error(f"{existing.relative_to(workdir)} exists already (--force replaces it)")
        return 2
    path = standards.write(workdir, text)
    display.success(f"wrote {path.name}: reviewers read it from now on. Edit it to fit the project, and commit it.")
    return 0


def _has_reviewers(cfg: config_mod.Config) -> bool:
    return any(rc.partner or rc.critic for rc in cfg.roles.values())


def _main_role(cfg: config_mod.Config) -> str | None:
    """The role whose work matters most: the one you talk to, or the receptionist's default."""
    front = cfg.front_role()
    return cfg.default_role() if front == config_mod.RECEPTIONIST else front


def offer_checks(cfg: config_mod.Config, workdir: Path, ask=None, say=print) -> config_mod.Config:
    """Once per project: when the main role changes files but has no checks,
    ask for them (with what the project suggests) and write them into the
    setup file. Returns the config to go on with."""
    from . import doctor, standards, wizard
    role = _main_role(cfg)
    rc = cfg.roles.get(role) if role else None
    if (rc is None or rc.checks or rc.access == "read-only" or cfg.path is None or not Path(cfg.path).is_file()
            or standards.declined(workdir, "checks")):
        return cfg
    if ask is None:
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            return cfg

        def ask(prompt: str, default: str) -> str:
            try:
                return input(f"{prompt} [{default}]: ").strip() or default
            except (EOFError, KeyboardInterrupt):
                print()
                return "none"
    say(f"\nThe {role} has no test command yet, so agent-hopper cannot test the agents' work for you.")
    commands = wizard.ask_checks(ask, say, doctor.suggested_checks(workdir))
    if not commands:
        standards.remember_no(workdir, "checks")
        say("Fine; agent-hopper will not ask again here. Add some any time: agent-hopper checks add \"<command>\"")
        return cfg
    try:
        config_mod.set_checks(Path(cfg.path), role, commands)
        new = config_mod.load(cfg.path)
    except config_mod.ConfigError as exc:
        display.warning(str(exc))
        return cfg
    say(f"Added to [roles.{role}] in {cfg.path} (the old file is kept as .bak).")
    return new or cfg


def _warn_no_git(cfg: config_mod.Config, workdir: Path) -> None:
    """Checks are run when git shows that the work changed files: say so when there is no git."""
    from . import doctor
    if any(rc.checks or rc.acceptance for rc in cfg.roles.values()) and not doctor.in_git(workdir):
        display.warning("this folder is not a git repository, so agent-hopper cannot see what the agents change "
                        "and will not run your checks. Run git init here to have them run.")


def cmd_checks(args: argparse.Namespace) -> int:
    """List or change a role's checks in the setup file, keeping its comments."""
    try:
        cfg = _load_config(args)
    except config_mod.ConfigError as exc:
        display.error(str(exc))
        return 2
    if cfg is None or cfg.path is None:
        display.error("no setup file here (agent-hopper configure makes one)")
        return 2
    role = args.role or _main_role(cfg)
    if role not in cfg.roles or role == config_mod.RECEPTIONIST:
        display.error(f"no role to give checks to: {role!r} (roles: {', '.join(cfg.work_roles())})")
        return 2
    current = cfg.roles[role].checks
    if args.action == "list":
        for name, rc in cfg.roles.items():
            if name != config_mod.RECEPTIONIST:
                print(f"{name}: " + ("; ".join(rc.checks) if rc.checks else "(none)"))
        return 0
    if args.action == "add":
        if not args.commands:
            display.error('say which command: agent-hopper checks add "python3 -m pytest -q"')
            return 2
        commands = [*current, *(c for c in args.commands if c not in current)]
    else:  # clear
        commands = []
    try:
        config_mod.set_checks(Path(cfg.path), role, commands)
    except config_mod.ConfigError as exc:
        display.error(str(exc))
        return 2
    display.success(f"[roles.{role}] checks: " + ("; ".join(commands) if commands else "none"))
    return 0


def offer_review_standard(cfg: config_mod.Config, workdir: Path) -> None:
    """Once per project, in a terminal: offer a REVIEW.md when there is none.
    Not in a new project (nothing to put in it yet), and not where the one you
    talk to is a pair: its lead offers to write it from the code itself."""
    from . import standards
    front = cfg.front_role()
    if not (_has_reviewers(cfg) and sys.stdin.isatty() and sys.stdout.isatty()):
        return
    if (front in cfg.roles and cfg.roles[front].partner) or not standards.has_code(workdir):
        return

    def ask(prompt: str, default: str) -> str:
        try:
            return input(prompt + " ").strip() or default
        except (EOFError, KeyboardInterrupt):
            print()
            return "n"

    standards.offer(workdir, cfg, ask, print)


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
        display.error("no installed providers found (try: agent-hopper providers)")
        return 1

    instances = []
    for name in names:
        try:
            instances.append(registry.get(name)())
        except registry.ProviderLoadError as exc:
            display.error(str(exc))
            return 2

    def read() -> list[QuotaReport]:
        with ThreadPoolExecutor(max_workers=len(instances)) as pool:
            reports = list(pool.map(lambda p: _safe_quota(p, args.allow_spend), instances))
        from . import status
        status.save_quota(reports, status.QUOTA_CACHE)  # the receptionist's status line reads it too
        return reports

    if not (args.once or args.json) and sys.stdout.isatty():
        from . import live
        return live.watch(read, _quota_table, interval=max(10.0, args.interval), out=sys.stdout)

    reports = read()
    if args.json:
        print(json.dumps([r.to_dict() for r in reports], indent=2))
    else:
        _print_table(reports)
        if args.verbose:
            for r in reports:
                print(display.style(f"  {r.provider}: source = {r.source}", display.GRAY, stream=sys.stdout))
    return 0 if any(r.ok for r in reports) else 1


def _safe_quota(provider, allow_spend: bool) -> QuotaReport:
    try:
        return provider.read_quota(allow_spend=allow_spend)
    except Exception as exc:  # noqa: BLE001 - one broken plugin must not hide the others
        return QuotaReport(provider.name, error=f"{type(exc).__name__}: {exc}"[:200])


def _installed_providers() -> dict:
    return {n: c() for n, c in registry.available().items() if c().is_installed()}


def _print_issues(issues: list[config_mod.Issue]) -> None:
    out = sys.stdout
    for issue in issues:
        is_error = issue.level == "error"
        print(f"  {display.icon('fail' if is_error else 'warn', out)} "
              + display.style(str(issue), display.RED if is_error else display.YELLOW, stream=out))


def _read_quota_for_setup(providers: dict) -> dict[str, QuotaReport | None]:
    """Each installed provider's quota, read for free and in parallel, so the
    setup can show which subscriptions are signed in and have quota left."""
    if not providers:
        return {}
    print(display.style("Checking your subscriptions' quota...", display.GRAY, stream=sys.stdout), flush=True)
    pool = ThreadPoolExecutor(max_workers=len(providers))
    futures = {name: pool.submit(_safe_quota, p, False) for name, p in providers.items()}
    reports: dict[str, QuotaReport | None] = {}
    deadline = time.monotonic() + 30
    for name, future in futures.items():
        try:
            reports[name] = future.result(timeout=max(0.1, deadline - time.monotonic()))
        except Exception:  # a slow or broken provider must not stop the setup
            reports[name] = None
    pool.shutdown(wait=False, cancel_futures=True)  # do not wait for one that hangs
    from . import status
    status.save_quota([r for r in reports.values() if r], status.QUOTA_CACHE)
    return reports


def offer_installs(ask, say=print, run=None) -> list[str]:
    """Offer to install the main CLIs (those whose provider has
    install_commands: Claude Code, Codex) that are missing. Returns the ones
    installed. The user sees the command and says yes first."""
    run = run or (lambda cmd: subprocess.run(list(cmd), check=False).returncode)
    done = []
    for name, cls in registry.available().items():
        provider = cls()
        if provider.is_installed() or not provider.install_commands:
            continue
        way = next((cmd for cmd, needs in provider.install_commands if shutil.which(needs)), None)
        if way is None:
            say(f"\n{provider.display_name} is not installed, and neither "
                + " nor ".join(sorted({n for _, n in provider.install_commands})) + " is here to install it with.")
            continue
        shown = way[-1] if way[:2] == ("bash", "-c") else " ".join(way)
        if not wizard.confirm(ask, say, f"\n{provider.display_name} is not installed. It is one of the two main agents "
                                        f"agent-hopper works with. Install it now? ({shown})", True):
            continue
        if run(way) != 0 or not shutil.which(provider.executable or name):
            display.warning(f"{provider.display_name} did not install; try it yourself: {shown}")
            continue
        display.success(f"{provider.display_name} is installed. Before you start agent-hopper: "
                        f"{provider.sign_in_hint}.")
        done.append(name)
    return done


def _setup_ask():
    """The setup's ask: arrow-key menus in a terminal, plain lines elsewhere."""
    from . import terminal
    if terminal.available():
        return terminal.TerminalAsk()

    def ask(prompt: str, default: str) -> str:
        answer = input(f"{prompt} [{default}]: " if default else f"{prompt}: ")
        return answer if answer.strip() else default
    return ask


def cmd_init(args: argparse.Namespace) -> int:
    target = Path(args.path) if args.path else (config_mod.USER_CONFIG if args.user else Path(config_mod.FILE_NAME))
    if target.exists() and args.defaults and not args.force:
        display.error(f"{target} already exists (use --force to overwrite)")
        return 2
    current = None
    if target.exists() and not args.defaults:
        try:
            current = config_mod.load(target)
            display.notice(f"{target} exists: its settings are the defaults, and nothing is written until you say so")
        except config_mod.ConfigError as exc:
            display.notice(f"{target} exists but cannot be read ({exc}); starting from scratch")
    ask = _setup_ask()
    if not args.defaults and sys.stdin.isatty():
        try:
            offer_installs(ask)
        except (EOFError, KeyboardInterrupt):
            print(file=sys.stderr)
            display.notice("aborted, nothing written")
            return 130
    providers = _installed_providers()
    quota = None if args.defaults else _read_quota_for_setup(providers)

    try:
        if args.defaults:
            cfg = wizard.default_config(providers, lead=args.lead)
        else:
            from . import doctor
            cfg = wizard.guided(providers, ask, print, current, quota,
                                suggest_checks=doctor.suggested_checks(target.resolve().parent))
        cfg.path = target
        issues = config_mod.validate(cfg, providers)
        if not args.defaults:
            print()
            _summary(cfg)
            _print_issues(issues)
            print()
            if not wizard.confirm(ask, print, f"Write this to {target}?", True):
                display.notice("nothing written")
                return 1
    except config_mod.ConfigError as exc:
        display.error(str(exc))
        return 2
    except (EOFError, KeyboardInterrupt):
        print(file=sys.stderr)
        display.notice("aborted, nothing written")
        return 130

    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        backup = target.with_name(target.name + ".bak")
        backup.write_bytes(target.read_bytes())
        display.notice(f"the old file is kept as {backup}")
    target.write_text(config_mod.render(cfg), encoding="utf-8")
    display.success(f"wrote {target}")
    if args.defaults:
        _print_issues(issues)
    if "lead" in cfg.roles and cfg.roles["lead"].partner and "receptionist" not in cfg.roles:
        print("Start it in that folder with: agent-hopper   (agent-hopper -c continues the last session)")
    return 1 if any(i.level == "error" for i in issues) else 0


def _summary(cfg: config_mod.Config) -> None:
    out = sys.stdout
    say = lambda text="": print(text, file=out)  # noqa: E731
    gray = lambda text: display.style(text, display.GRAY, stream=out)  # noqa: E731
    say(f"{display.icon('config', out)} " + display.style(str(cfg.path), display.BOLD, stream=out))
    say(gray("   providers ") + (gray(" · ").join(display.provider_name(p, out) for p in cfg.enabled_providers)
                                 or "none enabled"))
    h = cfg.handover
    say(gray("   handover  ") + f"wrap up at {h.wrap_up_remaining:.0%} left · switch at {h.switch_remaining:.0%}"
        + gray(f"  ({', '.join(h.windows)})"))
    say()
    say(display.rule(f"{display.icon('team', out)} " + display.style("Team", display.BOLD, stream=out), out))
    front = cfg.front_role()
    for role in cfg.roles.values():
        say()
        say(display.pad(display.role_tag(role.name, out), 17) + display.agent_text(role.primary, out)
            + (gray("  ← you talk to this one") if role.name == front and len(cfg.roles) > 1 else ""))
        if role.does:
            say(gray("   does        ") + role.does)
        for fb in role.fallbacks:
            say(gray("   ↳ fallback  ") + display.agent_text(fb, out) + (gray("  (for the lead)") if role.partner else ""))
        if role.partner:
            say(gray("   ⇄ partner   ") + display.agent_text(role.partner, out)
                + gray("  (joins when the role decides it is worth it)" if role.partner_when == "auto" else
                       "  (thinks every request through with it, checks the result of its work)"))
            for fb in role.partner_fallbacks:
                say(gray("   ↳ fallback  ") + display.agent_text(fb, out) + gray("  (for the partner)"))
        elif role.critic:
            say(gray(f"   {display.icon('critic', out)} critic   ") + display.agent_text(role.critic, out)
                + gray(f"  (max {role.critic_rounds} rounds)"))
        if targets := cfg.delegates(role.name):
            say(gray("   hands to    ") + ", ".join(targets))
        if role.name != config_mod.RECEPTIONIST:
            if role.access:
                say(gray("   access      ") + display.access_tag(role.access, out))
            else:
                say(gray("   access      ") + display.access_tag(config_mod.DEFAULT_ACCESS, out)
                    + gray("  (run default, unless --access)"))


def cmd_config(args: argparse.Namespace) -> int:
    if args.action == "path":
        found = config_mod.find_config(args.config)
        print(found if found else "no config (create one with: agent-hopper configure)")
        return 0 if found else 1
    cfg = _load_config(args)
    if cfg is None:
        display.error("no config found; create one with: agent-hopper configure")
        return 1
    if args.action == "show":
        _summary(cfg)
        return 0
    issues = config_mod.validate(cfg)
    if not issues:
        display.success(f"{cfg.path}: ok")
        return 0
    errors = sum(i.level == "error" for i in issues)
    if errors:
        print(f"{display.icon('fail', sys.stdout)} "
              + display.style(f"{cfg.path}: {errors} error(s)", display.RED, stream=sys.stdout))
    else:
        print(f"{display.icon('ok', sys.stdout)} " + display.style(f"{cfg.path}: ok, with {len(issues)} warning(s)",
                                                       display.GREEN, stream=sys.stdout))
    _print_issues(issues)
    return 1 if any(i.level == "error" for i in issues) else 0


EXIT_QUOTA = 3  # `run` exit code when the provider's quota ran out


def _agent_for_run(args: argparse.Namespace) -> config_mod.AgentSpec:
    return config_mod.AgentSpec(args.provider, args.model, args.effort)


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
        display.error(str(exc))
        return 2
    if not provider.can_run:
        display.error(f"provider '{provider.name}' cannot run agents yet")
        return 2
    problems = [c for c in provider.check_agent(spec.model, spec.effort) if c.level == "error"]
    if problems:
        for c in problems:
            display.error(c.message)
        return 2

    _, prompt = _read_prompt(args)
    request = run_mod.RunRequest(prompt=prompt, workdir=Path(args.cwd or "."), model=spec.model,
                                 effort=spec.effort, access=args.access or config_mod.DEFAULT_ACCESS,
                                 resume=args.resume,
                                 system_prompt=args.system, timeout=args.timeout)
    if not args.json:
        print(f"{display.icon('start')} " + display.agent_text(spec, sys.stderr) + "  "
              + display.access_tag(request.access, sys.stderr) + "  "
              + display.style(str(request.workdir.resolve()), display.GRAY, stream=sys.stderr), file=sys.stderr)
    agent_run = provider.run(request)
    errors_shown: set[str] = set()
    try:
        for event in agent_run:
            if event.kind == run_mod.ERROR:
                errors_shown.add(event.text)
            if args.json:
                print(json.dumps({"event": event.to_dict()}), flush=True)
            else:
                display.event(event)
    except KeyboardInterrupt:
        agent_run.cancel()
        print(file=sys.stderr)
        display.notice("cancelled")
        return 130

    result = agent_run.result
    if args.json:
        print(json.dumps({"result": result.to_dict()}), flush=True)
    else:
        status = "done" if result.ok else ("QUOTA EXHAUSTED" if result.quota_exhausted else "failed")
        extra = f"; session {result.session_id}" if result.session_id else ""
        display.finish(f"{status} in {result.duration_s:.0f}s{extra}", result.ok, result.quota_exhausted)
        if not result.ok and result.error and result.error not in errors_shown:
            display.error(result.error)
    if result.ok:
        return 0
    return EXIT_QUOTA if result.quota_exhausted else 1


def _run_options(args: argparse.Namespace) -> orchestrator.RunOptions:
    return orchestrator.RunOptions(
        workdir=Path(args.cwd or ".").resolve(), access=args.access, timeout=args.timeout,
        poll_interval=args.quota_poll, system=args.system, delegate=not args.no_delegate,
        review=not args.no_review, handover=not args.no_handover, model=args.model, effort=args.effort)


def _checked_config(args: argparse.Namespace) -> config_mod.Config:
    cfg = _load_config(args)
    if cfg is None:
        raise SystemExit("error: no config found; pass --provider or create one with: agent-hopper configure")
    errors = [i for i in config_mod.validate(cfg) if i.level == "error"]
    if errors:
        for issue in errors:
            display.error(str(issue))
        raise SystemExit(2)
    return cfg


def cmd_run_chain(args: argparse.Namespace) -> int:
    """Run a configured role with automatic handover down its fallback list."""
    cfg = _checked_config(args)
    task, prompt = _read_prompt(args)
    opts = _run_options(args)

    def on_notice(text):
        if args.json:
            print(json.dumps({"notice": text}), flush=True)
        else:
            display.notice(text)

    def on_event(spec, event):
        if args.json:
            print(json.dumps({"agent": spec.describe(), "event": event.to_dict()}), flush=True)
        else:
            display.event(event)

    providers = orchestrator.load_providers(cfg, display.warning)
    role_name = args.role
    if role_name == "auto":
        if args.from_handoff:
            role_name = cfg.default_role() or "lead"
        else:
            chosen = router_mod.route(cfg, task, providers, workdir=opts.workdir, on_notice=on_notice)
            role_name = chosen.role
            on_notice(f"receptionist: {chosen.role} ({chosen.reason})" if chosen.by_receptionist
                      else f"routing to {chosen.role}: {chosen.reason}")
    if role_name not in cfg.work_roles():
        raise SystemExit(f"error: no working role named {role_name} (roles: {', '.join(cfg.work_roles())})")
    from . import pair as pair_mod
    if pair_mod.has_pair(cfg, role_name) and not args.from_handoff:
        return _run_pair(cfg, task, providers, opts, args, on_notice, on_event, role_name)
    try:
        role, reviewed = orchestrator.run_role(cfg, role_name, task, providers=providers, opts=opts,
                                               on_event=on_event, on_notice=on_notice, prompt=prompt,
                                               resume=args.resume)
    except KeyboardInterrupt:
        print(file=sys.stderr)
        display.notice("cancelled")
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
        display.finish(orchestrator.status_line(role, reviewed, opts), chain.ok, chain.out_of_quota)
        if not chain.ok and chain.final and chain.final.error and not chain.out_of_quota:
            display.error(chain.final.error)
    if chain.ok:
        return 0
    return EXIT_QUOTA if chain.out_of_quota else 1


def _run_pair(cfg, task, providers, opts, args, on_notice, on_event, role: str = "lead") -> int:
    """`run` on a role with a partner: one turn of the pair's discussion (and
    the implementation, when they agree and the task asks for a change)."""
    from . import pair as pair_mod

    def on_member_event(member, spec, event):
        if args.json:
            print(json.dumps({"member": spec.describe(), "event": event.to_dict()}), flush=True)
        elif event.kind in (run_mod.TOOL_CALL, run_mod.ERROR):
            display.event(event)

    def on_answer(text):
        if not args.json:
            print(display.markdown(text, sys.stdout), flush=True)

    pair = pair_mod.Pair(cfg, providers, opts, on_notice=on_notice, on_event=on_member_event,
                         on_impl_event=on_event, on_answer=on_answer, role=role)
    try:
        result = pair.run(task)
    except KeyboardInterrupt:
        print(file=sys.stderr)
        display.notice("cancelled")
        return 130
    if args.json:
        print(json.dumps({"result": {"ok": result.ok, "answer": result.answer, "members": result.members,
                                     "solo": result.solo, "implemented": result.implemented,
                                     "implementation_ok": result.impl_ok, "log": str(result.log)}}), flush=True)
    elif result.implemented:
        display.finish(result.impl_status, bool(result.impl_ok))
    if not result.ok:
        return EXIT_QUOTA
    return 0 if result.impl_ok is not False else 1


def cmd_mcp_delegate(args: argparse.Namespace) -> int:
    cfg = _load_config(args)
    if cfg is None:
        print("agent-hopper mcp-delegate: no config", file=sys.stderr)
        return 2
    workdir = Path(args.cwd).resolve()
    refuse = delegate_mod.refusal(cfg, args.role, os.environ.get(delegate_mod.SUBTASK_ENV))
    _exit_on_signals()
    delegate_mod.serve(cfg, delegate_mod.make_subtask_runner(cfg, workdir, args.max_access), role=args.role,
                       refuse=refuse)
    return 0


def _add_init_parser(sub, name: str, helptext: str) -> None:
    i = sub.add_parser(name, help=helptext)
    i.add_argument("--defaults", action="store_true", help="no questions: use recommended settings")
    i.add_argument("--lead", metavar="PROVIDER", help="with --defaults: provider that runs the roles")
    i.add_argument("--path", help=f"where to write (default: ./{config_mod.FILE_NAME})")
    i.add_argument("--user", action="store_true", help=f"write the per-user file {config_mod.USER_CONFIG}")
    i.add_argument("--force", action="store_true", help="with --defaults: overwrite an existing file")
    i.set_defaults(func=cmd_init)


HELP = (  # (heading icon, heading, [(command, what it does)]); "" in a command: a note line
    ("start", "Start", [
        ("agent-hopper", "talk to your team in the lead's own CLI (Claude Code, Codex): a new session"),
        ("agent-hopper --session NAME", "start a session called NAME, or go back to it"),
        ("agent-hopper -c", "go back to a session here (you pick one when there are several)"),
        ("agent-hopper sessions", "list this project's sessions; sessions forget NAME drops one"),
        ("agent-hopper chat", "the same team in agent-hopper's own simple chat"),
    ]),
    ("info", "In a session", [
        ("solo: <message>", "for the lead alone; its partner does not think along"),
        ("pair: <message>", "the two models think it through together"),
    ]),
    ("config", "Set up", [
        ("agent-hopper configure", "pick your team by answering a few questions (also: init)"),
        ("agent-hopper checks add \"CMD\"", "a test command agent-hopper runs after the agents' work"),
        ("agent-hopper doctor", "how this project is set up for agents, and what to fix"),
        ("agent-hopper config check", "check the setup file"),
        ("agent-hopper review-guide", "draft a REVIEW.md for this project"),
        ("agent-hopper providers", "the AI CLIs agent-hopper can use"),
    ]),
    ("shell", "Work", [
        ("agent-hopper run \"TASK\"", "one task, without a conversation; you watch what it does"),
        ("agent-hopper jobs", "long jobs the agents started (training, evaluations); jobs wait --review"),
    ]),
    ("quota", "Watch", [
        ("agent-hopper quota", "quota left on each subscription, live"),
        ("agent-hopper stats", "what the partner or critic changed about the work"),
    ]),
)


def top_help(stream=None) -> str:
    """`agent-hopper --help` (and `agent-hopper help`): the commands by what you
    want to do, with color on a terminal."""
    out = stream or sys.stdout
    s = lambda text, *codes: display.style(text, *codes, stream=out)  # noqa: E731
    width = max(len(cmd) for _, _, rows in HELP for cmd, _ in rows) + 3
    lines = ["", f"{display.icon('brand', out)} " + s("agent-hopper", display.MAGENTA, display.BOLD)
             + s(f" {__version__}", display.GRAY) + "  one team of AI agents across the subscriptions you already have",
             ""]
    for icon, heading, rows in HELP:
        lines.append(f"{display.icon(icon, out)} " + s(heading, display.BOLD))
        for cmd, what in rows:
            lines.append("   " + display.pad(s(cmd, display.CYAN), width) + s(what, display.GRAY))
        lines.append("")
    lines += [s("Options", display.BOLD) + s("  (before the command)", display.GRAY),
              "   " + display.pad(s("--config PATH", display.CYAN), width) + s("use this setup file", display.GRAY),
              "   " + display.pad(s("--version", display.CYAN), width) + s("print the version", display.GRAY),
              "",
              s("More about a command: ", display.GRAY) + s("agent-hopper <command> --help", display.CYAN), ""]
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agent-hopper", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--version", action="version", version=f"agent-hopper {__version__}")
    parser.add_argument("--config", metavar="PATH", help="setup file (default: ./agent-hopper.toml, "
                                                           "then ~/.config/agent-hopper/config.toml)")
    parser.add_argument("--session", metavar="NAME",
                        help="plain `agent-hopper` with a pair: open this conversation (a new one by that name if "
                             "there is none); see agent-hopper sessions")
    parser.add_argument("-c", "--continue", dest="continue_", action="store_true",
                        help="plain `agent-hopper`: go back to a conversation here (with a pair and several "
                             "sessions: you pick one; otherwise the last one, with every role's agent session and "
                             "jobs that were cut off)")
    parser.add_argument("--no-status", action="store_true",
                        help="plain `agent-hopper`: no live status line in the receptionist's CLI")
    sub = parser.add_subparsers(dest="command",
                                metavar="{configure,chat,run,config,sessions,checks,jobs,quota,stats,doctor,"
                                        "review-guide,providers}")

    ch = sub.add_parser("chat", help="agent-hopper's own chat with the receptionist (plain `agent-hopper` "
                                     "opens the receptionist's own CLI instead)")
    ch.add_argument("--cwd", help="working directory for the agents (default: current)")
    ch.add_argument("--access", choices=list(run_mod.ACCESS_LEVELS),
                    help="access ceiling (default: each role's access, else workspace-write)")
    ch.add_argument("-c", "--continue", dest="continue_", action="store_true", default=argparse.SUPPRESS,
                    help="continue the last chat in this folder")
    ch.set_defaults(func=cmd_chat)

    for name, helptext in (("configure", "set up agent-hopper for this folder by answering a few questions"),
                           ("init", "same as configure")):
        _add_init_parser(sub, name, helptext)

    r = sub.add_parser("run", help="run one agent headless and stream what it does")
    r.add_argument("prompt", nargs="?", help="the task; '-' reads it from stdin")
    r.add_argument("--role", default="auto",
                   help="which role does the task (a role in the config); auto (default) lets the receptionist "
                        "decide")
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

    mr = sub.add_parser("mcp-receptionist")  # started by the receptionist's CLI; hidden by the metavar
    mr.add_argument("--cwd", required=True)
    mr.add_argument("--max-access", choices=list(run_mod.ACCESS_LEVELS))
    mr.add_argument("--statusline", action="store_true")
    mr.set_defaults(func=cmd_mcp_receptionist)

    mp = sub.add_parser("mcp-pair")  # started by a lead pair's CLI; hidden by the metavar
    mp.add_argument("--cwd", required=True)
    mp.add_argument("--front", choices=["a", "b"], required=True)
    mp.add_argument("--role", default="lead")
    mp.add_argument("--session")
    mp.add_argument("--max-access", choices=list(run_mod.ACCESS_LEVELS))
    mp.add_argument("--statusline", action="store_true")
    mp.set_defaults(func=cmd_mcp_pair)

    ph = sub.add_parser("pair-hook")  # run by a lead pair's CLI on its hooks; hidden by the metavar
    ph.add_argument("event", choices=["prompt", "stop"])
    ph.add_argument("--cwd", required=True)
    ph.add_argument("--front", choices=["a", "b"], required=True)
    ph.add_argument("--role", default="lead")
    ph.add_argument("--session")
    ph.set_defaults(func=cmd_pair_hook)

    sl = sub.add_parser("statusline")  # run by the receptionist CLI's status line; hidden by the metavar
    sl.add_argument("--cwd")
    sl.set_defaults(func=cmd_statusline)

    m = sub.add_parser("mcp-delegate")  # started by a delegating role's CLI; hidden by the metavar above
    m.add_argument("--cwd", required=True)
    m.add_argument("--role", default="lead", help="the role whose delegate tool this is")
    m.add_argument("--max-access", choices=list(run_mod.ACCESS_LEVELS))
    m.set_defaults(func=cmd_mcp_delegate)

    c = sub.add_parser("config", help="inspect the setup file")
    c.add_argument("action", choices=["check", "show", "path"], help="check: validate; show: summary; path: location")
    c.set_defaults(func=cmd_config)

    p = sub.add_parser("providers", help="list provider plugins")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_providers)

    q = sub.add_parser("quota", help="show remaining quota per provider, updating live (Ctrl-C to quit)")
    q.add_argument("providers", nargs="*", help="provider names (default: every installed provider)")
    q.add_argument("--json", action="store_true", help="machine-readable output")
    q.add_argument("--allow-spend", action="store_true",
                   help="if no free method works, allow a tiny model call that costs a little quota")
    q.add_argument("-v", "--verbose", action="store_true", help="show where each number came from")
    q.add_argument("--once", action="store_true",
                   help="print once and exit (default in a terminal: stay open and keep updating)")
    q.add_argument("-n", "--interval", type=float, default=60.0, metavar="SECONDS",
                   help="how often to read the quota again while open (default: 60, minimum 10)")
    q.set_defaults(func=cmd_quota)

    st = sub.add_parser("stats", help="show what your partner or critic changed about the work in this project")
    st.add_argument("--list", action="store_true", help="also show each piece of work and what was asked for")
    st.add_argument("--json", action="store_true", help="machine-readable output")
    st.add_argument("--lessons", action="store_true",
                    help="what reviewers keep finding, to turn into tests, lint rules or REVIEW.md lines")
    st.add_argument("--cwd", metavar="DIR", help="the project (default: this folder)")
    st.set_defaults(func=cmd_stats)

    ck = sub.add_parser("checks", help="list or change the commands agent-hopper runs after a role's work")
    ck.add_argument("action", choices=["list", "add", "clear"], nargs="?", default="list")
    ck.add_argument("commands", nargs="*", help="with add: the commands, each in quotes")
    ck.add_argument("--role", help="which role (default: the one you talk to)")
    ck.set_defaults(func=cmd_checks)

    se = sub.add_parser("sessions", help="your conversations with the pair in this project, to go back to one")
    se.add_argument("action", choices=["list", "forget"], nargs="?", default="list")
    se.add_argument("name", nargs="?", help="with forget: which one")
    se.add_argument("--cwd", metavar="DIR", help="the project (default: this folder)")
    se.set_defaults(func=cmd_sessions)

    jb = sub.add_parser("jobs", help="long jobs (training, evaluations) the agents started: list, add, wait")
    jb.add_argument("action", choices=["list", "add", "forget", "wait"], nargs="?", default="list")
    jb.add_argument("name", nargs="?", help="the job's name")
    jb.add_argument("--pid", type=int, help="with add: its process on this machine")
    jb.add_argument("--log", help="with add: its log file")
    jb.add_argument("--result", help="with add: the file it writes when it is done")
    jb.add_argument("--note", help="with add: what it checks")
    jb.add_argument("--review", action="store_true", help="with wait: then the role you talk to reads the results")
    jb.add_argument("--poll", type=float, default=30.0, help=argparse.SUPPRESS)
    jb.add_argument("--cwd", metavar="DIR", help="the project (default: this folder)")
    jb.set_defaults(func=cmd_jobs)

    dr = sub.add_parser("doctor", help="check how this project is set up for agents (reads files, runs no model)")
    dr.add_argument("--cwd", metavar="DIR", help="the project (default: this folder)")
    dr.set_defaults(func=cmd_doctor)

    rg = sub.add_parser("review-guide", help="draft a review standard (REVIEW.md) for this project from its files")
    rg.add_argument("--write", action="store_true", help="write it to REVIEW.md instead of printing it")
    rg.add_argument("--force", action="store_true", help="with --write: replace an existing review standard")
    rg.add_argument("--cwd", metavar="DIR", help="the project (default: this folder)")
    rg.set_defaults(func=cmd_review_guide)
    return parser


def cmd_chat(args: argparse.Namespace) -> int:
    from . import chat

    cfg = _checked_config(args)
    opts = orchestrator.RunOptions(workdir=Path(getattr(args, "cwd", None) or ".").resolve(),
                                   access=getattr(args, "access", None))
    return chat.run_chat(cfg, opts, continue_=getattr(args, "continue_", False))


def cmd_reception(args: argparse.Namespace) -> int:
    """Plain `agent-hopper`: open the receptionist's own CLI with the team as tools."""
    from . import reception

    cfg = _checked_config(args)
    workdir = Path(getattr(args, "cwd", None) or ".").resolve()
    if not getattr(args, "quiet", False):
        cfg = offer_checks(cfg, workdir)
        offer_review_standard(cfg, workdir)
        _warn_no_git(cfg, workdir)
    front = cfg.front_role()
    if front != config_mod.RECEPTIONIST:
        if front and cfg.roles[front].partner:  # a pair: the chair's own CLI, the partner in the background
            return cmd_pair_front(args, cfg, front)
        if front:
            return cmd_role_front(args, cfg, front)
        display.error("the config has no roles")
        return 2
    rec = cfg.roles[config_mod.RECEPTIONIST]
    try:
        provider = registry.get(rec.primary.provider)()
    except registry.ProviderLoadError as exc:
        display.error(str(exc))
        return 2
    store = SessionStore(workdir)
    previous = store.receptionist()
    resume = session_id = None
    if getattr(args, "continue_", False):
        if previous and previous.get("provider") == provider.name and provider.can_resume_interactive:
            resume = previous["session_id"]
        elif provider.name == "codex":
            resume = "last"  # no id recorded (e.g. --no-status): this folder's latest Codex session
        else:
            display.notice(f"no earlier receptionist session in {provider.display_name} here; starting a new one")
    elif provider.can_resume_interactive and provider.name == "claude":
        import uuid
        session_id = str(uuid.uuid4())  # known now, so `agent-hopper -c` can reopen it
    instructions = reception.instructions(cfg) + (reception.resume_notes(cfg, workdir) if resume else "")
    kind = None if getattr(args, "no_status", False) else provider.status_line
    server = reception.server_spec(cfg.path, workdir, getattr(args, "access", None), statusline=kind == "mcp")
    status = None
    if kind:
        status = StatusLine(command=_statusline_command(cfg.path, workdir), mcp_server=server.name,
                            mcp_tool=reception.STATUS_TOOL)
    command = provider.interactive_command(instructions=instructions, mcp_servers=[server],
                                           model=rec.primary.model, effort=rec.primary.effort, status=status,
                                           resume=resume, session_id=session_id, **_guard(provider, cfg, rec))
    if command is None or not provider.is_installed():
        why = "is not installed" if not provider.is_installed() else "cannot take instructions and tools"
        display.notice(f"{provider.display_name} {why}; using agent-hopper's own chat")
        return cmd_chat(args)
    if session_id:
        store.set_receptionist(provider.name, session_id)
    if not getattr(args, "quiet", False):
        if resume:
            subtitle = f"continuing in {provider.display_name}"
            footer = "earlier conversation, team sessions and cut-off jobs restored"
        else:
            subtitle = f"receptionist in {provider.display_name}"
            footer = "job logs: .agent-hopper/logs/" + \
                ("   ·   continue the last session: agent-hopper -c" if previous else "")
        display.team_banner(cfg, sys.stderr, subtitle=subtitle, footer=footer)
    os.chdir(workdir)
    os.execvpe(command.argv[0], command.argv, {**os.environ, **command.env})  # the CLI takes over the terminal
    return 0  # not reached


def _guard(provider, cfg: config_mod.Config, rc: config_mod.RoleConfig) -> dict:
    """What the CLI must refuse ([safety]) and whether its shell commands are
    sandboxed, for CLIs that take them (Provider.supports_guard)."""
    if not getattr(provider, "supports_guard", False):
        return {}
    return {"deny": tuple(dict.fromkeys([*cfg.safety.rules(), *rc.acceptance_rules()])), "sandbox": rc.sandbox}


def _delegate_servers(cfg: config_mod.Config, role: str, provider, workdir: Path, access: str | None) -> list:
    """The delegate tool for a role you talk to in its own CLI, when it delegates."""
    if not delegate_mod.delegate_roles(cfg, role) or not provider.supports_mcp:
        return []
    return [delegate_mod.server_spec(cfg.path, workdir, access, role=role)]


def cmd_role_front(args: argparse.Namespace, cfg: config_mod.Config, role: str) -> int:
    """Plain `agent-hopper` when the role you talk to has no partner: open that
    role's own CLI, with its delegate tool when it hands subtasks on."""
    import uuid

    workdir = Path(getattr(args, "cwd", None) or ".").resolve()
    rc = cfg.roles[role]
    try:
        provider = registry.get(rc.primary.provider)()
    except registry.ProviderLoadError as exc:
        display.error(str(exc))
        return 2
    if not provider.supports_lead_cli or not provider.is_installed():
        why = "is not installed" if not provider.is_installed() else "cannot be opened as the role you talk to"
        display.notice(f"{provider.display_name} {why}; using agent-hopper's own chat")
        return cmd_chat(args)
    store = SessionStore(workdir)
    previous = store.agent("front", role)
    resume = session_id = None
    if getattr(args, "continue_", False):
        if previous and previous.get("provider") == provider.name and previous.get("session_id"):
            resume = previous["session_id"]
        elif provider.name == "codex":
            resume = "last"
        else:
            display.notice(f"no earlier {role} session in {provider.display_name} here; starting a new one")
    elif provider.name == "claude":
        session_id = str(uuid.uuid4())  # known now, so `agent-hopper -c` can reopen it
    access = config_mod.effective_access(rc.access, getattr(args, "access", None))
    servers = _delegate_servers(cfg, role, provider, workdir, getattr(args, "access", None))
    about = rc.about
    text = (f"You are the {role} agent of this project" + (f": {about}." if about else ".")
            + " agent-hopper runs you; the user talks to you here.")
    if servers:
        text += "\n\n" + delegate_mod.delegator_instructions(cfg, role)
    if rc.acceptance:
        from .checks import ACCEPTANCE_NOTE
        text += "\n\n" + ACCEPTANCE_NOTE.format(path=rc.acceptance)
    if access in ("auto", "full"):
        from . import longjobs
        text += "\n\n" + longjobs.instructions()
    kind = None if getattr(args, "no_status", False) else provider.status_line
    # Only a command status line: the delegate server has no status resource for Codex's footer.
    status = StatusLine(command=_statusline_command(cfg.path, workdir), mcp_server="", mcp_tool="") \
        if kind == "command" else None
    command = provider.interactive_command(instructions=text, mcp_servers=servers, model=rc.primary.model,
                                           effort=rc.primary.effort, status=status, resume=resume,
                                           session_id=session_id, access=access, **_guard(provider, cfg, rc))
    if command is None:
        display.notice(f"{provider.display_name} cannot take instructions and tools; using agent-hopper's own chat")
        return cmd_chat(args)
    if session_id:
        store.set_agent("front", role, provider=provider.name, agent=rc.primary.describe(), session_id=session_id)
    if not getattr(args, "quiet", False):
        targets = delegate_mod.delegate_roles(cfg, role)
        display.team_banner(cfg, sys.stderr, subtitle=f"{role} in {provider.display_name}",
                            footer=(f"hands subtasks to: {', '.join(targets)}" if servers else "talking to one agent")
                                   + ("   ·   continued" if resume else "   ·   continue later: agent-hopper -c"))
    os.chdir(workdir)
    os.execvpe(command.argv[0], command.argv, {**os.environ, **command.env})
    return 0  # not reached


def cmd_pair_front(args: argparse.Namespace, cfg: config_mod.Config, role: str = "lead") -> int:
    """Plain `agent-hopper` when the role you talk to is a pair: open its
    chair's own CLI (or the partner's if the chair is out of quota), with hooks
    that send every message to the partner too, and the partner as tools."""
    import shutil
    import uuid

    from . import front as front_mod
    from . import pair as pair_mod

    workdir = Path(getattr(args, "cwd", None) or ".").resolve()
    providers = orchestrator.load_providers(cfg, display.warning)
    opts = orchestrator.RunOptions(workdir=workdir, access=getattr(args, "access", None))
    try:
        session, continuing = pick_session(workdir, role, name=getattr(args, "session", None),
                                           continue_=getattr(args, "continue_", False))
    except ValueError as exc:
        display.error(str(exc))
        return 2
    pair = pair_mod.Pair(cfg, providers, opts, role=role, session=session)
    if not continuing:  # a new conversation: new sessions for both
        pair.reset()
        shutil.rmtree(front_mod.inbox_dir(workdir, role, session), ignore_errors=True)
    others = [i.name for i in pair_mod.sessions(workdir, role) if i.open and i.name != session]
    if others:
        display.warning(f"another session is open in this project ({', '.join(others)}): both work on the same "
                        "files, so keep them to different parts")
    def can_lead(spec: config_mod.AgentSpec) -> bool:
        provider = providers.get(spec.provider)
        return bool(provider and provider.supports_lead_cli and provider.is_installed())

    picked = front_mod.pick_front(pair, can_lead)
    if picked is None:
        display.error("both members of the pair are out of quota (agent-hopper quota shows when they reset)")
        return EXIT_QUOTA
    member, spec = picked
    provider = providers.get(spec.provider)
    if provider is None or not provider.supports_lead_cli or not provider.is_installed():
        display.notice(f"{spec.provider} cannot be the {role}'s CLI here; using agent-hopper's own chat")
        return cmd_chat(args)

    resume = session_id = None
    if continuing and member.session and member.spec == spec:
        resume = member.session
    elif provider.name == "claude":
        session_id = str(uuid.uuid4())  # known now, so the partner and `agent-hopper -c` can reopen it
    catch_up = ""
    if continuing:
        turns = pair.store.turns()
        catch_up = pair.context(member, turns, fresh=resume is None)
    member.spec, member.session, member.out = spec, resume or session_id, None
    if turns_n := (pair.store.turns() or [{"n": 0}])[-1]["n"]:
        member.seen = turns_n
    pair.save_member(member)

    partner = pair.other(member)
    if member is pair.b:
        display.notice(f"{pair.a.chain.primary.describe()} is out of quota: {spec.describe()} leads this session, "
                       f"and {pair.a.name} rejoins when its quota is back")
    access = config_mod.effective_access(cfg.roles[role].access, getattr(args, "access", None))
    hooks = front_mod.write_hooks(workdir, cfg.path, member.key, role, session)
    kind = None if getattr(args, "no_status", False) else provider.status_line
    server = front_mod.server_spec(cfg.path, workdir, member.key, getattr(args, "access", None),
                                   statusline=kind == "mcp", role=role, session=session)
    status = StatusLine(command=_statusline_command(cfg.path, workdir), mcp_server=server.name,
                        mcp_tool="statusline") if kind else None
    command = provider.interactive_command(
        instructions=front_mod.instructions(pair, member, hooks=True, catch_up=catch_up),
        mcp_servers=[server, *_delegate_servers(cfg, role, provider, workdir, getattr(args, "access", None))],
        model=spec.model, effort=spec.effort, status=status, resume=resume,
        session_id=session_id, access=access, hooks=hooks, **_guard(provider, cfg, cfg.roles[role]))
    if command is None:
        display.notice(f"{provider.display_name} cannot take instructions and tools; using agent-hopper's own chat")
        return cmd_chat(args)
    if not getattr(args, "quiet", False):
        display.team_banner(cfg, sys.stderr, subtitle=f"{role} in {provider.display_name}, "
                                                      f"{partner.chain.primary.describe()} as partner",
                            footer=(f"the {role} decides when the partner joins · \"pair: ...\" sends it to both"
                                    if cfg.roles[role].partner_when == "auto" else
                                    f"every message also goes to the partner · \"solo: ...\" keeps it with the {role}")
                                   + f"   ·   session {session}"
                                   + (", continued" if continuing else
                                      f": back to it later with agent-hopper --session {session}"))
    pair_mod.touch_session(workdir, role, session, pid=os.getpid())  # exec keeps this pid for the CLI
    os.chdir(workdir)
    os.execvpe(command.argv[0], command.argv, {**os.environ, **command.env})
    return 0  # not reached


def _when(iso: str) -> str:
    try:
        return datetime.fromisoformat(iso).astimezone().strftime("%b %d %H:%M")
    except ValueError:
        return iso[:16]


def describe_session(info) -> str:
    title = f"\"{info.title}\"" if info.title else "(no message yet)"
    return (f"{info.name:<10} {_when(info.used):<13} {info.turns:>3} message(s)  {title}"
            + ("  [open now]" if info.open else ""))


def pick_session(workdir: Path, role: str, *, name: str | None, continue_: bool, ask=None,
                 say=print) -> tuple[str, bool]:
    """Which conversation with the role's pair to open, and whether it goes on
    from where it was. --session NAME: that one (a new one if there is none by
    that name). -c: the only one, or the one you pick. Neither: a new one."""
    from . import pair as pair_mod
    known = pair_mod.sessions(workdir, role)
    if name:
        name = name.strip().lower()
        if not pair_mod.SESSION_NAME.match(name):
            raise ValueError("a session name is lowercase letters, digits, - and _ (up to 40)")
        return name, any(i.name == name for i in known)
    if not continue_:
        return pair_mod.new_session_name(workdir, role), False
    if not known:
        return pair_mod.MAIN, False
    if len(known) == 1:
        return known[0].name, True
    if ask is None:
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            return known[0].name, True  # no one to ask: the last used

        def ask(prompt: str, default: str) -> str:
            try:
                return input(f"{prompt} [{default}]: ").strip() or default
            except (EOFError, KeyboardInterrupt):
                print()
                raise SystemExit(130) from None
    say("Sessions in this project, the last used first:")
    for i, info in enumerate(known, 1):
        say(f"  {i}. {describe_session(info)}")
    while True:
        answer = ask("Which one do you want to go back to? Number or name", "1").strip().lower()
        if answer.isdigit() and 1 <= int(answer) <= len(known):
            return known[int(answer) - 1].name, True
        if any(i.name == answer for i in known):
            return answer, True
        say(f"  pick a number from 1 to {len(known)}, or one of the names")


def cmd_sessions(args: argparse.Namespace) -> int:
    """The conversations with the pair you talk to, in this project."""
    from . import pair as pair_mod
    try:
        cfg = _load_config(args)
    except config_mod.ConfigError as exc:
        display.error(str(exc))
        return 2
    if cfg is None:
        display.error("no setup file here (agent-hopper configure makes one)")
        return 2
    workdir = Path(args.cwd or ".").resolve()
    role = cfg.front_role()
    if not role or role == config_mod.RECEPTIONIST or not cfg.roles[role].partner:
        print("Sessions are kept for a pair you talk to; this setup has none, so agent-hopper -c reopens the "
              "last conversation.")
        return 0
    if args.action == "forget":
        if not args.name:
            display.error("say which: agent-hopper sessions forget <name>")
            return 2
        info = pair_mod.session_info(workdir, role, args.name)
        if info is None:
            display.error(f"no session named {args.name!r}")
            return 2
        if info.open:
            display.error(f"{args.name} is open now; close it first")
            return 2
        pair_mod.forget_session(workdir, role, args.name)
        display.success(f"forgot session {args.name} (the agents' own CLI histories are not touched)")
        return 0
    known = pair_mod.sessions(workdir, role)
    if not known:
        print("No sessions here yet. agent-hopper starts one.")
        return 0
    for info in known:
        print(describe_session(info))
    print("\nBack to one: agent-hopper --session <name>   (agent-hopper -c lets you pick)")
    return 0


def cmd_pair_hook(args: argparse.Namespace) -> int:
    """Run by the lead's CLI on its hooks. Never fails the CLI: on any error it
    prints nothing useful and exits 0."""
    from . import front as front_mod
    from . import pair as pair_mod
    try:
        payload = json.loads(sys.stdin.read() or "{}")
        cfg = config_mod.load(args.config)
        opts = orchestrator.RunOptions(workdir=Path(args.cwd).resolve())
        pair = pair_mod.Pair(cfg, {}, opts, role=args.role, session=args.session)
        out = (front_mod.on_prompt(pair, args.front, payload) if args.event == "prompt"
               else front_mod.on_stop(pair, payload))
    except Exception as exc:  # noqa: BLE001
        print(f"agent-hopper pair-hook: {exc}", file=sys.stderr)
        return 0
    if out:
        print(json.dumps(out, ensure_ascii=False))
    return 0


def cmd_mcp_pair(args: argparse.Namespace) -> int:
    from . import front as front_mod
    cfg = _load_config(args)
    if cfg is None:
        print("agent-hopper mcp-pair: no config", file=sys.stderr)
        return 2
    opts = orchestrator.RunOptions(workdir=Path(args.cwd).resolve(), access=args.max_access)
    _exit_on_signals()
    front_mod.Desk(cfg, opts, args.front, statusline=args.statusline, role=args.role, session=args.session).serve()
    return 0


def cmd_mcp_receptionist(args: argparse.Namespace) -> int:
    from . import reception

    cfg = _load_config(args)
    if cfg is None:
        print("agent-hopper mcp-receptionist: no config", file=sys.stderr)
        return 2
    opts = orchestrator.RunOptions(workdir=Path(args.cwd).resolve(), access=args.max_access)
    _exit_on_signals()
    reception.Reception(cfg, opts, statusline=args.statusline).serve()
    return 0


def _exit_on_signals() -> None:
    """For agent-hopper's MCP servers: when the CLI that started them stops
    them with a signal, unwind normally, so running agents are stopped and
    their jobs marked as interrupted (and resumable)."""
    import signal

    def stop(signum, frame):
        raise SystemExit(0)

    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, stop)


def _statusline_command(config_path: Path, workdir: Path) -> str:
    """The shell command a CLI's status line runs: `agent-hopper statusline`
    with this interpreter, so it works without installing too."""
    import shlex
    argv = [*proc_mod.self_command(), "--config", str(Path(config_path).resolve()),
            "statusline", "--cwd", str(Path(workdir).resolve())]
    env = "" if proc_mod.self_pythonpath() is None else f"PYTHONPATH={shlex.quote(proc_mod.PACKAGE_ROOT)} "
    return env + " ".join(shlex.quote(a) for a in argv)


def cmd_statusline(args: argparse.Namespace) -> int:
    """Print the live status (team, quota, jobs) for a CLI's status line.
    Reads the CLI's JSON from stdin when there is any (Claude Code passes its
    own limits there)."""
    from . import status as status_mod
    cfg = _load_config(args)
    if cfg is None:
        print("agent-hopper: no config")
        return 0
    data = {}
    if not sys.stdin.isatty():
        try:
            data = json.loads(sys.stdin.read() or "{}")
        except ValueError:
            data = {}
    live = {"claude": w} if (w := status_mod.live_claude(data)) else {}
    workdir = Path(args.cwd or data.get("cwd") or ".").resolve()
    if isinstance(data.get("session_id"), str):  # follows /clear and the like
        SessionStore(workdir).set_receptionist("claude", data["session_id"])
    built = status_mod.build(cfg, workdir, live=live)
    print(status_mod.to_ansi(built, color=not os.environ.get("NO_COLOR")))
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["help"]:  # agent-hopper help [command]
        argv = [*argv[1:2], "--help"] if len(argv) > 1 else ["--help"]
    if argv in (["-h"], ["--help"]):
        print(top_help())
        return 0
    args = build_parser().parse_args(argv)
    if args.command is None:  # plain `agent-hopper`: the receptionist in its own CLI
        return cmd_reception(args)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
