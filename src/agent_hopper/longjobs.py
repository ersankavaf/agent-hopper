"""Long jobs: training runs, long evaluations, cluster jobs that outlast a turn.

An agent cannot wait a day inside one turn, and should not: it starts the job
detached, registers it here and ends its turn.

    agent-hopper jobs add validate --pid 4242 --log runs/validate.log \
        --result runs/validate/result.json

agent-hopper then knows when it is done, without running anything the agent
wrote: a job is finished when its result file exists (and its process, if it
has one here, has ended), and it stopped without a result when its process
ended and no result is there. A cluster job has no process here: give it the
result file its job writes (on a shared or synced folder).

- `agent-hopper jobs` lists them, with the end of each log;
- the next message in the lead's own CLI is told which ones finished, so the
  agents look at their results first;
- `agent-hopper jobs wait [name] --review` waits for one and then has the role
  you talk to read its results (with a pair: both, each on its own first).

Kept in .agent-hopper/long-jobs/, one JSON file per job.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import socket
import time
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path

FOLDER = Path(".agent-hopper") / "long-jobs"
RUNNING, FINISHED, STOPPED = "running", "finished", "stopped"
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")

INSTRUCTIONS = """Work that runs longer than a few minutes (training, long evaluations, cluster jobs) must not run \
inside your turn: you would block, and it could be stopped with you. Start it detached (nohup, setsid or tmux, \
with its output in a log file), have it write a result file when it is done (metrics, pass or fail), and register \
it:

    {command} jobs add <name> --pid <pid> --log <log file> --result <result file> --note "<what it checks>"

