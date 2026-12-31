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
  report and the issues instead. After FRESH_AFTER fixes that did not settle
  it, the next one starts in a new session too, told what was tried.
- Both sides run as chains, so preflight quota checks and handover apply.
  The critic keeps its own session across rounds, so it can check whether
  its earlier issues were fixed.
- A critic that is unavailable, gives an unreadable answer or asks for changes
  without naming any ends the review; the actor's work stands and the result
  says it was not fully reviewed.
- The role's `checks` (checks.py) run after every round of work, with or
  without a critic. A failing check goes back to the actor once before the
  critic is asked, and the critic reads their output: it cannot run them itself.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from . import checks as checks_mod
from . import impact, standards
from .checks import Check
from .config import AgentSpec, HandoverRules, RoleConfig
from .handover import ChainResult, HandoverRunner, Resume
from .providers.base import Provider

APPROVE, REVISE = "approve", "revise"
FRESH_AFTER = 2  # failed fixes in one session, after which the next one starts in a new session

CRITIC_PROMPT = """You are the reviewer for another AI agent's work. Check it; do not fix it yourself \
and do not change any files.

Inspect the working directory yourself; the agent's report may be incomplete or wrong. Check:
- Does the result do everything the task asks?
- Are there bugs, broken files, or missing pieces?
- Would a careful senior engineer accept it?
For each problem say where it is (file:line) and how to see it: the command or input, and the wrong result. If you \
could not confirm it, say that too. When the same mistake is in several places, say so, so that the fix covers all of \
them. A claim in the report without the command and its output is not evidence.
Do not ask for changes in style or for extras the task did not ask for. Mark minor points "minor:", and give five of \
them at most.

Reply with JSON only, no other text:
{{"verdict": "approve" or "revise", "issues": ["<specific, actionable problem>", ...]}}
Use "revise" only for real problems, and then list every one of them.

# Task

{task}

# The agent's report

{report}
"""

RECHECK_PROMPT = """The agent says it addressed your issues. Its new report is below. Check the files \
again: are your earlier issues really fixed, and did the fixes break anything? It may have left an issue as it \
is and said why: if its evidence holds, drop that issue. Same JSON format, JSON only.

# The agent's report

{report}
"""

_WEIGH = """Check each one against the code before you act on it. Fix the real ones with the smallest change that \
does it; do not rewrite what works. If one is wrong, leave the code as it is and give your evidence. Check your \
fixes, then report, for each problem, what you changed or why you did not."""

FIX_PROMPT = """{critic} checked your work and found problems:

{issues}

""" + _WEIGH + "\n"

