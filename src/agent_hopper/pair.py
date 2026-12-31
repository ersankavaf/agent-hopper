"""Lead as a pair: two agents from different providers think every request
through together, then agree on what to do.

    [roles.lead]
    provider = "claude"            # member A, the chair
    model = "opus"
    partner = { provider = "codex", model = "gpt-6.3-astra", effort = "high" }   # member B

Each user message goes to both members at once:

  1. propose    both, in parallel, read-only: their own research and proposal;
                neither sees the other's yet
  2. review     both, in parallel, read-only: each reads the other's proposal,
                says where it is better or wrong, and gives a revised position
  3. agree      the chair writes the pair's answer for the user: recommendation,
                alternatives, and where the two still differ; and decides whether
                to implement now or to ask the user first
  4. implement  only when the user asked for work to be done (code, commands,
                videos, ...), both agree and nothing is
                left for the user to choose: the chair does the work in its own
                session (it remembers the discussion), and the partner checks the
                result in a new session, so that it judges the work and not the plan
                it helped to make: the output, not the code, which it reads
                only where it matters. If the chair runs out of quota, the partner
                takes over, and then nobody reviews the work.
  5. results    after the work, both look at the results themselves (outputs,
                test results, metrics) and each writes its own reading and ideas
                for what to do next; when there is something to interpret they
                read each other's, and the chair sums up both views for the user

A message that needs no decision (small talk, a plain question) skips steps 2
and 3: the chair's answer is shown.

Quota: member A is [lead.primary, *lead.fallbacks] (the first with quota),
member B is [lead.partner, *lead.partner_fallbacks]. A member whose agents are all out of quota sits the
turn out, and the other one works alone (no review). When it is back, it gets
what happened while it was away, so the two stay in step.

partner_when = "auto" (Pair.run) lets the chair decide per message: alone, alone
with the partner checking the result, or the whole discussion above. The chair
decides and, unless it is a discussion, works in the same step, so a simple
request costs one run of one agent.

`/solo <message>` in the chat (Pair.solo) skips all of this: only the chair
gets the message, in its own session, and does the work directly, without
review. The partner is told about it next turn.

State is kept per project in .agent-hopper/pair/: each member's session and
the last turn it has seen (state.json), and every turn's request and outcome
(turns.jsonl). Each turn's full discussion goes to .agent-hopper/logs/.
"""

from __future__ import annotations

import contextlib
import dataclasses
import fcntl
import json
import os
import re
import threading
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import checks as checks_mod
from . import config as config_mod
from . import impact, orchestrator
from . import run as run_mod
from .config import AgentSpec, Config, RoleConfig
from .handover import HandoverRunner
from .providers.base import Provider
from .sessions import role_agent

PAIR_DIR = Path(".agent-hopper") / "pair"
LOG_DIR = Path(".agent-hopper") / "logs"
CONTEXT_TURNS = 6  # earlier turns given to a member that starts without its session
STEP_TIMEOUT = 1800.0

PAIR_SYSTEM = """You are one of the two lead engineers of the user's project, working as a pair. \
agent-hopper runs you both. You are {me}; your partner is {other}, a model from another company. \
The user talks to both of you at once.

For every message you each think on your own first, then read each other's proposal, then agree on \
what the pair should do and tell the user. Be direct and specific. Disagree when you have a reason, \
and change your mind when your partner is right: the goal is the best result for the user, not \
winning. Answer the user in the language they write in."""

SOLO_SYSTEM = """You are the lead engineer of the user's project. agent-hopper runs you. You \
normally work as a pair with {other}, but it is out of quota right now, so you decide alone. \
Answer the user in the language they write in."""

DIRECT_SYSTEM = """You are the lead engineer of the user's project. agent-hopper runs you. You normally \
work as a pair with {other}, but the user sent this message to you alone: no discussion with your \
partner and no review. Answer the user in the language they write in."""

# When a second model is worth its time; the lead's own CLI uses the same text (front.py).
WHEN_PARTNER = """- **discuss**: a second view could change what gets done. Several designs are workable and the choice \
matters, the cause of a problem is unclear, the request can be read in different ways, or a mistake would be costly or \
hard to undo (data, money, security, public interfaces, migrations, concurrency).
- **check**: what to do is clear, but the work is large or touches risky code, or your own tests cannot show that it \
is right. You do it alone and your partner checks the result.
- **alone**: small talk, questions you can answer from the code, and work that is small or mechanical and whose \
result you can verify yourself by running it.
How long the message is says nothing about this: look at the code first when you cannot tell. Being able to do the \
work is no reason to choose "alone"; being able to show that it is right is. If you are between two, take the one \
with more of your partner. If the user says who should do it, do that."""

AUTO_SYSTEM = """You are the lead engineer of the user's project. agent-hopper runs you. You can bring in a partner, \
{other}, a model from another company, and you decide for each message whether that is worth it. Answer the user in \
the language they write in."""

AUTO = """{context}# The user's message

{message}

# First decide whether your partner joins

Your partner has not seen this message.

{when}

If it is "discuss", stop there: change nothing, write no proposal, and reply with only this line of JSON. You will \
then both think it through.
{{"partner": "discuss", "why": "<one short sentence, in the user's language>"}}

Otherwise handle the message now. Answer, or, if the user asked for work, do it: change files and run commands, tests \
and tools as needed, then check the result. If the user has something to choose first, ask instead of doing it. If the \
work turns out harder than it looked before you have changed anything, you can still choose "discuss". Before you change \
anything, settle what done means: the check that will show the work is right (a test, a command and its expected \
output, a file to look at). If you did work, end with a short report: what you changed, the commands you ran with the \
key lines of their output, and the files it produced. Something you did not check with a command is "not verified": \
say so. {suggest} End with one line of JSON, nothing after it:
{{"partner": "check" or "alone", "why": "<one short sentence, in the user's language>"}}
"""

