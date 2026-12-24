"""Actor-critic: an optional critic reviews a role's work, and the actor fixes
what the critic finds, for at most `critic_rounds` rounds.

    actor does the task ──▶ critic reviews (read-only) ──▶ approve: done
                 ▲                                   │
                 └──────── revise: issues ───────────┘   (until critic_rounds)

- Configured per role: [roles.<name>] critic = {...}, critic_rounds = N.
- The critic only reads: it inspects the working directory itself and
  answers {"verdict": "approve" | "revise", "issues": [...]}.
- The actor gets the issues back. The agent that did the work, primary or
  fallback, gets its own session resumed (it remembers everything); if
  another agent has to do the fix, a fresh prompt carries the task, the last
  report and the issues instead.
- Both sides run as chains, so preflight quota checks and handover apply.
  The critic keeps its own session across rounds, so it can check whether
  its earlier issues were fixed.
- A critic that is unavailable or gives an unreadable answer ends the review;
  the actor's work stands and the result says it was not fully reviewed.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from .config import AgentSpec, HandoverRules, RoleConfig
from .handover import ChainResult, HandoverRunner, Resume
from .providers.base import Provider

APPROVE, REVISE = "approve", "revise"

CRITIC_PROMPT = """You are the reviewer for another AI agent's work. Check it; do not fix it yourself \
and do not change any files.

Inspect the working directory yourself; the agent's report may be incomplete or wrong. Check:
- Does the result do everything the task asks?
- Are there bugs, broken files, or missing pieces?
- Would a careful senior engineer accept it?
Do not ask for changes in style or for extras the task did not ask for.

Reply with JSON only, no other text:
{{"verdict": "approve" or "revise", "issues": ["<specific, actionable problem>", ...]}}
Use "revise" only for real problems, and then list every one of them.

# Task

{task}

# The agent's report

{report}
"""

RECHECK_PROMPT = """The agent says it addressed your issues. Its new report is below. Check the files \
again: are your earlier issues really fixed, and did the fixes break anything? Same JSON format, \
JSON only.

# The agent's report

{report}
"""

FIX_PROMPT = """A reviewer ({critic}) checked your work and found problems:

{issues}

Fix them, check your fixes, then report what you changed."""

FRESH_FIX_PROMPT = """You are continuing another agent's work on a task. A reviewer ({critic}) checked \
the work and found problems. Look at the current files, fix the problems, check your fixes, then \
report what you changed.

# Task

{task}

# The previous agent's report

{report}

# Problems found by the reviewer

