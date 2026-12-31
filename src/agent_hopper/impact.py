"""What a partner or critic changed about the work: `agent-hopper stats`.

Every time one agent reviews another one's work, this records how things stood
then (the verdict, the project's checks, the state of the files) and how they
stood when the work was finished. The state at the first review is close to
what the first agent would have delivered alone, so the two together show what
the review was good for, in the user's own work and without an extra model run.

It cannot show everything: what a partner adds by planning along is not in it,
and only the project's `checks` can say whether a change was for the better.

.agent-hopper/reviews.jsonl gets one line per event, only ever appended:

    review  id, doer, reviewer, verdict, issues, checks, state   one review
    after   id, checks, state                                    the end of that work (the last one counts)
    tokens  reviewer, step, tokens                               what a step of the reviewer used

Recording never gets in the way of the work: a file that cannot be written is
left alone.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .checks import Check

if TYPE_CHECKING:
    from .handover import ChainResult
    from .providers.base import Provider

FILE = Path(".agent-hopper") / "reviews.jsonl"
APPROVE, REVISE = "approve", "revise"
TOKEN_KINDS = ("input", "cached", "output")

# How a reviewed piece of work ended, with what `stats` says about it.
OUTCOMES = {
    "approved": "Approved at once",
    "fixed": "Asked for changes: a failing check passes since",
    "broke": "Asked for changes: a passing check fails since",
    "changed": "Asked for changes: files changed, checks show no difference",
    "ignored": "Asked for changes: no file changed",
    "unknown": "Asked for changes: what followed is not known",
    "unclear": "No usable verdict",
}


@dataclass
class Item:
    """One piece of work and its reviews."""
    id: str
    at: str = ""
    task: str = ""
    doer: str = ""
    reviewer: str = ""
    reviews: list[dict[str, Any]] = field(default_factory=list)
    after: dict[str, Any] | None = None

    @property
    def outcome(self) -> str:
        verdicts = [r.get("verdict") for r in self.reviews]
        if REVISE not in verdicts:
            return "approved" if APPROVE in verdicts else "unclear"
        first = self.reviews[verdicts.index(REVISE)]
        if self.after is None or not first.get("state") or not self.after.get("state"):
            return "unknown"  # cut off, or not a git project
        if first["state"] == self.after["state"]:
            return "ignored"
        before, after = first.get("checks") or {}, self.after.get("checks") or {}
        ran = [c for c in before if before[c] is not None and after.get(c) is not None]
        if any(before[c] == 0 and after[c] != 0 for c in ran):
            return "broke"
        if any(before[c] != 0 and after[c] == 0 for c in ran):
            return "fixed"
        return "changed"

    @property
    def issues(self) -> list[str]:
        return [i for r in self.reviews if r.get("verdict") == REVISE for i in r.get("issues") or []]


# ------------------------------------------------------------------- recording


class Ledger:
    def __init__(self, workdir: Path) -> None:
        self.path = Path(workdir) / FILE

    def _add(self, kind: str, **fields: Any) -> None:
        line = json.dumps({"kind": kind, "at": datetime.now(UTC).isoformat(timespec="seconds"), **fields},
                          ensure_ascii=False)
        with contextlib.suppress(OSError):
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as f:  # the hooks and the MCP server both write here
                fcntl.flock(f, fcntl.LOCK_EX)
                f.write(line + "\n")

    def review(self, id: str, *, task: str, doer: str, reviewer: str, verdict: str | None, issues: list[str],
               checks: list[Check], state: str | None) -> None:
        self._add("review", id=id, task=" ".join(task.split())[:200], doer=doer, reviewer=reviewer, verdict=verdict,
                  issues=[i[:300] for i in issues[:20]], checks=codes(checks), state=state)

    def after(self, id: str, *, checks: dict[str, int | None], state: str | None) -> None:
        self._add("after", id=id, checks=checks, state=state)

    def tokens(self, reviewer: str, step: str, tokens: dict[str, int]) -> None:
        if tokens:
            self._add("tokens", reviewer=reviewer, step=step, tokens=tokens)

    def events(self) -> list[dict[str, Any]]:
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        out = []
        for line in lines:
            with contextlib.suppress(ValueError):  # half a line, cut off while writing
                event = json.loads(line)
                if isinstance(event, dict):
                    out.append(event)
        return out

    def reviewed(self, id: str) -> bool:
        return any(e.get("kind") == "review" and e.get("id") == id for e in self.events())


def codes(checks: Iterable[Check]) -> dict[str, int | None]:
    return {c.command: c.code for c in checks}


TOTALS = Path(".agent-hopper") / "usage-totals.json"  # session id: the last totals a provider reported


def chain_tokens(chain: ChainResult, providers: dict[str, Provider], workdir: Path | None = None) -> dict[str, int]:
    """What all runs of a chain used together. A provider that reports a
    resumed session's totals (usage_is_session_total) counts as the difference
    to the totals last seen for that session, kept in `workdir`."""
    total: dict[str, int] = {}
    for attempt in chain.attempts:
        provider = providers.get(attempt.agent.provider)
        if attempt.result is None or provider is None:
            continue
        used = provider.count_tokens(attempt.result.usage)
        session = attempt.result.session_id
        if used and provider.usage_is_session_total and session and workdir is not None:
            used = _since_last(Path(workdir), f"{provider.name}:{session}", used)
        for kind, n in used.items():
            total[kind] = total.get(kind, 0) + n
    return total


def _since_last(workdir: Path, key: str, now: dict[str, int]) -> dict[str, int]:
    path = workdir / TOTALS
    try:
        seen = json.loads(path.read_text(encoding="utf-8"))
        seen = seen if isinstance(seen, dict) else {}
    except (OSError, ValueError):
        seen = {}
    before = seen.get(key) if isinstance(seen.get(key), dict) else {}
    if any(now.get(k, 0) < int(before.get(k, 0)) for k in now):  # a total that went down: a new count
        before = {}
    seen[key] = now
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(seen), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass
    return {k: max(0, n - int(before.get(k, 0))) for k, n in now.items()}


def read_verdict(text: str) -> tuple[str | None, list[str]]:
    """The verdict and the problems in a partner's written check (see front.FRONT_CHECK)."""
    part = re.split(r"^#+\s*verdict\b[^\n]*\n", text, maxsplit=1, flags=re.I | re.M)[-1]
    part = re.split(r"^#+\s", part, maxsplit=1, flags=re.M)[0]
    found = re.search(r"\b(approve|revise)d?\b", part, re.I)
    if not found:
        return None, []
    verdict = found[1].lower()
    if verdict == APPROVE:
        return verdict, []
    rest = part[found.end():]
    issues = [" ".join(i.split()) for i in re.split(r"(?:^|\s)\d+[.)]\s+", rest)[1:]]
    return verdict, issues or [i for i in [" ".join(rest.split()).strip(" *:\"'.")] if i]