DIRECT = """{context}# The user's message (to you alone)

{message}

Handle it directly. Answer, or, if the user asks for work, do it yourself now: change files and run \
commands, tests and tools as needed, then check the result. If you did work, end with a short report: \
what you changed, the commands you ran with the key lines of their output, and the files it produced. \
Something you did not check with a command is "not verified": say so. {suggest}
"""

PROPOSE = """{context}# The user's message

{message}

# Step 1 of 3: think on your own

Your partner is working on the same message right now; you will see its proposal next.
Research what you need: read the code and docs, and run read-only checks. Do not change any files yet.

Then write your answer in Markdown:
- what the user wants, as you understand it
- your proposal: what to do and why, concretely (files, steps)
- done when: how anyone can see that it works (a test to run, a command and its expected output, a file to look \
at), if there is work to do
- alternatives worth considering, with their trade-offs
- risks, and questions the user has to decide
For small talk or a plain question, just answer briefly.

End with one line of JSON, nothing after it:
{{"discuss": true or false, "act": true or false}}
- discuss: false only when the message needs no decision (small talk, a plain factual question).
- act: true when the user asked for work to be done (change code, run commands or tests, render a video, \
make files, ...), not only for advice, and you would do it now.
"""

SOLO_PROPOSE = """{context}# The user's message

{message}

Research what you need: read the code and docs, and run read-only checks. Do not change any files yet.
Then answer in Markdown: your recommendation and why, alternatives with trade-offs, and anything the \
user has to decide. For small talk or a plain question, just answer briefly.

End with one line of JSON, nothing after it:
{{"act": true or false, "plan": "<if act: a complete, self-contained implementation plan in English, ending with \
'Done when:' and the checks that will show it works>"}}
- act: true only when the user asked for work to be done (code, commands, tests, videos, files) and \
nothing is left for the user to choose.
"""

REVIEW = """# Step 2 of 3: your partner's proposal

{other} proposed this:

---
{proposal}
---

Compare it with yours and check it against the code. Where is it better than yours? Where is it \
wrong, risky or missing something? Then give your revised position: what you now think the pair \
should do. Be concise.

End with one line of JSON, nothing after it:
{{"agree": true or false, "act": true or false}}
- agree: true when you and your partner now want essentially the same thing.
- act: true when the user asked for work to be done and you would do it now.
"""

AGREE = """# Step 3 of 3: the pair's answer

{other}'s revised position, after reading your proposal:

---
{review}
---

You speak for the pair. Write the answer the user will read, in Markdown. Write all of it in the \
language of the user's message, which was:

> {message}

Sections:
- **Recommendation**: what you both think is best, and why
- **Alternatives**: other workable options and their trade-offs (leave out if there are none)
- **Where we differ**: each side's view, put fairly, if you still disagree (leave out if you agree)
- **Plan**: the concrete steps, if there is work to do
- **Done when**: the checks that will show the work is right (tests, commands and their expected output, files to \
look at), if there is work to do
- **Questions for you**: what the user has to decide, if anything
Present your partner's view as fairly as your own.

End with one line of JSON, nothing after it:
{{"next": "implement" or "ask_user", "plan": "<a complete, self-contained implementation plan in English, ending \
with 'Done when:' and the checks that will show it works>"}}
- next: "implement" only when the user asked for this work, you both agree, and nothing is left \
for the user to choose. Otherwise "ask_user": the user decides first.
"""

IMPLEMENT = """The pair agreed on what to do, and the user asked for it. Do it now, all of it yourself: \
change files, run commands, tests and tools such as ffmpeg as the plan needs. Follow the plan, check \
the result (run the tests, look at the output files), and run every check under "Done when" before you report.
{plan_file}
Your partner will check the result, not read all of your code, so end with a report it can verify:
- what you did, and the files you changed
- the commands you ran (tests, scripts, ffmpeg, ...) and the key lines of their output
- the files the work produced (videos, images, logs, metrics), with their paths
- what is risky or unusual, and where in the code it is
- how to check that it works
- each "Done when" check with its result; one you could not run is "not verified", with the reason

{suggest}

Write the report in the language of the user's message:

> {message}

# Plan

{plan}
"""

RESULT_REVIEW = """Your partner has done the work described below. Check the result. Do not \
fix anything yourself and do not change any files.

Judge the outcome, not the code style:
- Does the result do what the task says, and does it pass the plan's "Done when" checks? A claim without the \
command and its output is not evidence.
- Look at the evidence yourself: the files it produced (videos, images, logs, metrics), and the \
test and command output. Run quick read-only checks where that helps. The report may be incomplete \
or wrong.
- Read the code only where it matters: tricky logic, risky changes, or where the result looks wrong.
- For each problem say where it is (file:line, or the output file) and how to see it: the command or input, and the \
wrong result. If you could not confirm it, say that too. When the same mistake is in several places, say so, so \
that the fix covers all of them.
- Skip style and extras the task did not ask for. Mark minor points "minor:", and give five of them at most.

Reply with JSON only, no other text:
{{"verdict": "approve" or "revise", "issues": ["<specific, actionable problem with the result>", ...]}}
Use "revise" only for real problems, and then list every one of them.

# The task

{task}

# Your partner's report

{report}
"""

ANALYZE = """# The work is done: look at the results

The report of the work:

---
{report}
---

Look at the results yourself now: the files the work produced (videos, images, logs, metrics), the \
test results and the command output. Check them yourself where it helps: run the tests, inspect a \
video (ffprobe, a few frames), compute a metric; the report may be incomplete. Do not change the \
project's files: put anything you make for checking in a temporary folder outside the project. \
Your partner is doing the same; you will see its reading next.

Then write your own reading of the results, in Markdown, in the language of the user's message:

> {message}

- what the results show, with the numbers that matter
- what worked, what did not, and anything surprising
- what you think should be done next, and why

End with one line of JSON, nothing after it:
{{"discuss": true or false}}
- discuss: false only when there is nothing to interpret (say, a small change whose tests pass).
"""

