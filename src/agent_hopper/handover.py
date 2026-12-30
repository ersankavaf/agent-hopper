"""Automatic handover: when an agent's quota runs low, move its work to the
next agent of the same role, with everything the next agent needs.

Thresholds come from [handover] in the config, written as quota *left*:

    remaining > wrap_up_remaining          keep working
    switch < remaining <= wrap_up          wrap up: stop the agent, resume its
                                           session once and ask it to write the
                                           handover note, then switch
    remaining <= switch_remaining          switch now: no quota left for a note,
                                           so the note is built from what the
                                           agent did (tools, files, messages)

The same rule decides before an agent starts: one already in the wrap-up zone
is skipped.

Quota comes from `quota` events in the run stream (free, Claude) and, for
providers that do not stream it, from polling `read_quota()` (free, Codex).

Every handover is saved as Markdown under <workdir>/.agent-hopper/handoffs/,
so a task can also be picked up later by hand: `agent-hopper run --from-handoff FILE`.
"""

from __future__ import annotations

import queue
import re
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from .config import AgentSpec, Config, HandoverRules, RoleConfig, Safety
from .providers.base import Provider
from .quota import QuotaReport
from .run import ERROR, MESSAGE, QUOTA, SESSION, TOOL_CALL, TOOL_RESULT, AgentEvent, RunRequest, RunResult

OK, WRAP_UP, SWITCH = "ok", "wrap_up", "switch"
HANDOFF_DIR = Path(".agent-hopper") / "handoffs"


# -------------------------------------------------------------------- decision

@dataclass(frozen=True)
class Decision:
    level: str  # ok / wrap_up / switch
    remaining: float | None = None  # lowest remaining fraction among the watched windows
    window: str | None = None  # the window that decided
    reason: str = ""


def decide(report: QuotaReport | None, rules: HandoverRules) -> Decision:
    """Where a provider stands against the handover thresholds."""
    if report is None or not report.ok:
        return Decision(OK, reason="quota unknown")
    if report.blocked:
        return Decision(SWITCH, 0.0, None, report.note or "provider reports the limit is reached")
    watched = [w for w in report.windows if w.id in rules.windows] or report.windows
    if not watched:
        return Decision(OK, reason="no quota windows reported")
    lowest = min(watched, key=lambda w: w.remaining)
    left = lowest.remaining
    why = f"{left:.0%} left in the {lowest.label} window"
    # Small tolerance: providers report whole percents, and 1 - 0.97 is 0.0300...03.
    if left <= rules.switch_remaining + 1e-9:
        return Decision(SWITCH, left, lowest.id, why)
    if left <= rules.wrap_up_remaining + 1e-9:
        return Decision(WRAP_UP, left, lowest.id, why)
    return Decision(OK, left, lowest.id, why)


# --------------------------------------------------------------------- handoff

WRAP_UP_PROMPT = """STOP WORKING NOW. Your usage quota is almost used up and another agent will \
continue this task. Do not change any more files and do not run any more commands.

agent-hopper adds the git state, the files you wrote and your last commands itself, so write what only \
you know. Say plainly what you did not check. Quote what the user ruled out word for word.

Write a handover note for the agent who takes over. Reply with Markdown only, using exactly \
these sections:

## Goal
## Done so far
## Current state
(files created or changed, what works, what is broken or half-done)
## Checks
(the last tests or commands that show it works, and their result; "not run" if so)
## Tried, and why it did not work
## What the user decided or ruled out
## Remaining steps
## Open questions and risks
## Next immediate step
"""

TAKEOVER_PROMPT = """You are taking over a task from another AI agent ({from_agent}) that had to stop \
because its usage quota ran out. Its work so far is already in the working directory.

First check the current state of the files yourself. The note is the previous agent's own account and may be \
incomplete or wrong; the part "Recorded by agent-hopper" is not an account but what was measured. Do not repeat \
what it already tried without a reason, and keep to what the user decided or ruled out. Then continue the task \
until it is done.

# Original task

{task}

# Handover note

{note}
"""


# Commands whose result says whether the work holds up.
_CHECK = re.compile(r"\b(pytest|unittest|tox|nox|ruff|mypy|pyright|eslint|tsc|vitest|jest|ctest|"
                    r"(npm|pnpm|yarn|bun|deno|cargo|go|make|swift|dotnet|mvn|gradlew?)\s+(run\s+)?"
                    r"(test|check|lint|build|vet|clippy))\b")