(for a cluster job: no --pid, and the result file its job writes where this machine can see it). Then tell the \
user the name, the log and how long it should take, and end your turn; do not wait for it. agent-hopper tells you \
when it has finished."""


@dataclass
class LongJob:
    name: str
    pid: int | None = None
    host: str = ""
    log: str | None = None
    result: str | None = None
    note: str = ""
    started: str = ""
    state: str = RUNNING
    ended: str | None = None
    told: bool = False  # the agents have been told how it ended
    extra: dict = field(default_factory=dict)

    def describe(self) -> str:
        parts = [f"{self.name}: {self.state}"]
        if self.note:
            parts.append(self.note)
        if self.log:
            parts.append(f"log {self.log}")
        if self.result:
            parts.append(f"result {self.result}")
        return " · ".join(parts)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, owned by someone else
    return True


class Store:
    def __init__(self, workdir: Path) -> None:
        self.workdir = Path(workdir)
        self.dir = self.workdir / FOLDER

    def _path(self, name: str) -> Path:
        return self.dir / f"{name}.json"

    def add(self, name: str, *, pid: int | None = None, log: str | None = None, result: str | None = None,
            note: str = "") -> LongJob:
        if not NAME.match(name):
            raise ValueError("a job name is letters, digits, '.', '-' and '_'")
        if pid is None and not result:
            raise ValueError("give --pid, --result or both, so agent-hopper can tell when it is done")
        if pid is not None and not _alive(pid):
            raise ValueError(f"no process {pid} is running")
        job = LongJob(name, pid, socket.gethostname(), log, result, note, _now())
        if result and (old := self.workdir / result).exists():  # left from an earlier run: not this one's
            job.extra["result_mtime"] = old.stat().st_mtime
        self.save(job)
        return job

    def save(self, job: LongJob) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self.dir / f".{job.name}.{os.getpid()}.tmp"
        tmp.write_text(json.dumps(asdict(job), indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self._path(job.name))

    def get(self, name: str) -> LongJob | None:
        try:
            data = json.loads(self._path(name).read_text(encoding="utf-8"))
            return self.refresh(LongJob(**{k: v for k, v in data.items() if k in LongJob.__dataclass_fields__}))
        except (OSError, ValueError, TypeError):
            return None

    def all(self) -> list[LongJob]:
        names = sorted(p.stem for p in self.dir.glob("*.json")) if self.dir.is_dir() else []
        jobs = [j for n in names if (j := self.get(n))]
        return sorted(jobs, key=lambda j: j.started)

    def forget(self, name: str) -> bool:
        try:
            self._path(name).unlink()
            return True
        except OSError:
            return False

    def refresh(self, job: LongJob) -> LongJob:
        """Work out whether it has ended; saved when that changed."""
        if job.state != RUNNING:
            return job
        here = job.host in ("", socket.gethostname())
        running = job.pid is not None and here and _alive(job.pid)
        has_result = False
        if job.result:
            with contextlib.suppress(OSError):
                has_result = (self.workdir / job.result).stat().st_mtime > job.extra.get("result_mtime", -1)
        if running:
            return job
        if has_result:
            job.state = FINISHED
        elif job.pid is not None and here:
            job.state = STOPPED
        else:
            return job  # a cluster job: its result is not there yet
        job.ended = _now()
        job.told = False
        self.save(job)
        return job

    def untold(self) -> list[LongJob]:
        """Jobs that ended and that the agents have not been told about."""
        return [j for j in self.all() if j.state != RUNNING and not j.told]

    def mark_told(self, jobs: list[LongJob]) -> None:
        for job in jobs:
            job.told = True
            self.save(job)

    def wait(self, name: str | None = None, *, poll: float = 30.0, timeout: float | None = None,
             on_tick=None) -> list[LongJob]:
        """Until `name` (or every running job) has ended. Returns those that ended."""
        deadline = None if timeout is None else time.monotonic() + timeout
        watched = [name] if name else [j.name for j in self.all() if j.state == RUNNING]
        while True:
            jobs = [j for n in watched if (j := self.get(n))]
            if all(j.state != RUNNING for j in jobs):
                return jobs
            if deadline is not None and time.monotonic() > deadline:
                return [j for j in jobs if j.state != RUNNING]
            if on_tick:
                on_tick(jobs)
            time.sleep(poll)


def command_line() -> str:
    """How an agent calls this agent-hopper from its shell."""
    import shlex

    from . import proc
    path = proc.self_pythonpath()
    return (f"PYTHONPATH={shlex.quote(path)} " if path else "") + shlex.join(proc.self_command())


def instructions() -> str:
    return INSTRUCTIONS.format(command=command_line())


def tail(workdir: Path, job: LongJob, lines: int = 3) -> str:
    if not job.log:
        return ""
    with contextlib.suppress(OSError):
        text = (Path(workdir) / job.log).read_text(encoding="utf-8", errors="replace")
        return "\n".join(text.rstrip().splitlines()[-lines:])
    return ""


def result_text(workdir: Path, job: LongJob, limit: int = 3000) -> str:
    if not job.result:
        return ""
    with contextlib.suppress(OSError):
        text = (Path(workdir) / job.result).read_text(encoding="utf-8", errors="replace").strip()
        return text if len(text) <= limit else text[:limit] + "\n[…]"
    return ""


def ended_note(workdir: Path, jobs: list[LongJob]) -> str:
    """What the agents are told about jobs that ended."""
    lines = ["agent-hopper: long jobs ended since the last message. Look at their results before anything else, "
             "and tell the user what they show:"]
    for j in jobs:
        lines.append(f"- {j.describe()}" + (" (it stopped without writing its result: look at the log)"
                                            if j.state == STOPPED else ""))
    return "\n".join(lines)


def review_task(workdir: Path, job: LongJob) -> str:
    """The message for `jobs wait --review`."""
    parts = [f"The long job '{job.name}' has {'finished' if job.state == FINISHED else 'stopped without its result'}."]
    if job.note:
        parts.append(f"It checks: {job.note}.")
    if job.log:
        parts.append(f"Its log: {job.log}.")
    if job.result:
        parts.append(f"Its result file: {job.result}.")
    if text := result_text(workdir, job):
        parts.append(f"\nThe result file says:\n\n```\n{text}\n```")
    parts.append("\nLook at the results yourselves (the result, the log, metrics, videos), say what they show with the "
                 "numbers that matter, whether it passed what it was meant to check, and what to do next. Change no "
                 "files; do not start the next run.")
    return "\n".join(parts)
