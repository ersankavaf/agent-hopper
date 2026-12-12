"""Running one role of a configured team: shared by `agent-hopper run` and the
interactive chat. Puts together delegation, per-role access, handover and the
actor-critic review for a role, then runs it.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import config as config_mod
from . import delegate as delegate_mod
from . import registry
from . import run as run_mod
from . import status as status_mod
from .sessions import SessionStore
from .config import AgentSpec, Config, RoleConfig
from .providers.base import Provider
from .review import ReviewedResult, ReviewedRunner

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
             resume: str | None = None) -> tuple[RoleConfig, ReviewedResult]:
    """Run `task` with the role's chain. `prompt` is what the first agent gets
    (default: the task); `resume` continues the primary agent's session."""
    role = prepare_role(cfg, role_name, opts)
    job = status_mod.JobBoard(opts.workdir).start(role_name, task) if opts.track else None
    if job is not None:
        on_event, on_notice = _tracked(job, on_event, on_notice, role=role, role_name=role_name,
                                       store=SessionStore(opts.workdir), task=task)
    system, servers = opts.system, []
    lead_provider = providers.get(role.primary.provider)
    if role.name == "lead" and opts.delegate and delegate_mod.delegate_roles(cfg):
        if lead_provider is not None and not lead_provider.supports_mcp:
            on_notice(f"lead runs on {lead_provider.name}, which cannot load MCP servers per run; "
                      "it will do every subtask itself")
        else:
            system = delegate_mod.lead_instructions(cfg) + (f"\n\n{opts.system}" if opts.system else "")
            servers = [delegate_mod.server_spec(cfg.path, opts.workdir, opts.access,
                                                parent_job=job.data["id"] if job else None)]
            on_notice("lead can delegate to: " + ", ".join(delegate_mod.delegate_roles(cfg)))

    access = config_mod.effective_access(role.access, opts.access)
    on_notice(f"{role.name} access: {access}" + (" (from the config)" if role.access and access == role.access
                                                  else ""))
    if role.critic and opts.review:
        on_notice(f"{role.name} work will be reviewed by {role.critic.describe()} "
                  f"(up to {role.critic_rounds} round(s))")
    runner = ReviewedRunner(role, cfg.handover, providers, workdir=opts.workdir, access=access,
                            timeout=opts.timeout, poll_interval=opts.poll_interval, system_prompt=system,
                            mcp_servers=servers, on_event=on_event, on_notice=on_notice)
    try:
        reviewed = runner.run(task, prompt=prompt, resume=resume, review=opts.review)
    except BaseException:
        if job is not None:
            job.finish("stopped")
        raise
    if job is not None:
        job.finish(finish_state(reviewed.chain))
        if not run_mod.SHUTDOWN.is_set():  # cut off: keep the session recorded mid-run
            session = last_session(role, reviewed)
            SessionStore(opts.workdir).set_agent("roles", role_name, provider=role.primary.provider,
                                                 agent=role.primary.describe(), session_id=session)
    return role, reviewed


def finish_state(chain) -> str:
    if run_mod.SHUTDOWN.is_set() and not chain.ok:
        return "interrupted"
    return "done" if chain.ok else ("quota" if chain.out_of_quota else "failed")


def _tracked(job: status_mod.Job, on_event: EventHook, on_notice: Notice, *, role: RoleConfig,
             role_name: str, store: SessionStore, task: str, kind: str = "roles") -> tuple[EventHook, Notice]:
    """Wrap the hooks so the job's entry follows the agent and its last step,
    and the role's session is recorded the moment its agent reports it."""
    def event_hook(spec, event) -> None:
        job.update(agent=spec.describe(), step=status_mod.step_text(event))
        if event.kind == run_mod.SESSION and spec == role.primary and event.data.get("session_id"):
            job.data["session_id"] = event.data["session_id"]
            store.set_agent(kind, role_name, provider=spec.provider, agent=spec.describe(),
                            session_id=event.data["session_id"], task=task)
        on_event(spec, event)

    def notice_hook(text: str) -> None:
        job.update(step=status_mod.notice_step(text))
        on_notice(text)

    return event_hook, notice_hook


def agents_used(reviewed: ReviewedResult) -> list[str]:
    return list(dict.fromkeys(a.agent.describe() for c in reviewed.chains for a in c.attempts if a.result))


def status_line(role: RoleConfig, reviewed: ReviewedResult, opts: RunOptions) -> str:
    chain = reviewed.chain
    status = "done" if chain.ok else ("OUT OF QUOTA" if chain.out_of_quota else "failed")
    handoffs = reviewed.handoffs
    return (f"{status}; agents used: {', '.join(agents_used(reviewed)) or 'none'}"
            + (f"; {len(handoffs)} handover(s)" if handoffs else "")
            + (f"; {reviewed.summary()}" if role.critic and opts.review else ""))


def last_session(role: RoleConfig, reviewed: ReviewedResult) -> str | None:
    """The session to resume for a follow-up: only when the role's primary did
    the last piece of work (resume always goes to the primary)."""
    for chain in reversed(reviewed.chains):
        for attempt in reversed(chain.attempts):
            if attempt.result is not None:
                if attempt.agent == role.primary and attempt.result.session_id:
                    return attempt.result.session_id
                return None
    return None