{issues}
"""


def parse_verdict(text: str) -> tuple[str, list[str]] | None:
    """Find {"verdict": ..., "issues": [...]} in the critic's reply, even inside
    a code fence or with text around it."""
    decoder = json.JSONDecoder()
    text = text or ""
    for start in (i for i, ch in enumerate(text) if ch == "{"):
        try:
            data, _ = decoder.raw_decode(text, start)
        except json.JSONDecodeError:
            continue
        if not isinstance(data, dict):
            continue
        verdict = str(data.get("verdict", "")).strip().lower()
        if verdict not in (APPROVE, REVISE):
            continue
        issues = [str(i).strip() for i in (data.get("issues") or []) if str(i).strip()]
        if verdict == REVISE and not issues:
            return APPROVE, []  # "revise" with nothing to fix is an approval
        return verdict, issues
    return None


def _bullets(issues: list[str]) -> str:
    return "\n".join(f"{n}. {issue}" for n, issue in enumerate(issues, 1))


@dataclass
class Review:
    round: int
    critic: AgentSpec
    verdict: str | None  # approve / revise / None (no usable answer)
    issues: list[str] = field(default_factory=list)
    note: str = ""


@dataclass
class ReviewedResult:
    chain: ChainResult  # the actor's last chain
    reviews: list[Review] = field(default_factory=list)
    chains: list[ChainResult] = field(default_factory=list)  # every actor chain, in order
    critic_session: str | None = None  # the critic's session after the last review

    @property
    def ok(self) -> bool:
        return self.chain.ok

    @property
    def approved(self) -> bool | None:
        """True: critic approved. False: issues remained. None: no review happened."""
        if not self.reviews or self.reviews[-1].verdict is None:
            return None
        return self.reviews[-1].verdict == APPROVE

    @property
    def final_text(self) -> str:
        return self.chain.final_text

    @property
    def handoffs(self) -> list[Path]:
        return [p for c in self.chains for p in c.handoffs]

    def summary(self) -> str:
        if not self.reviews:
            return "not reviewed"
        last = self.reviews[-1]
        if last.verdict == APPROVE:
            return f"approved by the critic after {len(self.reviews)} review(s)"
        if last.verdict == REVISE:
            return f"critic still had {len(last.issues)} issue(s) after {len(self.reviews)} review(s)"
        return f"review incomplete: {last.note}"


Notice = Callable[[str], None]


class ReviewedRunner:
    """Runs a role's chain, then the actor-critic loop when the role has a critic."""

    def __init__(self, role: RoleConfig, rules: HandoverRules, providers: dict[str, Provider], *,
                 workdir: Path, critic_timeout: float | None = 900.0, **runner_kwargs) -> None:
        self.role, self.rules, self.providers = role, rules, providers
        self.workdir, self.critic_timeout = Path(workdir), critic_timeout
        self.kwargs = runner_kwargs
        self.notice: Notice = runner_kwargs.get("on_notice") or (lambda text: None)

    def _actor(self) -> HandoverRunner:
        return HandoverRunner(self.role, self.rules, self.providers, workdir=self.workdir, **self.kwargs)

    def _critic(self) -> HandoverRunner:
        critic_role = RoleConfig(f"{self.role.name}-critic", self.role.critic, [])  # type: ignore[arg-type]
        kwargs = {k: v for k, v in self.kwargs.items() if k in ("on_event", "on_notice", "poll_interval")}
        return HandoverRunner(critic_role, self.rules, self.providers, workdir=self.workdir,
                              access="read-only", timeout=self.critic_timeout, **kwargs)

    def run(self, task: str, *, prompt: str | None = None, resume: Resume | str | None = None,
            review: bool = True, critic_resume: str | None = None,
            critic_prompt: str | None = None) -> ReviewedResult:
        """critic_resume: a session of the critic's agent to review in (a pair's
        partner reviews in the session where it discussed the work).
        critic_prompt: the first review's prompt instead of CRITIC_PROMPT, with
        the same {task} and {report} fields."""
        chain = self._actor().run(task, prompt=prompt, resume=resume)
        result = ReviewedResult(chain, chains=[chain])
        critic = self.role.critic
        if not review or critic is None or not chain.ok:
            return result

        critic_session: str | None = critic_resume
        for round_no in range(1, self.role.critic_rounds + 1):
            self.notice(f"{self.role.name}: critic review {round_no}/{self.role.critic_rounds} "
                        f"by {critic.describe()}")
            report = result.chain.final_text or "(the agent gave no report)"
            doer = next((a.agent for a in reversed(result.chain.attempts) if a.result), None)
            if doer == critic:  # it took the work over: nobody else is left to check it
                result.reviews.append(Review(round_no, critic, None, note="the critic did the work itself"))
                self.notice(f"{self.role.name}: {critic.describe()} did the work itself, so it is not reviewed")
                break
            prompt_text = (RECHECK_PROMPT.format(report=report) if critic_session and round_no > 1
                           else (critic_prompt or CRITIC_PROMPT).format(task=task.strip(), report=report))
            critic_chain = self._critic().run(prompt_text, resume=critic_session)
            if not critic_chain.ok:
                why = "critic unavailable" + (" (out of quota)" if critic_chain.out_of_quota else "")
                result.reviews.append(Review(round_no, critic, None, note=why))
                self.notice(f"{self.role.name}: {why}; keeping the work as it is")
                break
            critic_session = critic_chain.final.session_id if critic_chain.final else None
            result.critic_session = critic_session
            parsed = parse_verdict(critic_chain.final_text)
            if parsed is None:
                result.reviews.append(Review(round_no, critic, None, note="unreadable critic answer"))
                self.notice(f"{self.role.name}: could not read the critic's verdict; keeping the work")
                break
            verdict, issues = parsed
            result.reviews.append(Review(round_no, critic, verdict, issues))
            if verdict == APPROVE:
                self.notice(f"{self.role.name}: critic approved")
                break
            self.notice(f"{self.role.name}: critic asks for {len(issues)} fix(es):\n" + _bullets(issues))
            if round_no == self.role.critic_rounds:
                self.notice(f"{self.role.name}: no review rounds left; issues remain")
                break

            # Send the issues back to the actor.
            last_agent = next((a for a in reversed(result.chain.attempts) if a.result), None)
            fresh_fix = FRESH_FIX_PROMPT.format(critic=critic.describe(), task=task.strip(),
                                                report=report, issues=_bullets(issues))
            if last_agent is not None and last_agent.result.session_id:
                # Back to the agent that did the work, primary or fallback; if
                # another one runs instead, it gets the whole picture.
                fix = FIX_PROMPT.format(critic=critic.describe(), issues=_bullets(issues))
                chain = self._actor().run(task, prompt=fix, fresh_prompt=fresh_fix,
                                          resume=(last_agent.agent, last_agent.result.session_id))
            else:
                chain = self._actor().run(task, prompt=fresh_fix)
            result.chain = chain
            result.chains.append(chain)
            if not chain.ok:
                self.notice(f"{self.role.name}: the fix run failed; stopping the review")
                break
        return result
