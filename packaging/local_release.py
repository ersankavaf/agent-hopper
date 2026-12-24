"""Finish a release from this machine, when CI could not build its platform.

    python3 packaging/local_release.py v0.2.0

GitHub's macOS arm64 runners are sometimes unavailable for a long time. Then
the release workflow publishes the release without that build, and this script
adds it from a Mac:

1. checks out exactly the tagged commit in a temporary worktree (nothing
   uncommitted from your checkout gets in), and builds it there
   (packaging/build.py, which also checks the version and the providers);
2. if the release exists, uploads the build; if it does not (the workflow was
   cancelled), creates it with the builds CI did finish and the changelog notes;
3. rewrites SHA256SUMS over every build in the release, so install.sh can
   check each one.

Needs git, gh (signed in, allowed to write releases) and uv.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TARGETS = ("linux-x86_64", "linux-arm64", "macos-x86_64", "macos-arm64")  # what install.sh can ask for


def run(*args: str, cwd: Path | None = None, capture: bool = False) -> str:
    out = subprocess.run(args, cwd=cwd or ROOT, check=True, text=True,
                         stdout=subprocess.PIPE if capture else None)
    return out.stdout if capture else ""


def release_exists(tag: str) -> bool:
    return subprocess.run(["gh", "release", "view", tag], cwd=ROOT, capture_output=True).returncode == 0


def notes_for(version: str, changelog: Path) -> str:
    lines, on = [], False
    for line in changelog.read_text(encoding="utf-8").splitlines():
        if line.startswith("## "):
            on = line == f"## {version}"
            continue
        if on:
            lines.append(line)
    text = "\n".join(lines).strip()
    if not text:
        raise SystemExit(f"CHANGELOG.md has no '## {version}' section")
    return text


def main() -> int:
    if len(sys.argv) != 2 or not sys.argv[1].startswith("v"):
        raise SystemExit("usage: python3 packaging/local_release.py vX.Y.Z")
    tag = sys.argv[1]
    version = tag[1:]
    run("git", "fetch", "--tags", "--quiet", "origin")
    with tempfile.TemporaryDirectory() as tmp:
        tree, assets = Path(tmp) / "tree", Path(tmp) / "assets"
        assets.mkdir()
        run("git", "worktree", "add", "--detach", str(tree), tag)
        try:
            env = {**os.environ, "UV_PYTHON_PREFERENCE": "only-managed"}
            subprocess.run(["uvx", "--python", "3.13", "--from", "pyinstaller", "python", "packaging/build.py"],
                           cwd=tree, env=env, check=True)
            [local] = (tree / "dist").glob("agent-hopper-*.tar.gz")
            shutil.copy(local, assets / local.name)
            notes = notes_for(version, tree / "CHANGELOG.md")
        finally:
            run("git", "worktree", "remove", "--force", str(tree))

        exists = release_exists(tag)
        if exists:
            run("gh", "release", "download", tag, "--pattern", "agent-hopper-*.tar.gz", "--dir", str(assets),
                "--skip-existing")
        else:
            runs = json.loads(run("gh", "run", "list", "--workflow", "release.yml", "--branch", tag,
                                  "--json", "databaseId", "--limit", "1", capture=True))
            if runs:
                run("gh", "run", "download", str(runs[0]["databaseId"]), "--pattern", "build-*",
                    "--dir", str(assets / "ci"))
                for built in list((assets / "ci").rglob("agent-hopper-*.tar.gz")):  # list first: we move them
                    if not (assets / built.name).exists():  # this machine's own build wins
                        shutil.move(str(built), assets / built.name)
                shutil.rmtree(assets / "ci")

        builds = sorted(assets.glob("agent-hopper-*.tar.gz"))
        missing = [t for t in TARGETS if not (assets / f"agent-hopper-{t}.tar.gz").exists()]
        if missing:
            raise SystemExit(f"{tag}: no build for {', '.join(missing)}; nothing was published")
        sums = "".join(f"{hashlib.sha256(b.read_bytes()).hexdigest()}  {b.name}\n" for b in builds)
        (assets / "SHA256SUMS").write_text(sums, encoding="utf-8")
        print(sums, end="")
        if exists:
            run("gh", "release", "upload", tag, str(assets / local.name), str(assets / "SHA256SUMS"), "--clobber")
        else:
            notes_file = assets.parent / "notes.md"
            notes_file.write_text(notes + "\n", encoding="utf-8")
            run("gh", "release", "create", tag, *map(str, builds), str(assets / "SHA256SUMS"),
                "--title", f"agent-hopper {tag}", "--notes-file", str(notes_file), "--verify-tag")
    print(f"{tag}: {len(builds)} builds, SHA256SUMS updated")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
