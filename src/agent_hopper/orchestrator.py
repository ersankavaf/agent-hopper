"""Running one role of a configured team: shared by `agent-hopper run` and the
interactive chat. Puts together delegation, per-role access, handover and the
actor-critic review for a role, then runs it.
"""

from __future__ import annotations

import dataclasses
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from . import checks as checks_mod
from . import config as config_mod
from . import delegate as delegate_mod
from . import impact, registry
from . import run as run_mod
from . import status as status_mod
from .config import AgentSpec, Config, RoleConfig
from .handover import Resume, SessionHook
from .providers.base import Provider
from .review import ReviewedResult, ReviewedRunner
from .sessions import SessionStore

Notice = Callable[[str], None]
EventHook = Callable[..., None]


@dataclass
class RunOptions:
    workdir: Path
    access: str | None = None  # the run's --access: level for roles without one, and a ceiling
    timeout: float | None = None
    poll_interval: float = 60.0
    system: str | None = None  # extra instructions for the role's agents
    delegate: bool = True
    review: bool = True
    handover: bool = True
    model: str | None = None  # overrides for the role's primary agent
    effort: str | None = None
    track: bool = True  # put the job on .agent-hopper/jobs/ for the live status


def load_providers(cfg: Config, warn: Notice) -> dict[str, Provider]:
    providers: dict[str, Provider] = {}
    for _, _, spec in cfg.agents():
        if spec.provider not in providers:
            try:
                providers[spec.provider] = registry.get(spec.provider)()
            except registry.ProviderLoadError as exc:
                warn(str(exc))
    return providers


def prepare_role(cfg: Config, role_name: str, opts: RunOptions) -> RoleConfig:
    if role_name not in cfg.roles:
        raise KeyError(f"the config has no [roles.{role_name}]")
    role = cfg.roles[role_name]
    if not opts.handover:
        role = dataclasses.replace(role, fallbacks=[])
    if opts.model or opts.effort:
        p = role.primary
        role = dataclasses.replace(role, primary=AgentSpec(p.provider, opts.model or p.model, opts.effort or p.effort))
    return role


def run_role(cfg: Config, role_name: str, task: str, *, providers: dict[str, Provider], opts: RunOptions,
             on_event: EventHook, on_notice: Notice, prompt: str | None = None,
             resume: Resume | str | None = None,
             critic_prompt: str | None = None, fresh_prompt: str | None = None,
             review: Callable[..., bool] | None = None) -> tuple[RoleConfig, ReviewedResult]:
    """Run `task` with the role's chain. `prompt` is what the first agent gets
    (default: the task); `resume` continues a session: (agent, session id) or
    the primary agent's session id. `review` decides after the work whether the
    critic looks at it (default: it does, unless opts.review is off)."""
    role = prepare_role(cfg, role_name, opts)
    job = status_mod.JobBoard(opts.workdir).start(role_name, task) if opts.track else None
    on_session = None
    if job is not None:
        on_event, on_notice, on_session = _tracked(job, on_event, on_notice, role_name=role_name,
                                                   store=SessionStore(opts.workdir), task=task)
    system, servers = opts.system, []
    doer = providers.get(role.primary.provider)
    targets = delegate_mod.delegate_roles(cfg, role_name)
    if opts.delegate and targets:
        if doer is not None and not doer.supports_mcp:
            on_notice(f"{role_name} runs on {doer.name}, which cannot load MCP servers per run; "
                      "it will do every subtask itself")
        else:
            system = delegate_mod.delegator_instructions(cfg, role_name) + (f"\n\n{opts.system}" if opts.system
                                                                            else "")
            servers = [delegate_mod.server_spec(cfg.path, opts.workdir, opts.access,
                                                parent_job=job.data["id"] if job else None, role=role_name)]
            on_notice(f"{role_name} can delegate to: " + ", ".join(targets))

    if role.acceptance:
        system = "\n\n".join(s for s in (system, checks_mod.ACCEPTANCE_NOTE.format(path=role.acceptance)) if s)
    access = config_mod.effective_access(role.access, opts.access)
    if access in ("auto", "full"):  # it can start long jobs: say how
        from . import longjobs
        system = "\n\n".join(s for s in (system, longjobs.instructions()) if s)
    on_notice(f"{role.name} access: {access}" + (" (from the config)" if role.access and access == role.access
                                                  else ""))
    if role.critic and opts.review and review is None:
        on_notice(f"{role.name} work will be reviewed by {role.critic.describe()} "
                  f"(up to {role.critic_rounds} round(s))")
    runner = ReviewedRunner(role, cfg.handover, providers, workdir=opts.workdir, access=access,
                            timeout=opts.timeout, poll_interval=opts.poll_interval, system_prompt=system,
                            mcp_servers=servers, on_event=on_event, on_notice=on_notice,
                            on_session=on_session, safety=cfg.safety)
    try:
        reviewed = runner.run(task, prompt=prompt, resume=resume, review=(review or True) if opts.review else False,
                              critic_prompt=critic_prompt, fresh_prompt=fresh_prompt)
    except BaseException:
        if job is not None:
            job.finish("stopped")
        raise
    record_reviews(reviewed, task, opts.workdir)
    if job is not None:
        job.finish(finish_state(reviewed.chain))
        if not run_mod.SHUTDOWN.is_set():  # cut off: keep the session recorded mid-run
            remember(SessionStore(opts.workdir), "roles", role_name, last_session(reviewed))
    return role, reviewed


