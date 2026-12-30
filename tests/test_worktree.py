"""Subtasks in a worktree of their own (worktree.py) and how many run at once."""

from __future__ import annotations

import os
import subprocess
import tempfile
import threading
import time
import tomllib
import unittest
from pathlib import Path
from unittest import mock

from agent_hopper import config, delegate, worktree
from tests.test_handover import FakeProvider, done, init

CFG = """
[providers.a]
[roles.lead]
provider = "a"
delegates_to = ["video"]
[roles.video]
does = "ffmpeg jobs"
provider = "a"
access = "full"
isolation = "worktree"
"""


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True,
                          capture_output=True, text=True).stdout


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        git(self.root, "init", "-q")
        (self.root / ".gitignore").write_text(".env\n.agent-hopper/\n")
        (self.root / "a.txt").write_text("one\ntwo\nthree\n")
        git(self.root, "add", ".")
        git(self.root, "commit", "-qm", "first")

    def tearDown(self):
        self.tmp.cleanup()


class WorktreeTests(Base):
    def test_it_starts_from_the_project_as_it_is_and_brings_the_work_back(self):
        (self.root / "a.txt").write_text("one\nTWO\nthree\n")  # not committed
        (self.root / "new.txt").write_text("not added yet\n")
        (self.root / ".env").write_text("SECRET=1\n")
        (self.root / ".worktreeinclude").write_text(".env\n")
        git(self.root, "add", "new.txt")
        index_before = git(self.root, "diff", "--cached", "--name-only")
        wt = worktree.Worktree.create(self.root, "video")
        try:
            self.assertEqual((wt.path / "a.txt").read_text(), "one\nTWO\nthree\n")
            self.assertTrue((wt.path / "new.txt").exists())
            self.assertEqual((wt.path / ".env").read_text(), "SECRET=1\n")  # named in .worktreeinclude
            self.assertEqual(git(self.root, "diff", "--cached", "--name-only"), index_before)  # index untouched
            (wt.path / "a.txt").write_text("one\nTWO\nthree\nfour\n")
            (wt.path / "out.mp4").write_bytes(b"\x00\x01video")
            said = wt.bring_back()
        finally:
            wt.remove()
        self.assertIn("applied", said)
        self.assertEqual((self.root / "a.txt").read_text(), "one\nTWO\nthree\nfour\n")
        self.assertEqual((self.root / "out.mp4").read_bytes(), b"\x00\x01video")
        self.assertFalse(wt.path.exists())
        self.assertNotIn(str(wt.path), git(self.root, "worktree", "list"))

    def test_a_patch_that_no_longer_applies_is_kept(self):
        wt = worktree.Worktree.create(self.root, "video")
        try:
            (wt.path / "a.txt").write_text("one\nzwei\nthree\n")
            (self.root / "a.txt").write_text("one\ndeux\nthree\n")  # the same line, meanwhile
            said = wt.bring_back()
        finally:
            wt.remove()
        self.assertIn("could NOT be applied", said)
        self.assertEqual((self.root / "a.txt").read_text(), "one\ndeux\nthree\n")
        branch = said.split("branch ")[1].split(" ")[0]
        self.assertIn("zwei", git(self.root, "show", f"{branch}:a.txt"))
        self.assertTrue(list((self.root / worktree.PATCHES).glob("*.patch")))

    def test_not_a_repository(self):
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(worktree.WorktreeError):
            worktree.Worktree.create(Path(tmp), "video")


class SlotTests(Base):
    def test_isolated_subtasks_share_the_slots_and_one_in_the_folder_runs_alone(self):
        running, most, lock = [0], [0], threading.Lock()

        def work(isolated: bool) -> None:
            with worktree.slot(self.root, isolated=isolated, limit=2, poll=0.01):
                with lock:
                    running[0] += 1
                    most[0] = max(most[0], running[0])
                    alone = running[0] == 1
                time.sleep(0.1)
                with lock:
                    running[0] -= 1
                if not isolated:
                    self.assertTrue(alone)

        threads = [threading.Thread(target=work, args=(True,)) for _ in range(4)]
        threads.append(threading.Thread(target=work, args=(False,)))
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        self.assertEqual(most[0], 2)


class DelegateTests(Base):
    def test_a_subtask_works_in_a_worktree_and_its_changes_come_back(self):
        cfg = config.parse(tomllib.loads(CFG), path=self.root / "agent-hopper.toml")
        seen: list[Path] = []

        class Editing(FakeProvider):
            def run(self, request):
                seen.append(request.workdir)
                (request.workdir / "cut.txt").write_text("the clip\n")
                return super().run(request)

        fake = Editing("a", [[init("v1"), done("cut it", session="v1")]])
        with mock.patch("agent_hopper.registry.get", side_effect=lambda name: lambda: fake), \
                mock.patch.dict(os.environ, {delegate.SUBTASK_ENV: ""}):
            ok, text = delegate.make_subtask_runner(cfg, self.root, None)("video", "cut the clip")
        self.assertTrue(ok, text)
        self.assertNotEqual(seen[0], self.root)
        self.assertIn(".agent-hopper/worktrees", seen[0].as_posix())
        self.assertIn("worktree of its own", text)
        self.assertEqual((self.root / "cut.txt").read_text(), "the clip\n")
        self.assertFalse(seen[0].exists())

    def test_the_delegator_is_told_it_may_run_them_at_once(self):
        cfg = config.parse(tomllib.loads(CFG))
        text = delegate.delegator_instructions(cfg, "lead")
        self.assertIn("can run at the same time, up to 3 at once", text)


if __name__ == "__main__":
    unittest.main()