@dataclass
class Command:
    """A shell command an agent ran, with how it ended."""

    text: str
    id: str | None = None
    ok: bool | None = None  # None: no result seen (still running when it was stopped)
    exit_code: int | None = None
    output: str = ""

    def outcome(self) -> str:
        if self.ok is None:
            return "no result seen"
        if self.ok:
            return "ok"
        return "failed" + (f" (exit code {self.exit_code})" if self.exit_code is not None else "")


@dataclass
class Activity:
    """What an agent did during one run, collected from its events."""

    tool_calls: list[str] = field(default_factory=list)
    files: list[str] = field(default_factory=list)  # paths written or edited
    messages: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    commands: list[Command] = field(default_factory=list)

    # Claude Code and Qwen Code tool names; Codex reports file_change results instead.
    _WRITE_TOOLS = ("Write", "Edit", "NotebookEdit", "MultiEdit", "write_file", "edit", "replace", "notebook_edit")

    def add(self, event: AgentEvent) -> None:
        if event.kind == TOOL_CALL:
            self.tool_calls.append(event.text)
            name, inp = event.data.get("name"), event.data.get("input") or {}
            if name in self._WRITE_TOOLS and inp.get("file_path"):
                self._file(inp["file_path"])
            if isinstance(inp.get("command"), str):
                self.commands.append(Command(inp["command"], event.data.get("id")))
        elif event.kind == TOOL_RESULT and event.data.get("name") == "file_change":
            for change in event.data.get("changes") or []:
                if change.get("path"):
                    self._file(change["path"])
        elif event.kind == TOOL_RESULT:
            done = next((c for c in reversed(self.commands) if c.id and c.id == event.data.get("id")), None)
            if done:
                done.ok, done.exit_code = event.data.get("ok"), event.data.get("exit_code")
                done.output = event.text
        elif event.kind == MESSAGE:
            self.messages.append(event.text)
        elif event.kind == ERROR:
            self.errors.append(event.text)

    def _file(self, path: str) -> None:
        if path not in self.files:
            self.files.append(path)


MAX_LINES = 60  # of git output in a note