ANALYSIS_REVIEW = """{other} read the results like this:

---
{analysis}
---

Check its reading against the results and against your own. What did it see that you missed? \
Where is it wrong? Then give your revised reading and what you think should be done next. Be \
concise.
"""

DEBRIEF = """{other}'s revised reading of the results:

---
{review}
---

You speak for the pair. Write the user a short assessment of the results, in Markdown, in the \
language of the user's message:

> {message}

- **What the results show**: the numbers that matter and what they mean
- **Where we differ**: each side's reading, put fairly, if you disagree (leave out if you agree)
- **Next steps**: what you both suggest, with the options if there are several
Present your partner's view as fairly as your own.
"""

CONTEXT_HEAD = "# What happened since you last took part\n\n"
FRESH_HEAD = ("# Earlier in this conversation\n\n_You are starting without your earlier session; this is what "
              "happened before. Check the current files yourself._\n\n")


# ---------------------------------------------------------------- parsing


def split_meta(text: str, keys: set[str]) -> tuple[str, dict[str, Any]]:
    """Split an agent's reply into its Markdown body and the last JSON object
    that has one of `keys` (the line of JSON it was asked to end with)."""
    text = text or ""
    decoder = json.JSONDecoder()
    found = None
    for start in (i for i, ch in enumerate(text) if ch == "{"):
        try:
            data, end = decoder.raw_decode(text, start)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict) and keys & set(data):
            found = (start, end, data)
    if found is None:
        return text.strip(), {}
    start, end, data = found
    body = text[:start] + text[end:]
    body = re.sub(r"```(?:json)?\s*```", "", body)  # the fence the JSON sat in
    return body.strip(), data


def _quote(message: str, limit: int = 600) -> str:
    text = " ".join(message.split())
    return text if len(text) <= limit else text[:limit] + "…"


def flag(meta: dict[str, Any], key: str, default: bool = False) -> bool:
    value = meta.get(key, default)
    if isinstance(value, str):
        return value.strip().lower() in ("true", "yes", "1")
    return bool(value)


# ----------------------------------------------------------------- state


@dataclass
class Member:
    key: str  # "a" (primary chain, the chair) or "b" (the partner)
    chain: RoleConfig
    spec: AgentSpec | None = None  # the agent that answered last this turn
    session: str | None = None
    seen: int = 0  # the last turn whose outcome this member has been told
    out: str | None = None  # why it sits this turn out
    proposal: str = ""
    review: str = ""
    analysis: str = ""
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def name(self) -> str:
        return (self.spec or self.chain.primary).describe()

    @property
    def tag(self) -> str:
        return (self.spec or self.chain.primary).provider


@dataclass
class TurnResult:
    answer: str
    members: list[str]  # who took part
    solo: bool = False
    implemented: bool = False
    impl_ok: bool | None = None
    impl_status: str = ""
    results: str = ""  # the pair's reading of the work's results
    log: Path | None = None
    ok: bool = True
    shown: bool = False  # on_answer was called


MAIN = "main"  # the session a project had before there could be several
SESSION_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")


def pair_dir(workdir: Path, role: str = "lead", session: str | None = None) -> Path:
    """Where a role's pair keeps a conversation's state. The lead's main one is
    .agent-hopper/pair/ (as before there could be several), other roles' under
    roles/<role>/; every other session in sessions/<name>/ below that."""
    base = Path(workdir) / PAIR_DIR / ("" if role == "lead" else f"roles/{role}")
    return base if session in (None, MAIN) else base / "sessions" / session


