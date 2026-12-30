"""The project's own checks (tests, linters), run by agent-hopper itself.

    [roles.lead]
    checks = ["python3 -m unittest", "ruff check src"]

An agent's report says what it believes; a check's exit code says what is so.
agent-hopper runs these after a role's work and gives the output to the agent
that did it and to whoever reviews it. That also covers reviewers that run
read-only and so cannot run the tests themselves.

The commands come only from the user's setup file, never from an agent's
output, and are started without a shell. They do run what is in the project,
including code an agent just wrote, outside the agents' sandbox: see
SECURITY.md.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import shlex
import signal
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from . import run as run_mod

TIMEOUT = 900.0
OUTPUT_LIMIT = 3000  # characters kept of each check's output; the end matters most
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_SHELL_WORDS = {"|", "||", "&&", ";", "&", ">", ">>", "<", "2>&1"}


@dataclass(frozen=True)
class Check:
    command: str
    code: int | None  # None: it could not run or did not finish
    output: str = ""
    note: str = ""  # why it could not run

    @property
    def failed(self) -> bool:
        """It ran and reported a problem. One that could not run proves nothing."""
        return self.code is not None and self.code != 0

    def describe(self) -> str:
        if self.code is None:
            return f"`{self.command}`: NOT RUN ({self.note})"
        return f"`{self.command}`: " + ("passed" if self.code == 0 else f"FAILED (exit code {self.code})")


def split_command(command: str) -> tuple[dict[str, str], list[str]]:
    """'A=1 tool arg' -> ({'A': '1'}, ['tool', 'arg']). ValueError says what is wrong."""
    words = shlex.split(command)
    env: dict[str, str] = {}
    while words and _ASSIGNMENT.match(words[0]):
        name, _, value = words.pop(0).partition("=")
        env[name] = value
    if not words:
        raise ValueError("no command in it")
    if shell := next((w for w in words if w in _SHELL_WORDS), None):
        raise ValueError(f"it is started without a shell, so '{shell}' does not work; write one command per "
                         "entry, or sh -c '...'")
    return env, words


def tail(text: str, limit: int = OUTPUT_LIMIT) -> str:
    text = text.strip()
    return text if len(text) <= limit else f"[{len(text) - limit} earlier characters left out]\n" + text[-limit:]


def _run_one(command: str, workdir: Path, timeout: float) -> Check:
    try:
        env, argv = split_command(command)
    except ValueError as exc:
        return Check(command, None, note=str(exc))
    # A file, not a pipe: a grandchild that keeps a pipe open cannot block us.
    with tempfile.TemporaryFile() as out:
        try:
            proc = subprocess.Popen(argv, cwd=workdir, env={**os.environ, **env}, stdin=subprocess.DEVNULL,
                                    stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
        except OSError as exc:
            return Check(command, None, note=str(exc))
        deadline, note = time.monotonic() + timeout, ""
        try:
            while proc.poll() is None:
                if run_mod.SHUTDOWN.is_set():
                    note = "agent-hopper was closed"
                elif time.monotonic() > deadline:
                    note = f"stopped after {timeout:.0f}s"
                if note:
                    break
                time.sleep(0.05)
        finally:  # also on Ctrl-C, which does not reach the check's own process group
            if proc.poll() is None:
                _kill(proc)
        out.seek(0)
        output = tail(out.read().decode("utf-8", errors="replace"))
    return Check(command, None if note else proc.returncode, output, note)


def _kill(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        proc.kill()
    proc.wait()


def run_checks(commands: list[str], workdir: Path, *, timeout: float = TIMEOUT,
               total: float | None = None) -> list[Check]:
    """Run them one after the other. total: seconds for all of them together."""
    end = None if total is None else time.monotonic() + total
    return [_run_one(c, Path(workdir), timeout if end is None else max(1.0, min(timeout, end - time.monotonic())))
            for c in commands]


def report(checks: list[Check]) -> str:
    """The checks as Markdown for an agent. Empty without checks."""
    if not checks:
        return ""
    lines = ["# Checks run by agent-hopper after the work", "",
             "agent-hopper ran these itself: rely on them over anybody's account of them.", ""]
    for c in checks:
        lines.append(f"- {c.describe()}")
        if c.output and c.code != 0:
            lines += ["", "```", c.output, "```", ""]
        elif c.output:  # passed: the last lines, which usually say how many tests ran
            lines += ["", "```", "\n".join(c.output.splitlines()[-5:]), "```", ""]
    return "\n".join(lines).rstrip() + "\n"


def summary(checks: list[Check]) -> str:
    bad = [c.describe() for c in checks if c.code != 0]
    return "; ".join(bad) if bad else f"{len(checks)} check(s) passed"


def fingerprint(workdir: Path) -> str | None:
    """Changes when a file git does not ignore changes, or on a commit; None
    outside a git repository."""
    digest = hashlib.sha256()
    workdir = Path(workdir)
    untracked = ("ls-files", "--others", "--exclude-standard")
    for args in (untracked, ("diff", "HEAD"), ("rev-parse", "HEAD")):
        try:
            res = subprocess.run(["git", *args], cwd=workdir, capture_output=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired):
            return None
        if res.returncode != 0:
            if args == untracked:
                return None
            continue  # a repository without a commit yet
        if args != untracked:
            digest.update(res.stdout)
            continue
        for name in res.stdout.decode("utf-8", errors="replace").splitlines():
            if ".agent-hopper/" in name:  # its own state changes on every message
                continue
            digest.update(name.encode())
            with contextlib.suppress(OSError):
                stat = (workdir / name).stat()
                digest.update(f" {stat.st_size} {stat.st_mtime_ns}\n".encode())
    return digest.hexdigest()


SUGGEST = ("If you ran a quick check (about two minutes at most) that is worth running after every change in this "
           "project, and the project's checks do not have it yet, end with it on a line of its own: "
           "`Suggested check: <command>`. agent-hopper shows it to the user, who decides; it is never added by itself.")
_SUGGESTED = re.compile(r"^[\s>*-]*\**Suggested check:?\**:?\s*`?([^`\n]+?)`?\s*$", re.M | re.I)


def suggested(text: str, known: list[str]) -> list[str]:
    """The checks an agent suggests in its report (SUGGEST), minus those the role
    has and those that would not run (shell syntax)."""
    out = []
    for m in _SUGGESTED.finditer(text or ""):
        command = m.group(1).strip()
        try:
            split_command(command)
        except ValueError:
            continue
        if command not in known and command not in out:
            out.append(command)
    return out[:3]


ACCEPTANCE_NOTE = ("The acceptance tests in {path} are the user's, written before the work: make the work pass "
                   "them, and never change, move or delete them. If one looks wrong, say so to the user instead.")


def acceptance_state(workdir: Path, path: str) -> dict[str, str]:
    """Each acceptance file (relative name) and a hash of its content."""
    root = Path(workdir)
    target = root / path
    files = [target] if target.is_file() else sorted(p for p in target.rglob("*") if p.is_file()) \
        if target.is_dir() else []
    out = {}
    for f in files:
        if "__pycache__" in f.parts or f.suffix == ".pyc":
            continue
        with contextlib.suppress(OSError):
            out[f.relative_to(root).as_posix()] = hashlib.sha256(f.read_bytes()).hexdigest()
    return out


def acceptance_check(workdir: Path, path: str, before: dict[str, str] | None) -> Check:
    """Whether the work left the acceptance tests as they were: a check that
    fails when one was changed, added or removed."""
    name = f"acceptance tests in {path} unchanged"
    if before is None:
        return Check(name, None, note="how they stood before the work is not known")
    now = acceptance_state(workdir, path)
    changed = sorted(n for n in before.keys() | now.keys() if before.get(n) != now.get(n))
    if not changed:
        return Check(name, 0, f"{len(now)} file(s) as before")
    return Check(name, 1, "changed by the work: " + ", ".join(changed[:20])
                 + "\nPut them back as they were (git restore them, or ask the user); "
                   "they are the user's tests, not part of the work.")


def head(workdir: Path) -> str | None:
    """The commit the work starts from; None outside git or before a first commit."""
    try:
        res = subprocess.run(["git", "rev-parse", "HEAD"], cwd=workdir, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if res.returncode != 0:
        return None
    return res.stdout.strip() or None


def changes(workdir: Path, base: str | None, limit: int = 8000) -> str:
    """What the work changed, as git sees it, for a reviewer that runs
    read-only and so cannot run git itself: the files, then as much of the
    diff as fits. Empty outside git or when nothing changed."""
    def git(*args: str) -> str:
        try:
            res = subprocess.run(["git", *args], cwd=workdir, capture_output=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired):
            return ""
        return res.stdout.decode("utf-8", errors="replace") if res.returncode == 0 else ""

    since = base or "HEAD"
    if not git("rev-parse", "--verify", "--quiet", f"{since}^{{commit}}"):
        return ""
    skip = ":(exclude).agent-hopper"
    stat = git("diff", "--stat", since, "--", ".", skip).rstrip()
    new = [n for n in git("ls-files", "--others", "--exclude-standard", "--", ".", skip).splitlines() if n]
    if not stat and not new:
        return ""
    lines = ["# What changed, from git (recorded by agent-hopper)", "",
             f"Since commit {since[:12]}" + (" (where the work started)" if base else "") + ":", ""]
    if stat:
        lines += ["```", stat, "```", ""]
    if new:
        lines += ["New files: " + ", ".join(new[:40]) + (" …" if len(new) > 40 else ""), ""]
    patch = git("diff", since, "--", ".", skip)
    if patch:
        cut = len(patch) > limit
        lines += ["```diff", patch[:limit].rstrip(), "```"] + (["[… the diff goes on; read the files]"] if cut else [])
    return "\n".join(lines).rstrip() + "\n"