def record_reviews(reviewed: ReviewedResult, task: str, workdir: Path) -> None:
    """Keep what the critic or partner said and what became of the work, for `agent-hopper stats`."""
    if not reviewed.reviews:
        return
    ledger, id = impact.Ledger(workdir), uuid.uuid4().hex
    doer = next((a.agent.describe() for a in reversed(reviewed.chains[0].attempts) if a.result), "")
    for r in reviewed.reviews:
        ledger.review(id, task=task, doer=doer, reviewer=r.critic.describe(), verdict=r.verdict, issues=r.issues,
                      checks=r.checks, state=r.state)
        ledger.tokens(r.critic.describe(), "review", r.tokens)
    ledger.after(id, checks=impact.codes(reviewed.checks), state=checks_mod.fingerprint(workdir))


def finish_state(chain) -> str:
    if run_mod.SHUTDOWN.is_set() and not chain.ok:
        return "interrupted"
    return "done" if chain.ok else ("quota" if chain.out_of_quota else "failed")


def _tracked(job: status_mod.Job, on_event: EventHook, on_notice: Notice, *, role_name: str,
             store: SessionStore, task: str, kind: str = "roles") -> tuple[EventHook, Notice, SessionHook]:
    """Wrap the hooks so the job's entry follows the agent and its last step,
    and the role's session is recorded the moment its agent reports it."""
    def event_hook(spec, event) -> None:
        job.update(agent=spec.describe(), step=status_mod.step_text(event))
        on_event(spec, event)

    def notice_hook(text: str) -> None:
        job.update(step=status_mod.notice_step(text))
        on_notice(text)

    def session_hook(spec: AgentSpec, session_id: str) -> None:
        job.data["session_id"], job.data["session_agent"] = session_id, spec.describe()
        store.set_agent(kind, role_name, provider=spec.provider, agent=spec.describe(),
                        session_id=session_id, task=task)

    return event_hook, notice_hook, session_hook


def agents_used(reviewed: ReviewedResult) -> list[str]:
    return list(dict.fromkeys(a.agent.describe() for c in reviewed.chains for a in c.attempts if a.result))


def status_line(role: RoleConfig, reviewed: ReviewedResult, opts: RunOptions) -> str:
    chain = reviewed.chain
    status = "done" if chain.ok else ("OUT OF QUOTA" if chain.out_of_quota else "failed")
    handoffs = reviewed.handoffs
    return (f"{status}; agents used: {', '.join(agents_used(reviewed)) or 'none'}"
            + (f"; {len(handoffs)} handover(s)" if handoffs else "")
            + (f"; {reviewed.summary()}" if (role.critic and opts.review) or reviewed.checks else ""))


def last_session(reviewed: ReviewedResult) -> Resume | None:
    """The session to resume for a follow-up: that of the agent, primary or
    fallback, that did the last piece of work."""
    for chain in reversed(reviewed.chains):
        for attempt in reversed(chain.attempts):
            if attempt.result is not None:
                return (attempt.agent, attempt.result.session_id) if attempt.result.session_id else None
    return None


def remember(store: SessionStore, kind: str, role_name: str, session: Resume | None) -> None:
    if session is None:
        store.set_agent(kind, role_name, provider="", agent="", session_id=None)
    else:
        store.set_agent(kind, role_name, provider=session[0].provider, agent=session[0].describe(),
                        session_id=session[1])


