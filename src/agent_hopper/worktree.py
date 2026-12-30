"""Subtasks in a git worktree of their own, and how many run at once.

    [roles.video]
    isolation = "worktree"

A subtask for such a role does not work in the project folder. agent-hopper
takes a snapshot of the project as it is now (the last commit plus every
change not committed yet, without touching the user's index or stash), checks
it out in a new worktree under .agent-hopper/worktrees/, and runs the subtask
there. Several such subtasks can then run at the same time without editing
the same files under each other.

When the subtask is done, its changes are applied to the project folder as a
patch. A patch that no longer applies (the same lines changed in the
meantime) is kept as a branch and a .patch file, and the subtask's report
says so: nothing is lost and nothing is merged by force.

Files git ignores (.env, local data) are not in the snapshot. List the ones a
subtask needs in .worktreeinclude, in .gitignore syntax, as Claude Code does.

At most [safety] max_parallel subtasks run at once (default 3); a subtask in
the project folder itself runs alone, as before.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import shutil
import subprocess
import tempfile
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(".agent-hopper") / "worktrees"
SLOTS = Path(".agent-hopper") / "slots"
PATCHES = Path(".agent-hopper") / "patches"
INCLUDE = ".worktreeinclude"
INCLUDE_LIMIT = 20 * 1024 * 1024  # bytes: larger ignored files are not copied


class WorktreeError(Exception):
    """The worktree could not be made; the subtask should not start."""


def _git(cwd: Path, *args: str, env: dict[str, str] | None = None, check: bool = True,
         input: bytes | None = None) -> subprocess.CompletedProcess:
    res = subprocess.run(["git", *args], cwd=cwd, capture_output=True, input=input, timeout=120,
                         env={**os.environ, **(env or {})})
    if check and res.returncode != 0:
        raise WorktreeError(f"git {' '.join(args[:3])}: {res.stderr.decode(errors='replace').strip()[:300]}")
    return res


def _add_all(cwd: Path, env: dict[str, str] | None) -> None:
    """Stage every change but agent-hopper's own state folder."""
    _git(cwd, "add", "-A", "--", ".", env=env)
    _git(cwd, "rm", "-r", "-q", "--cached", "--ignore-unmatch", "--", ".agent-hopper", env=env)