FRESH_FIX_PROMPT = """You are continuing another agent's work on a task. {critic} checked \
the work and found problems. Look at the current files first. """ + _WEIGH + """

# Task

{task}

# The previous agent's report

{report}

# Problems found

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
    # How the work stood when it was reviewed (see impact.py).
    checks: list[Check] = field(default_factory=list)
    state: str | None = None
    tokens: dict[str, int] = field(default_factory=dict)


@dataclass
class ReviewedResult:
    chain: ChainResult  # the actor's last chain
    reviews: list[Review] = field(default_factory=list)
    chains: list[ChainResult] = field(default_factory=list)  # every actor chain, in order
    critic_session: str | None = None  # the critic's session after the last review
    checks: list[Check] = field(default_factory=list)  # the project's checks, as they stand after the last work

    @property
    def ok(self) -> bool:
        return self.chain.ok

    @property
    def approved(self) -> bool | None:
        """True: critic approved. False: issues remained or a check fails. None: no review happened."""
        if any(c.failed for c in self.checks):
            return False
        if not self.reviews or self.reviews[-1].verdict is None:
            return None
        return self.reviews[-1].verdict == APPROVE

    @property
    def final_text(self) -> str:
        return self.chain.final_text

    @property
    def handoffs(self) -> list[Path]:
        return [p for c in self.chains for p in c.handoffs]

    @property
    def open_issues(self) -> list[str]:
        last = self.reviews[-1] if self.reviews else None
        return [f"check {c.describe()}" for c in self.checks if c.failed] + \
            (last.issues if last and last.verdict == REVISE else [])

    def summary(self) -> str:
        return self._review_summary() + (f"; {checks_mod.summary(self.checks)}" if self.checks else "")

    def _review_summary(self) -> str:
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
        kwargs = {k: v for k, v in self.kwargs.items() if k in ("on_event", "on_notice", "poll_interval", "safety")}
        return HandoverRunner(critic_role, self.rules, self.providers, workdir=self.workdir,
                              access="read-only", timeout=self.critic_timeout, **kwargs)

    def run(self, task: str, *, prompt: str | None = None, resume: Resume | str | None = None,
            review: bool | Callable[[ChainResult], bool] = True, critic_prompt: str | None = None,
            fresh_prompt: str | None = None) -> ReviewedResult:
        """review: whether the critic looks at the work; a function decides that
        once the work is done. critic_prompt: the first review's prompt instead
        of CRITIC_PROMPT, with the same {task} and {report} fields.
        fresh_prompt: see HandoverRunner.run."""
        verified = self.role.checks or self.role.acceptance
        self._before = checks_mod.fingerprint(self.workdir) if verified else None
        self._accepted = checks_mod.acceptance_state(self.workdir, self.role.acceptance) \
            if self.role.acceptance else None
        self._base = checks_mod.head(self.workdir) if self.role.critic else None  # what the review compares with
        chain = self._actor().run(task, prompt=prompt, resume=resume, fresh_prompt=fresh_prompt)
        result = ReviewedResult(chain, chains=[chain])
        critic = self.role.critic
        if not chain.ok:
            return result
        if callable(review):
            review = review(chain)
        if self._before is None or checks_mod.fingerprint(self.workdir) != self._before:
            self._run_checks(result)  # an answer that changed no file needs no tests
        if any(c.failed for c in result.checks):  # no reviewer is needed to know this
            self.notice(f"{self.role.name}: the checks fail; sending the work back once")
            chain = self._send_back(result, task, "agent-hopper ran the project's checks. It",
                                    "\n\n".join(f"{c.describe()}\n\n```\n{c.output}\n```"
                                                for c in result.checks if c.failed)
                                    + "\n\nIf a check failed before your work too and has nothing to do with it, "
                                      "show that instead of changing unrelated code.")
            if not chain.ok:
                self.notice(f"{self.role.name}: the fix run failed; the checks still fail")
                return result
            self._run_checks(result)
        if not review or critic is None:
            return result

        critic_session: str | None = None
        for round_no in range(1, self.role.critic_rounds + 1):
            self.notice(f"{self.role.name}: critic review {round_no}/{self.role.critic_rounds} "
                        f"by {critic.describe()}")
            report = result.chain.final_text or "(the agent gave no report)"
            doer = next((a.agent for a in reversed(result.chain.attempts) if a.result), None)
            if doer == critic:  # it took the work over: nobody else is left to check it
                result.reviews.append(Review(round_no, critic, None, note="the critic did the work itself"))
                self.notice(f"{self.role.name}: {critic.describe()} did the work itself, so it is not reviewed")
                break
            if evidence := checks_mod.report(result.checks):
                report += "\n\n" + evidence
            if changed := checks_mod.changes(self.workdir, self._base):
                report += "\n\n" + changed
            prompt_text = (RECHECK_PROMPT.format(report=report) if critic_session and round_no > 1
                           else standards.review_section(self.workdir)
                           + (critic_prompt or CRITIC_PROMPT).format(task=task.strip(), report=report))
            stood = {"checks": result.checks, "state": checks_mod.fingerprint(self.workdir)}
            critic_chain = self._critic().run(prompt_text, resume=critic_session)
            stood["tokens"] = impact.chain_tokens(critic_chain, self.providers, self.workdir)
            if not critic_chain.ok:
                why = "critic unavailable" + (" (out of quota)" if critic_chain.out_of_quota else "")
                result.reviews.append(Review(round_no, critic, None, note=why, **stood))
                self.notice(f"{self.role.name}: {why}; keeping the work as it is")
                break
            critic_session = critic_chain.final.session_id if critic_chain.final else None
            result.critic_session = critic_session
            parsed = parse_verdict(critic_chain.final_text)
            if parsed is None:
                result.reviews.append(Review(round_no, critic, None, note="unreadable critic answer", **stood))
                self.notice(f"{self.role.name}: could not read the critic's verdict; keeping the work")
                break
            verdict, issues = parsed
            if verdict == REVISE and not issues:  # neither an approval nor something to fix
                result.reviews.append(Review(round_no, critic, None, note="the critic asked for changes but named none",
                                             **stood))
                self.notice(f"{self.role.name}: the critic asked for changes but named none; the work is not verified")
                break
            result.reviews.append(Review(round_no, critic, verdict, issues, **stood))
            if verdict == APPROVE:
                self.notice(f"{self.role.name}: critic approved")
                break
            self.notice(f"{self.role.name}: critic asks for {len(issues)} fix(es):\n" + _bullets(issues))
            if round_no == self.role.critic_rounds:
                self.notice(f"{self.role.name}: no review rounds left; issues remain")
                break

            # Send the issues back to the actor.
            chain = self._send_back(result, task, f"A reviewer ({critic.describe()})", _bullets(issues))
            if not chain.ok:
                self.notice(f"{self.role.name}: the fix run failed; stopping the review")
                break
            self._run_checks(result)
        return result

    def _run_checks(self, result: ReviewedResult) -> None:
        # Read-only work changed nothing, and nothing may be written for it.
        if not (self.role.checks or self.role.acceptance) or self.kwargs.get("access") == "read-only":
            return
        if self.role.checks:
            self.notice(f"{self.role.name}: running {len(self.role.checks)} check(s)")
        result.checks = checks_mod.run_checks(self.role.checks, self.workdir) if self.role.checks else []
        if self.role.acceptance:
            result.checks.append(checks_mod.acceptance_check(self.workdir, self.role.acceptance, self._accepted))
        self.notice(f"{self.role.name}: {checks_mod.summary(result.checks)}")

    def _send_back(self, result: ReviewedResult, task: str, who: str, issues: str) -> ChainResult:
        """Give the problems to the agent that did the work, primary or fallback,
        in its own session; if another one runs instead, it gets the whole picture."""
        last = next((a for a in reversed(result.chain.attempts) if a.result), None)
        fresh = FRESH_FIX_PROMPT.format(critic=who, task=task.strip(), issues=issues,
                                        report=result.chain.final_text or "(the agent gave no report)")
        if len(result.chains) >= FRESH_AFTER + 1:
            # Two fixes did not do it: a session full of failed attempts tends to repeat them. A new one gets
            # the task, the problems found so far and what was tried, and starts from the files as they are.
            tried = [f"Round {r.round}: " + "; ".join(r.issues) for r in result.reviews if r.issues]
            self.notice(f"{self.role.name}: {len(result.chains) - 1} fixes did not settle it; "
                        "a new session takes it from here")
            chain = self._actor().run(task, prompt=fresh + (
                "\n# What earlier fixes were asked to solve\n\n" + "\n".join(tried) + "\n" if tried else ""))
        elif last is not None and last.result.session_id:
            chain = self._actor().run(task, prompt=FIX_PROMPT.format(critic=who, issues=issues), fresh_prompt=fresh,
                                      resume=(last.agent, last.result.session_id))
        else:
            chain = self._actor().run(task, prompt=fresh)
        result.chain = chain
        result.chains.append(chain)
        return chain