@dataclass
class SessionInfo:
    """One conversation with a role's pair, for `agent-hopper sessions` and -c."""
    name: str
    role: str
    created: str = ""
    used: str = ""
    title: str = ""  # its first message
    turns: int = 0
    pid: int | None = None  # the CLI that has it open, while it does

    @property
    def open(self) -> bool:
        if not self.pid:
            return False
        try:
            os.kill(self.pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True


def _meta_path(workdir: Path, role: str, session: str) -> Path:
    return pair_dir(workdir, role, session) / "session.json"


def session_info(workdir: Path, role: str, session: str) -> SessionInfo | None:
    """None: no such conversation."""
    folder = pair_dir(workdir, role, session)
    store = PairStore(workdir, role, session)
    turns = store.turns()
    try:
        meta = json.loads(_meta_path(workdir, role, session).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        meta = {}
    if not meta and not turns and not store.state_path.exists():
        return None
    first = next((t.get("user", "") for t in turns if t.get("user")), "")
    used = meta.get("used") or (turns[-1].get("at", "") if turns else "")
    if not used and folder.exists():
        used = datetime.fromtimestamp(folder.stat().st_mtime, UTC).isoformat(timespec="seconds")
    return SessionInfo(session, role, meta.get("created", ""), used, " ".join(first.split())[:80], len(turns),
                       meta.get("pid"))


def sessions(workdir: Path, role: str = "lead") -> list[SessionInfo]:
    """The role's conversations in this project, the last used first."""
    folder = pair_dir(workdir, role) / "sessions"
    names = [MAIN, *sorted(p.name for p in folder.iterdir() if p.is_dir())] if folder.is_dir() else [MAIN]
    found = [i for n in names if (i := session_info(workdir, role, n))]
    return sorted(found, key=lambda i: i.used, reverse=True)


def new_session_name(workdir: Path, role: str = "lead") -> str:
    taken = {i.name for i in sessions(workdir, role)}
    if MAIN not in taken:
        return MAIN
    n = 2
    while f"s{n}" in taken:
        n += 1
    return f"s{n}"


def touch_session(workdir: Path, role: str, session: str, *, pid: int | None = None) -> None:
    """Record that the conversation is used now (and by which CLI)."""
    path = _meta_path(workdir, role, session)
    try:
        meta = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        meta = {}
    meta.setdefault("created", datetime.now(UTC).isoformat(timespec="seconds"))
    meta.update(used=datetime.now(UTC).isoformat(timespec="microseconds"), pid=pid)  # orders sessions
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".session.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def forget_session(workdir: Path, role: str, session: str) -> bool:
    import shutil
    if session_info(workdir, role, session) is None:
        return False
    folder = pair_dir(workdir, role, session)
    if session == MAIN:  # its folder also holds the other sessions: clear only its own files
        for name in ("state.json", "turns.jsonl", "session.json", "checks.json"):
            (folder / name).unlink(missing_ok=True)
        for sub in ("inbox", "hooks", "plans"):
            shutil.rmtree(folder / sub, ignore_errors=True)
    else:
        shutil.rmtree(folder, ignore_errors=True)
    return True


class PairStore:
    def __init__(self, workdir: Path, role: str = "lead", session: str | None = None) -> None:
        self.dir = pair_dir(workdir, role, session)
        self.state_path, self.turns_path = self.dir / "state.json", self.dir / "turns.jsonl"

    def load_state(self) -> dict[str, Any]:
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    @contextlib.contextmanager
    def lock(self) -> Iterator[None]:
        """Several processes write here when the lead works in its own CLI (its
        hooks and the pair's MCP server), so every change is made under a lock."""
        self.dir.mkdir(parents=True, exist_ok=True)
        with open(self.dir / ".lock", "a") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def save_state(self, data: dict[str, Any]) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_name(f".state.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.state_path)

    def save_member(self, key: str, entry: dict[str, Any]) -> None:
        """Change one member's entry, keeping what other processes wrote for the other."""
        with self.lock():
            state = self.load_state()
            state[key] = entry
            self.save_state(state)

    def new_turn(self, turn: dict[str, Any]) -> int:
        """Append a turn numbered after the last one; returns its number."""
        with self.lock():
            turns = self.turns()
            turn = {**turn, "n": (turns[-1]["n"] if turns else 0) + 1, "id": uuid.uuid4().hex}
            self.add_turn(turn)
            return turn["n"]

    def update_turn(self, n: int, **fields: Any) -> None:
        with self.lock():
            turns = self.turns()
            for t in turns:
                if t.get("n") == n:
                    for key, value in fields.items():
                        if isinstance(value, list):
                            t[key] = [*t.get(key, []), *value]
                        else:
                            t[key] = value
            tmp = self.turns_path.with_name(f".turns.{os.getpid()}.tmp")
            tmp.write_text("".join(json.dumps(t, ensure_ascii=False) + "\n" for t in turns), encoding="utf-8")
            os.replace(tmp, self.turns_path)

    def turns(self) -> list[dict[str, Any]]:
        try:
            lines = self.turns_path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        out = []
        for line in lines:
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
        return out

    def add_turn(self, turn: dict[str, Any]) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        with self.turns_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(turn, ensure_ascii=False) + "\n")

    def reset(self) -> None:
        for path in (self.state_path, self.turns_path):
            path.unlink(missing_ok=True)


def has_pair(cfg: Config, role: str = "lead") -> bool:
    rc = cfg.roles.get(role)
    return bool(rc and rc.partner)


# ------------------------------------------------------------------ pair


Notice = Callable[[str], None]
Say = Callable[[str], None]
EventHook = Callable[[Member, AgentSpec, Any], None]


class Pair:
    def __init__(self, cfg: Config, providers: dict[str, Provider], opts: orchestrator.RunOptions, *,
                 on_notice: Notice | None = None, on_event: EventHook | None = None,
                 on_impl_event: Callable[..., None] | None = None, on_answer: Say | None = None,
                 step_timeout: float = STEP_TIMEOUT, role: str = "lead", session: str | None = None) -> None:
        """The pair of `role` (any role with a partner). on_answer gets the
        pair's answer as soon as it is ready, before any implementation starts
        (whose progress then goes to on_impl_event)."""
        rc = cfg.roles[role]
        if rc.partner is None:
            raise ValueError(f"[roles.{role}] has no partner")
        self.cfg, self.providers, self.opts = cfg, providers, opts
        self.role = role
        self.session = session or MAIN  # which conversation with this pair (see sessions())
        self.lead = rc  # the role's config: the chair is its primary agent
        self.notice = on_notice or (lambda text: None)
        self.on_event = on_event or (lambda member, spec, event: None)
        self.on_impl_event = on_impl_event or (lambda spec, event: None)
        self.on_answer = on_answer or (lambda text: None)
        self.step_timeout = step_timeout
        self.store = PairStore(opts.workdir, role, self.session)
        limits = {"max_turns": rc.max_turns, "sandbox": rc.sandbox, "acceptance": rc.acceptance}
        self.a = Member("a", RoleConfig(role, rc.primary, list(rc.fallbacks), **limits))
        self.b = Member("b", RoleConfig(f"{role}-partner", rc.partner, list(rc.partner_fallbacks), **limits))
        self.main = self.a  # who does the work; the other one is the second mind
        self.last: dict[str, Any] = {}  # the last turn's full discussion, for /details
        self._last_text: dict[str, str] = {}
        self._turn_log: Path | None = None
        self._restore()

    @property
    def members(self) -> list[Member]:
        return [self.a, self.b]

    # ------------------------------------------------------------ state

    def _restore(self) -> None:
        state = self.store.load_state()
        for m in self.members:
            saved = state.get(m.key) or {}
            spec = role_agent(m.chain, saved.get("agent"))
            m.spec, m.session = (spec, saved.get("session")) if spec and saved.get("session") else (None, None)
            m.seen = int(saved.get("seen") or 0)
            m.out = saved.get("out")

    @staticmethod
    def _entry(m: Member) -> dict[str, Any]:
        return {"agent": m.spec.describe() if m.spec else None, "session": m.session, "seen": m.seen, "out": m.out}

    def _save(self) -> None:
        self.store.save_state({m.key: self._entry(m) for m in self.members})

    def save_member(self, m: Member) -> None:
        self.store.save_member(m.key, self._entry(m))

    def reset(self) -> None:
        """Start a fresh conversation: new sessions, no history."""
        self.store.reset()
        for m in self.members:
            m.spec, m.session, m.seen, m.out = None, None, 0, None

    # ----------------------------------------------------------- context

    @staticmethod
    def _outcome(turn: dict[str, Any]) -> str:
        parts = [f"## Turn {turn['n']}", "", f"**User:** {turn['user'][:1500]}"]
        if turn.get("solo"):
            parts[-1] += " _(sent to the lead alone)_"
        if turn.get("notes"):  # what the lead told its partner, or left for it
            parts += ["", "**The lead's notes:**", "", "\n\n".join(n[:1200] for n in turn["notes"][-3:])]
        if turn.get("answer"):
            who = turn.get("front") or ", ".join(turn.get("members") or [])
            parts += ["", f"**The answer** ({who}):" if turn.get("front") else
                      f"**The pair's answer** ({who}):", "", turn["answer"][:2500]]
        if turn.get("checks"):
            parts += ["", f"**The project's checks:** {turn['checks'][:500]}"]
        if turn.get("impl"):
            parts += ["", f"**Implementation:** {turn['impl'][:1500]}"]
        if turn.get("front") and not turn.get("answer"):
            parts += ["", "_(no answer was recorded: the lead was probably cut off here, so its work may be "
                          "half-done)_"]
        return "\n".join(parts)

    def _context(self, m: Member, turns: list[dict[str, Any]], *, fresh: bool) -> str:
        if fresh:
            chosen = turns[-CONTEXT_TURNS:]
            head = FRESH_HEAD
        else:
            chosen = [t for t in turns if t["n"] > m.seen][-CONTEXT_TURNS:]
            head = CONTEXT_HEAD
        if not chosen:
            return ""
        return head + "\n\n".join(self._outcome(t) for t in chosen) + "\n\n"

    # ------------------------------------------------------------- steps

    def _other(self, m: Member) -> Member:
        return self.b if m is self.a else self.a

    def _ask(self, m: Member, prompt: str, *, fresh_prompt: str | None = None, system: str,
             access: str = "read-only") -> bool:
        """One step for one member, in its own session. False: it could not
        answer (out of quota, or an error); m.out says why."""
        runner = HandoverRunner(m.chain, self.cfg.handover, self.providers, workdir=self.opts.workdir,
                                access=access, timeout=self.step_timeout, poll_interval=self.opts.poll_interval,
                                system_prompt=system, on_event=lambda spec, event: self.on_event(m, spec, event),
                                on_notice=lambda text: None, safety=self.cfg.safety)
        resume = (m.spec, m.session) if m.spec and m.session else None
        self._last_text.pop(m.key, None)
        chain = runner.run(prompt, prompt=prompt, resume=resume, fresh_prompt=fresh_prompt)
        if m is not self.main and not self._other(m).out:  # what a second mind costs (impact.py)
            impact.Ledger(self.opts.workdir).tokens(m.name, "discussion", impact.chain_tokens(chain, self.providers,
                                                                                           self.opts.workdir))
        for path in chain.handoffs:  # a discussion step has nothing to hand over
            path.unlink(missing_ok=True)
        ran = next((a for a in reversed(chain.attempts) if a.result), None)
        if not chain.ok:
            if chain.out_of_quota:
                m.out = "out of quota"
            else:
                m.out = (chain.final.error if chain.final and chain.final.error else "failed")[:200]
            return False
        if ran is not None:
            m.spec, m.session = ran.agent, ran.result.session_id or None
        self._last_text[m.key] = chain.final_text
        return True

    def _parallel(self, members: list[Member], step: Callable[[Member], bool]) -> list[Member]:
        """Run `step` for every member at once; returns those that answered."""
        if len(members) == 1:
            return [m for m in members if step(m)]
        with ThreadPoolExecutor(max_workers=len(members)) as pool:
            futures = [(m, pool.submit(step, m)) for m in members]
            try:
                done = [(m, f.result()) for m, f in futures]
            except KeyboardInterrupt:
                run_mod.shut_down()  # stop both agents, then let the next turn start agents again
                pool.shutdown(wait=True)
                run_mod.SHUTDOWN.clear()
                raise
        return [m for m, ok in done if ok]

    def _system(self, m: Member, solo: bool) -> str:
        other = self._other(m)
        text = SOLO_SYSTEM.format(other=other.name) if solo else PAIR_SYSTEM.format(me=m.name, other=other.name)
        if self.lead.acceptance:
            text += "\n\n" + checks_mod.ACCEPTANCE_NOTE.format(path=self.lead.acceptance)
        return text

    # -------------------------------------------------------------- turn

    def _available(self, m: Member) -> bool:
        """Whether any agent of the member's chain has quota now (free check)."""
        return any(self.spec_available(spec) for spec in [m.chain.primary, *m.chain.fallbacks])

    def spec_available(self, spec: AgentSpec) -> bool:
        from .handover import OK, decide
        provider = self.providers.get(spec.provider)
        if provider is None or not provider.can_run:
            return False
        try:
            report = provider.read_quota(allow_spend=False)
        except Exception:  # noqa: BLE001 - unknown quota: assume it can run
            return True
        return decide(report, self.cfg.handover).level == OK

    # Used by the lead's own CLI (front.py), whose processes share this state.
    def member(self, key: str) -> Member:
        return self.a if key == "a" else self.b

    def other(self, m: Member) -> Member:
        return self._other(m)

    def reload(self) -> None:
        self._restore()

    def available(self, m: Member) -> bool:
        return self._available(m)

    def ask(self, m: Member, prompt: str, *, system: str, fresh_prompt: str | None = None,
            access: str = "read-only") -> bool:
        return self._ask(m, prompt, fresh_prompt=fresh_prompt, system=system, access=access)

    def context(self, m: Member, turns: list[dict[str, Any]], *, fresh: bool) -> str:
        return self._context(m, turns, fresh=fresh)

    def final_text(self, m: Member) -> str:
        return self._final_text(m)

    def run(self, message: str) -> TurnResult:
        """One message, the way the role's `partner_when` says."""
        if self.lead.partner_when == "auto" and self.opts.review and all(self._available(m) for m in self.members):
            return self._direct(message, auto=True)
        return self.turn(message)

    def turn(self, message: str) -> TurnResult:
        turns = self.store.turns()
        n = (turns[-1]["n"] if turns else 0) + 1
        for m in self.members:
            m.proposal, m.review, m.analysis, m.meta = "", "", "", {}
        log = self._open_log(n, message)
        self.last = {"n": n, "user": message, "steps": []}
        self._turn_log = log
        record = self._record

        # A member that was out last turn is checked first, so the other one
        # knows from the start whether it works alone this time.
        expected = []
        for m in self.members:
            if m.out and not self._available(m):
                m.out = "still out of quota"
            else:
                m.out = None
                expected.append(m)
        if not expected:
            return self._nobody(n, message, log)
        if len(expected) == 1:
            return self._solo(n, message, expected[0], turns, log, record)

        # 1. propose
        self.notice(f"pair: {self.a.name} ⇄ {self.b.name} · each thinking on its own")

        def propose(m: Member) -> bool:
            return self._ask(m, PROPOSE.format(context=self._context(m, turns, fresh=False), message=message),
                             fresh_prompt=PROPOSE.format(context=self._context(m, turns, fresh=True),
                                                         message=message),
                             system=self._system(m, solo=False))

        live = self._parallel(self.members, propose)
        for m in live:
            m.proposal, m.meta = split_meta(self._final_text(m), {"discuss", "act"})
            record(m, "proposal", m.proposal)
        if not live:
            return self._nobody(n, message, log)
        if len(live) == 1:
            # The other dropped out while thinking: this proposal is the answer.
            m = live[0]
            self.notice(f"pair: {self._other(m).name} dropped out ({self._other(m).out}); "
                        f"{m.name} answers alone")
            result = TurnResult(m.proposal, [m.name], solo=True, log=log)
            if flag(m.meta, "act") and not flag(m.meta, "discuss", True):
                self._implement(result, m, None, m.proposal, message)
            return self._finish(n, message, result, took_part=live)
        chair, partner = self.a, self.b

        if not any(flag(m.meta, "discuss", True) for m in live):
            # Nothing to decide: the chair's answer stands.
            self.notice("pair: nothing to decide; the chair answers")
            result = TurnResult(chair.proposal, [m.name for m in live], log=log)
            if all(flag(m.meta, "act") for m in live):
                self._implement(result, chair, partner, chair.proposal, message)
            return self._finish(n, message, result, took_part=live)

        # 2. review
        self.notice("pair: reading each other's proposals")

        def review(m: Member) -> bool:
            other = self._other(m)
            return self._ask(m, REVIEW.format(other=other.name, proposal=other.proposal or "(no proposal)"),
                             system=self._system(m, solo=False))

        reviewed = self._parallel(live, review)
        for m in reviewed:
            m.review, m.meta = split_meta(self._final_text(m), {"agree", "act"})
            record(m, "review", m.review)
        agree = len(reviewed) == 2 and all(flag(m.meta, "agree") for m in reviewed)
        both_act = len(reviewed) == 2 and all(flag(m.meta, "act") for m in reviewed)
        if len(reviewed) == 2:
            self.notice("pair: " + ("they agree" if agree else "they still differ"))
        else:
            for m in live:
                if m not in reviewed:
                    self.notice(f"pair: {m.name} dropped out during the review ({m.out})")

        # 3. agree: the chair writes the pair's answer; if it cannot, the partner does
        for writer in [m for m in (chair, partner) if m in reviewed] or live:
            other = self._other(writer)
            text = other.review or other.proposal or "(no answer)"
            if not self._ask(writer, AGREE.format(other=other.name, review=text, message=_quote(message)),
                             system=self._system(writer, solo=False)):
                continue
            answer, meta = split_meta(self._final_text(writer), {"next", "plan"})
            record(writer, "answer", answer)
            result = TurnResult(answer, [m.name for m in live], log=log)
            if str(meta.get("next", "")).strip().lower() == "implement" and agree and both_act:
                plan = str(meta.get("plan") or "").strip() or answer
                self._implement(result, writer, other if other in reviewed and not other.out else None,
                                plan, message)
            return self._finish(n, message, result, took_part=live)

        # Neither could write the joint answer: show both positions.
        answer = "\n\n".join(f"### {m.name}\n\n{m.review or m.proposal}" for m in live)
        return self._finish(n, message, TurnResult(answer, [m.name for m in live], log=log), took_part=live)

    def solo(self, message: str) -> TurnResult:
        """`/solo`: only the chair gets the message and handles it directly
        (works if asked), with no discussion and no review. If the chair is
        out of quota, the partner does. The other member is told next turn."""
        return self._direct(message, auto=False)

    def _direct(self, message: str, *, auto: bool) -> TurnResult:
        """One member handles the message in one go. auto: it first decides
        whether its partner joins; for "discuss" the message then goes through
        a normal turn, for "check" the partner reviews the finished work."""
        turns = self.store.turns()
        n = (turns[-1]["n"] if turns else 0) + 1
        log = self._open_log(n, message)
        self.last = {"n": n, "user": message, "steps": []}
        self._turn_log = log
        doer = self.a
        if not self._available(self.a) and self._available(self.b):
            self.a.out, doer = "out of quota", self.b
            self.notice(f"pair: {self.a.name} is out ({self.a.out}); {doer.name} takes this message")
        else:
            self.notice(f"pair: {doer.name} decides whether {self._other(doer).name} joins" if auto else
                        f"solo: only {doer.name}")
        other = self._other(doer)
        decided: dict[str, Any] = {}

        def wants_check(chain) -> bool:
            decided.update(split_meta(chain.final_text, {"partner"})[1])
            return self._choice(decided) == "check"

        def prompt(fresh: bool) -> str:
            context = self._context(doer, turns, fresh=fresh)
            if auto:
                return AUTO.format(context=context, message=message, when=WHEN_PARTNER, suggest=checks_mod.SUGGEST)
            return DIRECT.format(context=context, message=message, suggest=checks_mod.SUGGEST)

        role = self._work_role(doer, other if auto else None)
        system = (AUTO_SYSTEM if auto else DIRECT_SYSTEM).format(other=other.name)
        opts = dataclasses.replace(self.opts, review=auto and self.opts.review,
                                   system="\n\n".join(s for s in (system, self.opts.system) if s))
        _, reviewed = orchestrator.run_role(
            dataclasses.replace(self.cfg, roles={**self.cfg.roles, self.role: role}), self.role, message,
            providers=self.providers, opts=opts, on_event=lambda spec, event: self.on_event(doer, spec, event),
            on_notice=self.notice, prompt=prompt(False), fresh_prompt=prompt(True),
            resume=(role.primary, doer.session) if doer.session else None,
            critic_prompt=RESULT_REVIEW, review=wants_check if auto else None)
        chain = reviewed.chain
        session = orchestrator.last_session(reviewed)
        worker = next((a.agent for a in reversed(chain.attempts) if a.result), role.primary)
        if chain.ok and worker != role.primary and worker in (other.chain.primary, *other.chain.fallbacks):
            doer.out, doer, other = "out of quota", other, doer
        if not reviewed.chains[0].ok:
            doer.out = "out of quota" if chain.out_of_quota else \
                (chain.final.error if chain.final and chain.final.error else "failed")[:200]
            if chain.out_of_quota:
                other.out = "out of quota"
            return self._nobody(n, message, log)
        doer.out, doer.spec = None, worker
        if session and session[0] == worker:
            doer.session = session[1]

        texts = [split_meta(c.final_text, {"partner"})[0] for c in reviewed.chains if c.ok]
        choice, why = self._choice(decided), str(decided.get("why") or "").strip()
        if auto:
            self.notice(f"pair: {doer.name} chose: {choice}" + (f" ({why})" if why else ""))
            self._record(doer, f"decision: {choice}", why)
        if auto and choice == "discuss":
            doer.seen = n - 1  # it has just been told the earlier turns
            log.unlink(missing_ok=True)
            return self.turn(message)
        text = "\n\n---\n\n".join(t for t in texts if t) or "(no answer)"
        self._tell_suggested(text)
        self._record(doer, "solo", text)
        members = [doer.name] + ([other.name] if any(r.verdict for r in reviewed.reviews) else [])
        result = TurnResult(text, members, solo=len(members) == 1, log=log)
        if reviewed.checks or reviewed.reviews:
            result.implemented, result.impl_ok = True, chain.ok
            result.impl_status = orchestrator.status_line(role, reviewed, opts)
            if reviewed.open_issues:
                result.answer += "\n\n**Still open:**\n\n" + "\n".join(f"- {i}" for i in reviewed.open_issues)
        return self._finish(n, message, result, took_part=[doer])

    @staticmethod
    def _choice(meta: dict[str, Any]) -> str:
        """What the lead decided; without a readable decision the partner checks
        the work, which is the safe side."""
        choice = str(meta.get("partner", "")).strip().lower()
        return choice if choice in ("discuss", "check", "alone") else "check"

    def _work_role(self, doer: Member, checker: Member | None) -> RoleConfig:
        """The role as `doer` works in it, reviewed by `checker`. If the doer runs
        out mid-work, the other member takes over first: it knows the discussion."""
        spec, other = doer.spec or doer.chain.primary, self._other(doer)
        order = [other.spec, other.chain.primary, *other.chain.fallbacks, doer.chain.primary, *doer.chain.fallbacks]
        return dataclasses.replace(
            self.lead, primary=spec, fallbacks=[s for s in dict.fromkeys(x for x in order if x) if s != spec],
            critic=(checker.spec or checker.chain.primary) if checker else None, partner=None, partner_fallbacks=[])

    def _nobody(self, n: int, message: str, log: Path) -> TurnResult:
        answer = "Both members of the pair are unavailable: " + "; ".join(
            f"{m.name}: {m.out}" for m in self.members)
        return self._finish(n, message, TurnResult(answer, [], ok=False, log=log), took_part=[])

    def _solo(self, n, message, m: Member, turns, log, record) -> TurnResult:
        other = self._other(m)
        self.notice(f"pair: {other.name} is out ({other.out}); {m.name} works alone")
        ok = self._ask(m, SOLO_PROPOSE.format(context=self._context(m, turns, fresh=False), message=message),
                       fresh_prompt=SOLO_PROPOSE.format(context=self._context(m, turns, fresh=True),
                                                        message=message),
                       system=self._system(m, solo=True))
        if not ok:
            return self._nobody(n, message, log)
        body, meta = split_meta(self._final_text(m), {"act", "plan"})
        record(m, "answer (alone)", body)
        result = TurnResult(body, [m.name], solo=True, log=log)
        if flag(meta, "act"):
            plan = str(meta.get("plan") or "").strip() or body
            self._implement(result, m, None, plan, message)
        return self._finish(n, message, result, took_part=[m])

    def _final_text(self, m: Member) -> str:
        return self._last_text.get(m.key, "")

    def _record(self, m: Member, step: str, text: str) -> None:
        self.last.setdefault("steps", []).append((m.name, step, text))
        if self._turn_log is not None:
            self._log(self._turn_log, f"{m.name} · {step}", text)

    # ----------------------------------------------------- implementation

    def _implement(self, result: TurnResult, doer: Member, checker: Member | None, plan: str, message: str) -> None:
        """The doer implements in its own session. The checker reviews in a new
        one: where it helped to make the plan, it would tend to defend it."""
        self._show(result)
        role = self._work_role(doer, checker)
        doer_spec = role.primary
        cfg = dataclasses.replace(self.cfg, roles={**self.cfg.roles, self.role: role})
        self.notice(f"pair: {doer.name} implements" + (f", {checker.name} reviews" if checker else ""))
        task = f"{plan}\n\n(The user's request: {message[:1000]})"
        resume = (doer_spec, doer.session) if doer.session else None
        _, reviewed = orchestrator.run_role(cfg, self.role, task, providers=self.providers, opts=self.opts,
                                            on_event=self.on_impl_event, on_notice=self.notice,
                                            prompt=IMPLEMENT.format(plan=plan, message=_quote(message),
                                                                    plan_file=self._plan_file(plan),
                                                                    suggest=checks_mod.SUGGEST),
                                            resume=resume,
                                            critic_prompt=RESULT_REVIEW)
        session = orchestrator.last_session(reviewed)
        if session and session[0] == doer_spec:
            doer.session = session[1]
        result.implemented = True
        result.impl_ok = reviewed.chain.ok
        result.impl_status = orchestrator.status_line(role, reviewed, self.opts)
        report = reviewed.final_text.strip()
        self._tell_suggested(report)
        result.answer += ("\n\n---\n\n**Implementation** (" + result.impl_status + ")\n\n" + report) if report \
            else f"\n\n---\n\n**Implementation:** {result.impl_status}"
        # The check ran in a session of its own, so tell both what came out of it.
        seen = f"{report or '(no report)'}\n\nStatus: {result.impl_status}"
        if reviewed.open_issues:
            seen += "\n\nStill open after the check:\n" + "\n".join(f"- {i}" for i in reviewed.open_issues)
        if evidence := checks_mod.report(reviewed.checks):
            seen += "\n\n" + evidence
        self._debrief(result, seen, message)

    def _tell_suggested(self, report: str) -> None:
        """An agent's suggested checks go to the user, who decides; none is added by itself."""
        for command in checks_mod.suggested(report, self.lead.checks):
            self.notice(f"{self.role}: suggested check, not added: {command}   "
                        f"(add it: agent-hopper checks add '{command}')")

    def _plan_file(self, plan: str) -> str:
        """Keep the agreed plan in the project's state folder, so work that is
        handed over or picked up later starts from it. Returns the prompt's line."""
        n = self.last.get("n") or 0
        path = pair_dir(self.opts.workdir, self.role, self.session) / "plans" / f"turn-{n}.md"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"# Plan (turn {n})\n\n{plan.strip()}\n", encoding="utf-8")
        except OSError:
            return ""
        return (f"\nThe plan is also in {path}. For work with more than a few steps, tick each step off there "
                "(\"- [x]\") as you finish it, so that whoever continues after a handover knows where you stood.\n")

    # ------------------------------------------------------------ results

    def _debrief(self, result: TurnResult, report: str, message: str) -> None:
        """After the work, both members look at the results themselves and each
        gives its own reading; the chair sums up both for the user."""
        who = [m for m in self.members if not m.out]
        if not who:
            return
        solo = len(who) == 1
        self.notice("pair: both looking at the results" if not solo else f"pair: {who[0].name} looks at the results")

        # They may run checks (tests, ffprobe, metric scripts): the role's access, not read-only.
        access = config_mod.effective_access(self.lead.access, self.opts.access)

        def analyze(m: Member) -> bool:
            return self._ask(m, ANALYZE.format(report=report, message=_quote(message)),
                             system=self._system(m, solo=solo), access=access)

        live = self._parallel(who, analyze)
        for m in live:
            m.analysis, m.meta = split_meta(self._final_text(m), {"discuss"})
            self._record(m, "results", m.analysis)
        if not live:
            return
        text = None
        if len(live) == 2 and any(flag(m.meta, "discuss", True) for m in live):
            self.notice("pair: reading each other's view of the results")

            def cross(m: Member) -> bool:
                other = self._other(m)
                return self._ask(m, ANALYSIS_REVIEW.format(other=other.name, analysis=other.analysis),
                                 system=self._system(m, solo=False))

            crossed = self._parallel(live, cross)
            for m in crossed:
                m.review = self._final_text(m).strip()
                self._record(m, "results review", m.review)
            for writer in [m for m in (self.a, self.b) if m in crossed] or live:
                other = self._other(writer)
                if self._ask(writer, DEBRIEF.format(other=other.name, review=other.review or other.analysis,
                                                    message=_quote(message)),
                             system=self._system(writer, solo=False)):
                    text = self._final_text(writer).strip()
                    self._record(writer, "results, joint", text)
                    break
        if text is None:  # one reading, nothing to argue about, or no joint summary: show each
            text = live[0].analysis if len(live) == 1 else \
                "\n\n".join(f"### {m.name}\n\n{m.analysis}" for m in live)
        result.results = text
        result.answer += "\n\n---\n\n**Results**\n\n" + text
        self.on_answer(text)

    # ------------------------------------------------------------- finish

    def _show(self, result: TurnResult) -> None:
        if not result.shown:
            result.shown = True
            self.on_answer(result.answer)

    def _finish(self, n: int, message: str, result: TurnResult, *, took_part: list[Member]) -> TurnResult:
        self._show(result)
        impl = result.impl_status if result.implemented else ""
        self.store.add_turn({"n": n, "user": message, "answer": result.answer, "members": result.members,
                             "impl": impl, "at": datetime.now(UTC).isoformat(timespec="seconds")})
        # Whoever took part has been told every earlier turn and knows this
        # one's question; it is told this turn's outcome (the pair's answer,
        # the implementation) next time.
        for m in took_part:
            m.seen = n - 1
        self._save()
        if result.log:
            self._log(result.log, "result", result.answer)
        return result

    # ---------------------------------------------------------------- log

    def _open_log(self, n: int, message: str) -> Path:
        folder = self.opts.workdir / LOG_DIR
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{datetime.now(UTC):%Y%m%d-%H%M%S}-pair-{n}.log"
        path.write_text(f"# pair turn {n}\n\n{message}\n\n", encoding="utf-8")
        return path

    @staticmethod
    def _log(path: Path, title: str, text: str) -> None:
        with path.open("a", encoding="utf-8") as f:
            f.write(f"\n## {title}\n\n{text}\n")
