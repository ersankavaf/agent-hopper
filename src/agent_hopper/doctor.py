"""`agent-hopper doctor`: is this project set up the way agents work best?

Looks at what the agents read and what checks their work, and says what to
change. It reads files only: it runs no model and changes nothing.

- AGENTS.md (Codex and, without a CLAUDE.md, Claude Code read it): is there
  one, does it say how to run the tests, is it short, is it shouting?
- CLAUDE.md next to AGENTS.md: Claude Code then reads only CLAUDE.md, unless it
  imports AGENTS.md (a line "@AGENTS.md").
- checks: roles that do work without any, and the commands the project
  suggests.
- REVIEW.md, for the reviewers.
- isolation = "worktree" and ignored files a subtask may need (.worktreeinclude).
- [safety] and the access levels.
"""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from . import standards
from .config import RECEPTIONIST, Config

OK, HINT, WARN = "ok", "hint", "warn"
LONG = 200  # lines: past this an instruction file costs more than it helps
_SHOUT = re.compile(r"\b(IMPORTANT|CRITICAL|MUST|NEVER|ALWAYS)\b")
_TEST_WORDS = re.compile(r"\b(test|tests|pytest|unittest|jest|vitest|cargo test|go test|make check|npm run)\b", re.I)


@dataclass(frozen=True)
class Finding:
    level: str
    what: str
    fix: str = ""


def suggested_checks(root: Path) -> list[str]:
    """Test commands the project's own files point to."""
    out = []
    pyproject = root / "pyproject.toml"
    text = pyproject.read_text(encoding="utf-8", errors="replace") if pyproject.is_file() else ""
    uv = (root / "uv.lock").exists()
    lock = (root / "uv.lock").read_text(encoding="utf-8", errors="replace") if uv else ""
    has_pytest = "pytest" in text or 'name = "pytest"' in lock or (root / "pytest.ini").exists() \
        or (root / "conftest.py").exists()
    tests = root / "tests"
    files = list(tests.rglob("test_*.py")) if tests.is_dir() else []
    sources = [f.read_text(encoding="utf-8", errors="replace") for f in files[:50]]
    # Plain `def test_...` functions are pytest tests: unittest would run none of them and pass.
    bare = any(re.search(r"^def test_", src, re.M) for src in sources)
    classes = any("unittest.TestCase" in src or "(TestCase)" in src for src in sources)
    python = "uv run python" if uv else "python3"
    if has_pytest:
        out.append("uv run pytest -q" if uv else "python3 -m pytest -q")
    elif bare:
        out.append("uv run --with pytest pytest -q tests" if uv else "python3 -m pytest -q tests")
    elif classes or ((text or (root / "setup.py").exists()) and files):
        out.append(f"{python} -m unittest discover -s tests")
    if "ruff" in text:
        out.append("uv run ruff check ." if uv else "ruff check .")
    package = root / "package.json"
    if package.is_file():
        try:
            scripts = json.loads(package.read_text(encoding="utf-8")).get("scripts") or {}
        except (OSError, ValueError, AttributeError):
            scripts = {}
        if "test" in scripts:
            out.append("npm test")
        if "lint" in scripts:
            out.append("npm run lint")
    if (root / "Cargo.toml").exists():
        out.append("cargo test")
    if (root / "go.mod").exists():
        out.append("go test ./...")
    makefile = root / "Makefile"
    if makefile.is_file() and re.search(r"^test:", makefile.read_text(encoding="utf-8", errors="replace"), re.M):
        out.append("make test")
    return out


def _instructions(root: Path) -> list[Finding]:
    found: list[Finding] = []
    agents = root / "AGENTS.md"
    claude = next((p for p in (root / "CLAUDE.md", root / ".claude" / "CLAUDE.md") if p.is_file()), root / "CLAUDE.md")
    if not agents.is_file() and not claude.is_file():
        return [Finding(WARN, "no AGENTS.md: agents have to guess how to build and test this project",
                        "write one with /init in Claude Code or Codex, then cut it down to what they cannot see "
                        "in the code: the test and lint commands, conventions, what not to touch")]
    if claude.is_file() and agents.is_file():
        text = claude.read_text(encoding="utf-8", errors="replace")
        if not re.search(r"^@(\./)?AGENTS\.md\s*$", text, re.M):
            found.append(Finding(WARN, "CLAUDE.md and AGENTS.md both exist: Claude Code reads only CLAUDE.md, "
                                       "Codex only AGENTS.md, so the two agents of a pair follow different rules",
                                 "put a line @AGENTS.md in CLAUDE.md, and keep the shared rules in AGENTS.md"))
        else:
            found.append(Finding(OK, "CLAUDE.md imports AGENTS.md: both agents read the same rules"))
    main = agents if agents.is_file() else claude
    text = main.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    if len(lines) > LONG:
        found.append(Finding(HINT, f"{main.name} has {len(lines)} lines; past about {LONG} it costs more than "
                                   "it helps", "keep what agents cannot find in the code; move step-by-step "
                                               "procedures into skills, and rules that may not be broken into checks"))
    if not _TEST_WORDS.search(text):
        found.append(Finding(WARN, f"{main.name} does not say how to run the tests",
                             "add the exact commands, including how to run one test file"))
    shouting = len(_SHOUT.findall(text))
    if shouting >= 5:
        found.append(Finding(HINT, f"{main.name} has {shouting} IMPORTANT/MUST/NEVER-style words: current models "
                                   "follow plain instructions, and shouting makes them over-apply a rule",
                             "write each rule once, plainly, with its reason; a rule with no exceptions belongs in "
                             "a check or [safety] deny"))
    if not found:
        found.append(Finding(OK, f"{main.name} is there and says how to run the tests"))
    return found