def repo_root(workdir: Path) -> Path | None:
    try:
        res = _git(workdir, "rev-parse", "--show-toplevel", check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return Path(res.stdout.decode().strip()) if res.returncode == 0 and res.stdout.strip() else None


def snapshot(root: Path) -> str:
    """A commit of the working tree as it is, tracked changes and new files
    alike, made with a separate index so the user's index stays as it is."""
    head = _git(root, "rev-parse", "--verify", "--quiet", "HEAD^{commit}", check=False).stdout.decode().strip()
    if not head:
        raise WorktreeError("the project has no commit yet")
    with tempfile.TemporaryDirectory() as tmp:
        env = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
        _git(root, "read-tree", head, env=env)
        _add_all(root, env)
        tree = _git(root, "write-tree", env=env).stdout.decode().strip()
    if tree == _git(root, "rev-parse", f"{head}^{{tree}}").stdout.decode().strip():
        return head
    return _git(root, "commit-tree", tree, "-p", head, "-m", "agent-hopper: snapshot for a subtask",
                env={"GIT_AUTHOR_NAME": "agent-hopper", "GIT_AUTHOR_EMAIL": "agent-hopper@localhost",
                     "GIT_COMMITTER_NAME": "agent-hopper", "GIT_COMMITTER_EMAIL": "agent-hopper@localhost"}
                ).stdout.decode().strip()


def _included(root: Path) -> list[Path]:
    """Ignored files that .worktreeinclude names."""
    if not (root / INCLUDE).is_file():
        return []
    res = _git(root, "ls-files", "--others", "--ignored", "--exclude-from", INCLUDE, check=False)
    ignored = set(_git(root, "ls-files", "--others", "--ignored", "--exclude-standard", check=False)
                  .stdout.decode().splitlines())
    return [Path(n) for n in res.stdout.decode().splitlines() if n in ignored and not n.startswith(".agent-hopper/")]


@dataclass
class Worktree:
    root: Path  # the project's repository
    path: Path
    base: str  # the snapshot it started from
    label: str

    @classmethod
    def create(cls, workdir: Path, label: str) -> Worktree:
        root = repo_root(Path(workdir))
        if root is None:
            raise WorktreeError("the project is not a git repository")
        base = snapshot(root)
        name = f"{label}-{uuid.uuid4().hex[:8]}"
        path = root / ROOT / name
        path.parent.mkdir(parents=True, exist_ok=True)
        _git(root, "worktree", "add", "--detach", str(path), base)
        for rel in _included(root):
            src = root / rel
            with contextlib.suppress(OSError):
                if src.is_file() and src.stat().st_size <= INCLUDE_LIMIT:
                    (path / rel).parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src, path / rel)
        return cls(root, path, base, name)

    def diff(self) -> bytes:
        """Everything the subtask changed, new files included, as a binary patch."""
        with tempfile.TemporaryDirectory() as tmp:
            env = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
            _git(self.path, "read-tree", self.base, env=env)
            _add_all(self.path, env)
            return _git(self.path, "diff", "--cached", "--binary", self.base, env=env).stdout

    def bring_back(self) -> str:
        """Apply the subtask's changes to the project folder. Returns what
        happened, for the subtask's report."""
        patch = self.diff()
        if not patch.strip():
            return "It changed no files."
        files = [line.split(" b/", 1)[-1] for line in patch.decode(errors="replace").splitlines()
                 if line.startswith("diff --git ")]
        listed = ", ".join(files[:20]) + (" …" if len(files) > 20 else "")
        ok = _git(self.root, "apply", "--binary", "--whitespace=nowarn", input=patch, check=False)
        if ok.returncode == 0:
            return f"Its changes were applied to the project folder: {listed}."
        branch = f"agent-hopper/{self.label}"
        keep = self.root / PATCHES / f"{self.label}.patch"
        keep.parent.mkdir(parents=True, exist_ok=True)
        keep.write_bytes(patch)
        with contextlib.suppress(WorktreeError):
            _add_all(self.path, None)
            _git(self.path, "-c", "user.name=agent-hopper", "-c", "user.email=agent-hopper@localhost",
                 "commit", "--quiet", "--no-verify", "-m", f"agent-hopper: subtask {self.label}")
            _git(self.root, "branch", "--force", branch, "HEAD", check=False)
            _git(self.path, "branch", "--force", branch, "HEAD")
        why = ok.stderr.decode(errors="replace").strip().splitlines()[:3]
        return (f"Its changes could NOT be applied to the project folder, which changed in the meantime "
                f"({'; '.join(why)}). Nothing was changed there. They are kept on branch {branch} and in "
                f"{keep.relative_to(self.root)}: merge or apply them yourself. Files: {listed}.")

    def remove(self) -> None:
        _git(self.root, "worktree", "remove", "--force", str(self.path), check=False)
        shutil.rmtree(self.path, ignore_errors=True)
        _git(self.root, "worktree", "prune", check=False)


# ------------------------------------------------------------------ how many at once

@contextlib.contextmanager
def slot(workdir: Path, *, isolated: bool, limit: int, poll: float = 0.5) -> Iterator[None]:
    """Wait for a turn to run a subtask. An isolated one takes one of `limit`
    slots; one in the project folder takes them all, so it runs alone. Slots
    are lock files, so they hold across the processes of one project."""
    folder = Path(workdir) / SLOTS
    folder.mkdir(parents=True, exist_ok=True)
    wanted = 1 if isolated else limit
    held: list = []
    try:
        while len(held) < wanted:
            for i in range(limit):
                if len(held) == wanted:
                    break
                path = folder / f"{i}.lock"
                if any(h.name == str(path) for h in held):
                    continue
                f = open(path, "a")  # noqa: SIM115 - closed below
                try:
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    f.close()
                    continue
                held.append(f)
            if len(held) < wanted:
                if not isolated:  # give back what it has, so that two such waits cannot block each other
                    for f in held:
                        fcntl.flock(f, fcntl.LOCK_UN)
                        f.close()
                    held = []
                time.sleep(poll)
        yield
    finally:
        for f in held:
            with contextlib.suppress(OSError):
                fcntl.flock(f, fcntl.LOCK_UN)
            f.close()