def _git(workdir: Path, *args: str) -> str | None:
    try:
        res = subprocess.run(["git", *args], cwd=workdir, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if res.returncode != 0:
        return None
    # Not strip(): the first column of `git status --short` may be a space, and it means something.
    lines = [line for line in res.stdout.rstrip().splitlines() if ".agent-hopper/" not in line]
    more = len(lines) - MAX_LINES
    return "\n".join(lines[:MAX_LINES] + ([f"... and {more} more lines"] if more > 0 else []))


def git_state(workdir: Path) -> dict[str, str]:
    """The last commit and what changed since, for a Handoff; empty outside git."""
    state = {"git_head": _git(workdir, "log", "-1", "--format=%h %s"),
             "git_status": _git(workdir, "status", "--short"),
             "git_diff": _git(workdir, "diff", "--stat", "HEAD")}
    return {k: v for k, v in state.items() if v}


@dataclass
class Handoff:
    task: str
    role: str
    from_agent: AgentSpec
    to_agent: AgentSpec | None  # None: nobody left to take over
    reason: str
    note: str | None  # written by the agent itself; None if it had no quota left
    activity: Activity
    from_session: str | None = None
    git_status: str | None = None
    git_head: str | None = None  # the last commit
    git_diff: str | None = None  # git diff --stat since it
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    def mechanical_note(self) -> str:
        a = self.activity
        lines = ["_The previous agent had no quota left to write a note. "
                 "This summary was built from what it did._", "", "## Its last actions"]
        lines += [f"- {t}" for t in a.tool_calls[-15:]] or ["- (none recorded)"]
        if a.messages:
            lines += ["", "## Its last message", "", a.messages[-1]]
        if a.errors:
            lines += ["", "## Errors", ""] + [f"- {e}" for e in a.errors[-5:]]
        return "\n".join(lines)

    @property
    def effective_note(self) -> str:
        return self.note.strip() if self.note and self.note.strip() else self.mechanical_note()

    def recorded(self) -> str:
        """What agent-hopper saw for itself, whatever the note says."""
        a, lines = self.activity, []
        if self.git_head:
            lines += [f"- Last commit: {self.git_head}", ""]
        if self.git_status:
            lines += ["`git status --short`:", "", "```", self.git_status, "```", ""]
        if self.git_diff:
            lines += ["`git diff --stat HEAD`:", "", "```", self.git_diff, "```", ""]
        if a.files:
            lines += ["Files it wrote or edited:", "", *(f"- {f}" for f in a.files), ""]
        if a.commands:
            lines += ["Its last commands:", "",
                      *(f"- `{' '.join(c.text.split())[:300]}`: {c.outcome()}" for c in a.commands[-10:]), ""]
        check = next((c for c in reversed(a.commands) if _CHECK.search(c.text)), None)
        if check:
            lines += [f"The last check it ran, `{' '.join(check.text.split())[:300]}`: {check.outcome()}", ""]
            if check.output.strip():
                lines += ["```", check.output.strip()[-1500:], "```", ""]
        elif a.files:
            lines += ["No test or other check was seen after its changes.", ""]
        return "## Recorded by agent-hopper\n\n" + "\n".join(lines).rstrip() if lines else ""

    @property
    def full_note(self) -> str:
        """What the next agent reads: the note, then what was recorded."""
        return "\n\n".join(part for part in (self.effective_note, self.recorded()) if part)

    def to_markdown(self) -> str:
        to = self.to_agent.describe() if self.to_agent else "nobody (every agent for this role is out of quota)"
        head = [
            f"# Handover: {self.role}",
            "",
            f"- **When:** {self.created_at.isoformat(timespec='seconds')}",
            f"- **From:** {self.from_agent.describe()}" + (f" (session `{self.from_session}`)" if self.from_session else ""),
            f"- **To:** {to}",
            f"- **Why:** {self.reason}",
            "",
            "## Original task",
            "",
            self.task.strip(),
            "",
            "# Note",
            "",
            self.full_note,
        ]
        return "\n".join(head) + "\n"

    def save(self, workdir: Path) -> Path:
        folder = workdir / HANDOFF_DIR
        folder.mkdir(parents=True, exist_ok=True)
        stamp = self.created_at.strftime("%Y%m%d-%H%M%S")
        path = folder / f"{stamp}-{self.role}-{self.from_agent.provider}.md"
        n = 1
        while path.exists():
            n += 1
            path = folder / f"{stamp}-{self.role}-{self.from_agent.provider}-{n}.md"
        path.write_text(self.to_markdown(), encoding="utf-8")
        return path


CONTINUE_ELSEWHERE = """This is a follow-up to earlier work on this role, which {agent} did in a \
session you cannot see ({why}). Before you carry on, check the current state of the workspace \
(git status, git diff, the files involved) and any notes in .agent-hopper/handoffs/.

"""


def takeover_prompt(task: str, from_agent: str, note: str) -> str:
    return TAKEOVER_PROMPT.format(task=task.strip(), from_agent=from_agent, note=note.strip())


_TASK_SECTION = re.compile(r"## Original task\n\n(?P<task>.*?)\n\n# Note\n", re.S)


def prompt_from_handoff_file(text: str) -> str:
    """Turn a saved handoff file into a prompt for whoever picks it up."""
    m = _TASK_SECTION.search(text)
    from_m = re.search(r"\*\*From:\*\* (.+)", text)
    task = m["task"] if m else "(see the handover note below)"
    note = text.split("\n# Note\n", 1)[1] if "\n# Note\n" in text else text
    return takeover_prompt(task, from_m[1] if from_m else "another agent", note)


# ----------------------------------------------------------------------- chain

@dataclass
class Attempt:
    agent: AgentSpec
    result: RunResult | None = None  # None when the agent was skipped
    skipped: str | None = None  # why it was skipped
    stopped: Decision | None = None  # set when agent-hopper stopped it for quota


@dataclass
class ChainResult:
    ok: bool
    final: RunResult | None
    attempts: list[Attempt] = field(default_factory=list)
    handoffs: list[Path] = field(default_factory=list)
    out_of_quota: bool = False  # every agent of the role ran out

    @property
    def final_text(self) -> str:
        return self.final.final_text if self.final else ""


EventHook = Callable[[AgentSpec, AgentEvent], None]
NoticeHook = Callable[[str], None]
SessionHook = Callable[[AgentSpec, str], None]
Resume = tuple[AgentSpec, str]  # (the agent whose session it is, session id)


class HandoverRunner:
    """Runs one role's task, moving it down the role's fallback list whenever
    the current agent's quota gets too low.

    Every run starts again at the top of the list, so once the primary's
    quota is back it takes the next task, and fallbacks only fill in while
    it is out."""

    def __init__(self, role: RoleConfig, rules: HandoverRules, providers: dict[str, Provider], *,
                 workdir: Path, access: str = "workspace-write", timeout: float | None = None,
                 poll_interval: float = 60.0, wrap_up_timeout: float = 300.0, system_prompt: str | None = None,
                 mcp_servers: list | None = None,
                 on_event: EventHook | None = None, on_notice: NoticeHook | None = None,
                 on_session: SessionHook | None = None, safety: Safety | None = None) -> None:
        """safety: what the agents are refused ([safety]; default: the guard rules)."""
        self.role, self.rules, self.providers = role, rules, providers
        self.safety = safety or Safety()
        self.on_session = on_session
        self.system_prompt, self.mcp_servers = system_prompt, list(mcp_servers or [])
        self.workdir, self.access, self.timeout = Path(workdir), access, timeout
        self.poll_interval, self.wrap_up_timeout = poll_interval, wrap_up_timeout
        self.on_event = on_event or (lambda spec, event: None)
        self.notice = on_notice or (lambda text: None)

    @classmethod
    def from_config(cls, config: Config, role: str, providers: dict[str, Provider], **kwargs) -> HandoverRunner:
        return cls(config.roles[role], config.handover, providers, **kwargs)

    # -- public -------------------------------------------------------------

    def run(self, task: str, *, prompt: str | None = None, resume: Resume | str | None = None,
            fresh_prompt: str | None = None) -> ChainResult:
        """`task` is the original task (kept in every handoff); `prompt` is what
        the first agent gets (defaults to the task; differs for --from-handoff).

        `resume` continues a session: (agent, session id), or a bare id of the
        primary's session. It applies only if that agent is the first one that
        runs; any other agent cannot open it, so it gets `fresh_prompt` (by
        default `prompt` with a note that someone else did the earlier work)."""
        candidates = [self.role.primary, *self.role.fallbacks]
        chain = ChainResult(ok=False, final=None)
        prompt = prompt or task
        if isinstance(resume, str):
            resume = (self.role.primary, resume)
        skipped: dict[AgentSpec, str] = {}
        first = True

        for index, spec in enumerate(candidates):
            attempt = Attempt(spec)
            chain.attempts.append(attempt)
            provider = self.providers.get(spec.provider)
            if provider is None or not provider.can_run:
                attempt.skipped = f"provider '{spec.provider}' is not available or cannot run agents"
                skipped.setdefault(spec, attempt.skipped)
                self.notice(f"skipping {spec.describe()}: {attempt.skipped}")
                continue
            before = decide(self._read_quota(provider), self.rules)
            if before.level != OK:
                attempt.skipped = before.reason
                skipped.setdefault(spec, before.reason)
                self.notice(f"skipping {spec.describe()}: {before.reason}")
                continue

            session = None
            if first and resume is not None:
                if resume[0] == spec:
                    session = resume[1]
                else:
                    prompt = fresh_prompt or (self._elsewhere(resume[0], spec, skipped) + prompt)
                    self.notice(f"{self.role.name}: {spec.describe()} cannot open {resume[0].describe()}'s "
                                "session; starting it fresh with a note")
            first = False
            if index > 0 and not chain.handoffs:
                self.notice(f"{self.role.name}: {self.role.primary.describe()} is out, "
                            f"so its fallback {spec.describe()} takes this task")
            self.notice(f"{self.role.name}: starting {spec.describe()}" + (f" ({before.reason})" if before.remaining is not None else ""))
            result, activity, stopped = self._run_one(provider, spec, prompt, session)
            attempt.result, attempt.stopped = result, stopped
            chain.final = result

            if stopped is None and result.ok:
                chain.ok = True
                return chain
            if stopped is None and not result.quota_exhausted:
                return chain  # a real failure: handing over would not help

            level = stopped.level if stopped else SWITCH
            reason = stopped.reason if stopped else (result.error or "quota exhausted")
            note = None
            if level == WRAP_UP and result.session_id:
                self.notice(f"{spec.provider}: {reason}; asking the agent to write a handover note")
                note = self._ask_for_note(provider, spec, result.session_id)
            nxt = candidates[index + 1] if index + 1 < len(candidates) else None
            handoff = Handoff(task=task, role=self.role.name, from_agent=spec, to_agent=nxt, reason=reason,
                              note=note, activity=activity, from_session=result.session_id,
                              **git_state(self.workdir))
            path = handoff.save(self.workdir)
            chain.handoffs.append(path)
            self.notice(f"handover saved: {path}" + (f" -> {nxt.describe()}" if nxt else ""))
            prompt = takeover_prompt(task, spec.describe(), handoff.full_note)

        chain.out_of_quota = True
        self.notice(f"{self.role.name}: no agent with quota left; resume later with "
                    f"agent-hopper run --from-handoff {chain.handoffs[-1]}" if chain.handoffs
                    else f"{self.role.name}: no agent with quota left")
        return chain

    # -- internals ----------------------------------------------------------

    def _elsewhere(self, owner: AgentSpec, runner: AgentSpec, skipped: dict[AgentSpec, str]) -> str:
        candidates = [self.role.primary, *self.role.fallbacks]
        if owner in skipped:
            why = f"it is not available now: {skipped[owner]}"
        elif owner in candidates and candidates.index(runner) < candidates.index(owner):
            why = f"it was standing in for {runner.describe()}, which has quota again"
        else:
            why = "that agent is not in this role's list any more"
        return CONTINUE_ELSEWHERE.format(agent=owner.describe(), why=why)

    def _read_quota(self, provider: Provider) -> QuotaReport | None:
        try:
            return provider.read_quota(allow_spend=False)
        except Exception as exc:  # a plugin bug must not stop the work
            self.notice(f"{provider.name}: could not read quota ({exc})")
            return None

    def _request(self, spec: AgentSpec, prompt: str, *, resume: str | None = None, access: str | None = None,
                 timeout: float | None = None, tools: bool = True) -> RunRequest:
        return RunRequest(prompt=prompt, workdir=self.workdir, model=spec.model, effort=spec.effort,
                          access=access or self.access, resume=resume, timeout=timeout or self.timeout,
                          system_prompt=self.system_prompt, mcp_servers=self.mcp_servers if tools else [],
                          max_turns=self.role.max_turns if tools else None, sandbox=self.role.sandbox,
                          deny=tuple(dict.fromkeys([*self.safety.rules(), *self.role.acceptance_rules()])))

    def _run_one(self, provider: Provider, spec: AgentSpec, prompt: str,
                 resume: str | None) -> tuple[RunResult, Activity, Decision | None]:
        run = provider.run(self._request(spec, prompt, resume=resume))
        events: queue.Queue[AgentEvent | None] = queue.Queue()

        def pump() -> None:
            try:
                for event in run:
                    events.put(event)
            finally:
                events.put(None)

        worker = threading.Thread(target=pump, daemon=True)
        worker.start()
        activity, stopped = Activity(), None
        last_quota = time.monotonic()

        def check(report: QuotaReport | None) -> None:
            nonlocal stopped
            if stopped is not None:
                return
            d = decide(report, self.rules)
            if d.level != OK:
                stopped = d
                self.notice(f"{spec.provider}: {d.reason}; stopping the agent")
                run.cancel()

        while True:
            try:
                event = events.get(timeout=min(self.poll_interval, 5.0))
            except queue.Empty:
                event = ...
            if event is None:
                break
            if isinstance(event, AgentEvent):
                activity.add(event)
                self.on_event(spec, event)
                if event.kind == SESSION and event.data.get("session_id") and self.on_session:
                    self.on_session(spec, event.data["session_id"])
                if event.kind == QUOTA:
                    last_quota = time.monotonic()
                    check(event.data.get("report"))
            if stopped is None and time.monotonic() - last_quota >= self.poll_interval:
                last_quota = time.monotonic()
                check(self._read_quota(provider))
        worker.join(timeout=5)
        # Auto mode or a guard rule refused these and the run went on without them. Below auto, a
        # refusal only means the level does not allow the tool, which the agent is told anyway.
        if run.result.denied and self.access in ("auto", "full"):
            shown = run.result.denied[:5]
            self.notice(f"{self.role.name}: {len(run.result.denied)} action(s) were refused: " + "; ".join(shown)
                        + ("; …" if len(run.result.denied) > len(shown) else ""))
        return run.result, activity, stopped

    def _ask_for_note(self, provider: Provider, spec: AgentSpec, session_id: str) -> str | None:
        run = provider.run(self._request(spec, WRAP_UP_PROMPT, resume=session_id, access="read-only",
                                         timeout=self.wrap_up_timeout, tools=False))
        for event in run:
            self.on_event(spec, event)
        if run.result.ok and run.result.final_text.strip():
            return run.result.final_text
        self.notice(f"{spec.provider}: could not write a note ({run.result.error}); using a summary of its actions")
        return None
