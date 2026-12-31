"""The project's review standard: REVIEW.md.

A reviewer that is not told what failure means in a project falls back on
taste: style, extras, and five ways to say the same thing. REVIEW.md says it:
what counts as a problem, what evidence a finding needs, what to skip. Code
Review tools read it too (Claude Code's /code-review; Codex reads a
code_review.md named in AGENTS.md).

agent-hopper gives it to every reviewer (critic, partner) with the work. A
project without one is offered a draft once: built from the project's own
files (the setup's checks, CI, the languages and the risky folders it has),
with no model run, shown before anything is written. A "no" is remembered in
.agent-hopper/prefs.json.

The lead keeps the project's notes for agents with the code (`docs_note`): a
new project gets none (there is nothing to say yet) and the lead writes
AGENTS.md and REVIEW.md once there is working code; a project with code but
without them gets the lead's offer to write them, once; and the lead keeps
the ones that exist true as the project changes.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from pathlib import Path

from .config import Config

NAMES = ("REVIEW.md", "code_review.md", ".github/REVIEW.md", "docs/REVIEW.md")
PREFS = Path(".agent-hopper") / "prefs.json"
LIMIT = 4000  # characters of the standard given to a reviewer
RISKY = ("migrations", "migrate", "auth", "security", "payments", "billing", "infra", "terraform", "deploy",
         ".github", "k8s", "helm", "secrets")
QUESTION = ("Review rules: this project has no REVIEW.md, so when the partner checks the agents' work it goes "
            "by its own judgement. agent-hopper can draft one from your project's files (what counts as a bug, what "
            "proof a finding needs, what to leave out), and shows it to you before anything is written. "
            "Draft one now?")


def find(workdir: Path) -> Path | None:
    for name in NAMES:
        path = Path(workdir) / name
        if path.is_file():
            return path
    return None


def review_section(workdir: Path) -> str:
    """The standard as a prompt section for a reviewer; empty without one."""
    path = find(workdir)
    if path is None:
        return ""
    try:
        text = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""
    if not text:
        return ""
    if len(text) > LIMIT:
        text = text[:LIMIT] + f"\n\n[… the rest is in {path.name}]"
    return (f"# This project's review standard ({path.name})\n\nJudge the work by it; where it and the instructions "
            f"below differ, it wins.\n\n{text}\n\n")


# ------------------------------------------------------------------ the draft


def _commands(cfg: Config | None) -> list[str]:
    if cfg is None:
        return []
    return list(dict.fromkeys(c for rc in cfg.roles.values() for c in rc.checks))


def _languages(root: Path) -> list[str]:
    marks = {"pyproject.toml": "Python", "setup.py": "Python", "requirements.txt": "Python",
             "package.json": "JavaScript/TypeScript", "Cargo.toml": "Rust", "go.mod": "Go", "pom.xml": "Java",
             "build.gradle": "Java/Kotlin", "build.gradle.kts": "Kotlin", "Gemfile": "Ruby", "composer.json": "PHP",
             "Package.swift": "Swift", "CMakeLists.txt": "C/C++"}
    return list(dict.fromkeys(lang for name, lang in marks.items() if (root / name).exists()))


def _risky(root: Path) -> list[str]:
    found = []
    for dirpath, dirnames, _ in os.walk(root):
        rel = Path(dirpath).relative_to(root)
        if len(rel.parts) >= 3:
            dirnames[:] = []
            continue
        dirnames[:] = [d for d in dirnames if d not in (".git", "node_modules", ".venv", "venv", ".agent-hopper",
                                                        "dist", "build", "__pycache__", "target")]
        for d in dirnames:
            if d.lower() in RISKY:
                found.append((rel / d).as_posix() + "/")
    return sorted(found)[:12]


def _ci(root: Path) -> list[str]:
    folder = root / ".github" / "workflows"
    names = sorted(p.name for p in folder.glob("*.y*ml")) if folder.is_dir() else []
    others = [n for n in (".gitlab-ci.yml", ".circleci/config.yml", "Jenkinsfile", "azure-pipelines.yml")
              if (root / n).exists()]
    return [f".github/workflows/{n}" for n in names] + others


def draft(workdir: Path, cfg: Config | None = None) -> str:
    """A REVIEW.md for this project, from its own files. Runs no model."""
    root = Path(workdir)
    commands, ci, risky, langs = _commands(cfg), _ci(root), _risky(root), _languages(root)
    out = ["# Review standard", "",
           "How to review changes to this project, for people and for AI reviewers. A finding is a defect in what "
           "the change does, shown with evidence; everything else is noise.", "",
           "## What counts as a problem", "",
           "- The change does not do what the task asked, or does only part of it.",
           "- It breaks behaviour that worked: a test, a command, an output file, a public interface.",
           "- A bug: wrong results, a crash, lost data, a race, an error that is swallowed.",
           "- Security: secrets in code or logs, input that is trusted without a check, a permission that is "
           "too wide.",
           "- A test that was weakened, skipped or deleted to make the change pass.", "",
           "## Evidence", "",
           "- Name the place: `file:line`, or the output file.",
           "- Say how to see it: the command or the input, and the wrong result. A finding you could not confirm is "
           "marked as such.",
           "- When the same mistake is in several places, say so, so that the fix covers all of them.",
           "- \"Tests pass\" counts with the command and its output, not without.", ""]
    out += ["## Already checked: do not repeat it", ""]
    if commands or ci:
        out += [f"- `{c}` (run by agent-hopper after the work)" for c in commands]
        out += [f"- CI: `{c}`" for c in ci]
    else:
        out.append("- Formatting and lint, where a tool checks them. Name the project's test and lint commands here.")
    out += ["", "Read their output instead of re-checking by eye.", "",
            "## Look harder at", ""]
    if risky:
        out += [f"- `{d}`" for d in risky]
    out += ["- Code that runs on many inputs or in many places: a small mistake there is a big one.",
            "- Anything that cannot be undone: migrations, deletes, published interfaces, releases.", "",
            "## Skip", "",
            "- Style and naming that the linter does not care about.",
            "- Extras the task did not ask for, and rewrites of code that works.",
            "- Mark small points `minor:`, and give five of them at most.", ""]
    if langs:
        out += ["## The project", "", f"Written in {', '.join(langs)}. Keep to the conventions already in the code.",
                ""]
    return "\n".join(out).rstrip() + "\n"


# ------------------------------------------------------------------ the offer


def _prefs(workdir: Path) -> dict:
    try:
        data = json.loads((Path(workdir) / PREFS).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def declined(workdir: Path, what: str = "review_md") -> bool:
    """Whether the user said no to this offer in this project (review_md, checks)."""
    return _prefs(workdir).get(what) == "declined"


def remember_no(workdir: Path, what: str = "review_md") -> None:
    _set_pref(workdir, what, "declined")


def write(workdir: Path, text: str) -> Path:
    path = Path(workdir) / "REVIEW.md"
    path.write_text(text, encoding="utf-8")
    return path


def offer(workdir: Path, cfg: Config | None, ask: Callable[[str, str], str], say: Callable[[str], None]) -> bool:
    """Ask once whether to create REVIEW.md, show the draft, and write it when
    the user agrees. True: it was written. Nothing is asked when the project has
    a standard, or the user said no before."""
    if find(workdir) or declined(workdir):
        return False
    if ask(f"{QUESTION} [y/N]", "n").strip().lower() not in ("y", "yes"):
        remember_no(workdir)
        say("OK, no REVIEW.md; agent-hopper will not ask again here. Later: run agent-hopper review-guide, or ask "
            "your agents to write one.")
        return False
    text = draft(workdir, cfg)
    say("\n" + text)
    if ask("Save this as REVIEW.md? You can edit it afterwards. [Y/n]", "y").strip().lower() in ("", "y", "yes"):
        path = write(workdir, text)
        say(f"Wrote {path.name}. Reviewers read it from now on; commit it so the team does too.")
        return True
    remember_no(workdir)
    say("Left as it is; agent-hopper will not ask again here.")
    return False


# ----------------------------------------------------------- notes for agents

CODE_SUFFIXES = {".py", ".ipynb", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".go", ".rs", ".java", ".kt", ".kts",
                 ".scala", ".c", ".h", ".cc", ".cpp", ".hpp", ".cs", ".rb", ".php", ".swift", ".m", ".lua", ".r",
                 ".jl", ".dart", ".ex", ".exs", ".sh", ".sql", ".vue", ".svelte", ".zig", ".hs", ".ml"}
SKIP_DIRS = {".git", "node_modules", ".venv", "venv", ".agent-hopper", "dist", "build", "__pycache__", "target",
             ".idea", ".vscode"}
CODE_ENOUGH = 3  # source files: fewer is a project that has barely started


def has_code(workdir: Path, enough: int = CODE_ENOUGH) -> bool:
    """Whether the project has some code yet (a few source files, three
    folders deep at most), as opposed to a new, nearly empty one."""
    root, found = Path(workdir), 0
    for dirpath, dirnames, filenames in os.walk(root):
        if len(Path(dirpath).relative_to(root).parts) >= 3:
            dirnames[:] = []
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")]
        found += sum(1 for f in filenames if Path(f).suffix.lower() in CODE_SUFFIXES)
        if found >= enough:
            return True
    return False


ABOUT = {"AGENTS.md": "how to set up, build, run and test the project, its layout, conventions and rules; short, "
                      "for agents (Codex reads it, and Claude Code through a CLAUDE.md with the one line @AGENTS.md)",
         "REVIEW.md": "what counts as a problem in a review of this project, what evidence a finding needs, what "
                      "to skip (agent-hopper gives it to every reviewer)"}
NEW_PROJECT = ("This project has little or no code yet, so it has no {missing}, and that is right: there is "
               "nothing to put in them yet. Write them with the code instead: once there is working code with a way "
               "to run and test it, add {missing} in the same change ({about}), and tell the user in one line. "
               "From then on keep them true as the project grows, and add tests with new code.")
OFFER = ("This project has code but no {missing}. At the end of your first reply in this session, offer the user "
         "once, in one line, to write {them} from what you learn of the code ({about}). Write {them} only if the "
         "user says yes.")
KEEP = ("Keep {present} true as the project changes: when a change alters how the project is built, run or "
        "tested, its conventions, or what reviewers should look for, update {it} in the same change, briefly and in "
        "the style already there.")


def _agents_md(root: Path) -> bool:
    return (root / "AGENTS.md").is_file()


def docs_note(workdir: Path, *, remember: bool = True) -> str:
    """What the lead is told about AGENTS.md and REVIEW.md in this project.
    The offer to write missing ones is made in one session only: `remember`
    notes in prefs.json that it was made."""
    root = Path(workdir)
    present = [n for n, ok in (("AGENTS.md", _agents_md(root)), ("REVIEW.md", find(root) is not None)) if ok]
    missing = [n for n in ("AGENTS.md", "REVIEW.md") if n not in present]
    parts = []
    if missing:
        about = "; ".join(f"{n}: {ABOUT[n]}" for n in missing)
        names = " and ".join(missing)
        if not has_code(root):
            parts.append(NEW_PROJECT.format(missing=names, about=about))
        elif _prefs(root).get("docs_offered") != names:
            parts.append(OFFER.format(missing=names, them="them" if len(missing) > 1 else "it", about=about))
            if remember:
                _set_pref(root, "docs_offered", names)
    if present:
        parts.append(KEEP.format(present=" and ".join(present), it="them" if len(present) > 1 else "it"))
    return "\n\n".join(parts)


def _set_pref(workdir: Path, key: str, value: str) -> None:
    path = Path(workdir) / PREFS
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({**_prefs(workdir), key: value}, indent=2), encoding="utf-8")
    except OSError:
        pass