# --------------------------------------------------------------------- reading


def items(events: list[dict[str, Any]]) -> list[Item]:
    """The reviewed pieces of work, oldest first."""
    found: dict[str, Item] = {}
    for e in events:
        id = e.get("id")
        if e.get("kind") == "review" and id:
            item = found.setdefault(id, Item(id, e.get("at", ""), e.get("task", ""), e.get("doer", ""),
                                             e.get("reviewer", "")))
            item.reviews.append(e)
        elif e.get("kind") == "after" and id in found:
            found[id].after = e
    return list(found.values())


def summarize(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One entry per reviewer: how often each outcome came up, and its tokens."""
    out: dict[str, dict[str, Any]] = {}

    def entry(name: str) -> dict[str, Any]:
        return out.setdefault(name, {"reviewer": name, "work": 0, "outcomes": dict.fromkeys(OUTCOMES, 0),
                                     "tokens": {}, "steps": 0})

    for item in items(events):
        e = entry(item.reviewer)
        e["work"] += 1
        e["outcomes"][item.outcome] += 1
    for event in events:
        if event.get("kind") == "tokens":
            e = entry(event.get("reviewer", ""))
            e["steps"] += 1
            for kind, n in (event.get("tokens") or {}).items():
                e["tokens"][kind] = e["tokens"].get(kind, 0) + n
    return list(out.values())


def render(events: list[dict[str, Any]], *, detail: bool = False) -> str:
    entries = summarize(events)
    if not entries:
        return ("Nothing recorded in this project yet. agent-hopper records it whenever a partner or critic checks "
                "finished work.")
    lines: list[str] = []
    for e in entries:
        lines += [f"{e['reviewer']} checked {e['work']} piece(s) of work", ""]
        lines += [f"  {n:>4}  {OUTCOMES[k]}" for k, n in e["outcomes"].items() if n]
        if e["tokens"]:
            used = ", ".join(f"{e['tokens'].get(k, 0):,} {k}" for k in TOKEN_KINDS)
            lines += ["", f"  Tokens over {e['steps']} step(s), planning included: {used}"]
        lines.append("")
    if detail:
        for item in items(events):
            lines.append(f"{item.at[:16].replace('T', ' ')}  {OUTCOMES[item.outcome]}")
            lines.append(f"  {item.task or '(no task recorded)'}")
            lines += [f"  - {i}" for i in item.issues]
            lines.append("")
    if not any(r.get("checks") for r in events):
        lines += ["No checks were run, so this cannot tell better from worse. Name your tests in the setup file:",
                  'checks = ["pytest"] under the role.', ""]
    lines += ["A check that fails also goes to the agent that did the work, so a fix is not the reviewer's alone.",
              "Changes that no check covers: read them with --list and judge for yourself."]
    return "\n".join(lines)


_PATH = re.compile(r"(?<![\w/.-])((?:[\w.-]+/)*[\w-]+\.[A-Za-z][\w]{0,9})(?::\d+)?")


def lessons(events: list[dict[str, Any]], *, recent: int = 12) -> str:
    """What reviewers keep finding: the files their issues name most often,
    and the latest issues. Runs no model; the user turns what repeats into a
    test, a lint rule or a line in REVIEW.md."""
    issues = [(item.at, i) for item in items(events) for i in item.issues]
    if not issues:
        return ("No review has asked for changes in this project yet, so there is nothing to learn from. "
                "agent-hopper records it whenever a partner or critic checks finished work.")
    counts: dict[str, int] = {}
    for _, text in issues:
        for path in dict.fromkeys(m.group(1) for m in _PATH.finditer(text)):
            counts[path] = counts.get(path, 0) + 1
    lines = [f"{len(issues)} issue(s) raised by reviewers in this project.", ""]
    repeated = sorted(((n, p) for p, n in counts.items() if n > 1), reverse=True)[:10]
    if repeated:
        lines += ["Files that reviews keep coming back to:", ""] + [f"  {n:>3}  {p}" for n, p in repeated] + [""]
    lines += [f"The latest {min(recent, len(issues))}:", ""]
    lines += [f"  {at[:10]}  {' '.join(text.split())[:200]}" for at, text in issues[-recent:]]
    lines += ["", "What comes up again is worth more than one fix: turn it into a test or a check (checks = [...]),",
              "a lint rule, or a line in REVIEW.md, so it is caught before a reviewer has to say it."]
    return "\n".join(lines)