def _checks(cfg: Config, root: Path) -> list[Finding]:
    workers = [rc for name, rc in cfg.roles.items() if name != RECEPTIONIST and rc.access != "read-only"]
    missing = [rc.name for rc in workers if not rc.checks]
    if not missing:
        return [Finding(OK, "every role that changes files has checks that agent-hopper runs after the work")]
    hint = suggested_checks(root)
    fix = ("add under the role: checks = [" + ", ".join(f'"{c}"' for c in hint) + "]") if hint else \
        'add under the role: checks = ["<your test command>"]'
    return [Finding(WARN, f"no checks for {', '.join(missing)}: nothing but the agents' own word says the work is "
                          "right", fix)]


def _review(cfg: Config, root: Path) -> list[Finding]:
    if not any(rc.partner or rc.critic for rc in cfg.roles.values()):
        return []
    found = standards.find(root)
    if found:
        return [Finding(OK, f"reviewers read {found.relative_to(root)}")]
    return [Finding(HINT, "no review standard (REVIEW.md): reviewers judge by taste",
                    "agent-hopper review-guide --write drafts one from this project's files")]


def _isolation(cfg: Config, root: Path) -> list[Finding]:
    isolated = [rc.name for rc in cfg.roles.values() if rc.isolation]
    if not isolated:
        return []
    out = []
    if not (root / ".git").exists():
        out.append(Finding(WARN, f"{', '.join(isolated)} work in a git worktree, but this folder is not a git "
                                 "repository, so those subtasks cannot start"))
    if any((root / n).exists() for n in (".env", ".env.local")) and not (root / ".worktreeinclude").exists():
        out.append(Finding(HINT, "a worktree does not get ignored files such as .env",
                           "list the ones subtasks need in .worktreeinclude (.gitignore syntax)"))
    return out


def _safety(cfg: Config) -> list[Finding]:
    out = []
    full = [rc.name for rc in cfg.roles.values() if rc.access == "full"]
    if not cfg.safety.guard:
        out.append(Finding(WARN, "[safety] guard is off: agents may force-push, reset --hard or read .env",
                           "remove guard = false, and allow what you need with a narrower rule"))
    elif full:
        out.append(Finding(OK, f"{', '.join(full)} run with full access; the guard rules still refuse what cannot "
                               "be taken back (Claude Code)"))
    claude_full = [rc.name for rc in cfg.roles.values() if rc.access == "full" and rc.primary.provider == "claude"]
    if claude_full:
        out.append(Finding(HINT, f"{', '.join(claude_full)}: access = \"auto\" lets Claude Code run commands "
                                 "with a safety check on each risky one, instead of none"))
    return out


def in_git(root: Path) -> bool:
    try:
        res = subprocess.run(["git", "rev-parse", "--is-inside-work-tree"], cwd=root, capture_output=True, text=True,
                             timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return res.returncode == 0 and res.stdout.strip() == "true"


def _git(root: Path) -> list[Finding]:
    if in_git(root):
        return []
    return [Finding(WARN, "this folder is not a git repository: agent-hopper cannot see what the agents changed, "
                          "so it never runs your checks, and the partner and critics get no diff of the work",
                    "git init in this folder, and commit now and then")]


NEW_PROJECT = Finding(HINT, "a new project with little code yet: AGENTS.md, REVIEW.md and the test command come with "
                            "the code", "the lead writes AGENTS.md and REVIEW.md once there is working code; add a test "
                                        "command when there is something to test: agent-hopper checks add \"<command>\"")


def examine(cfg: Config, root: Path) -> list[Finding]:
    root = Path(root)
    notes = [*_instructions(root), *_checks(cfg, root), *_review(cfg, root)] if standards.has_code(root) else [NEW_PROJECT]
    return [*_git(root), *notes, *_isolation(cfg, root), *_safety(cfg)]


def render(findings: list[Finding]) -> str:
    marks = {OK: "✓", HINT: "·", WARN: "!"}
    lines = []
    for f in findings:
        lines.append(f"{marks[f.level]} {f.what}")
        if f.fix:
            lines.append(f"    → {f.fix}")
    warn = sum(f.level == WARN for f in findings)
    lines += ["", "Nothing to fix." if not warn else f"{warn} thing(s) worth fixing."]
    return "\n".join(lines)
