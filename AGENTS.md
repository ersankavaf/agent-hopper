# AGENTS.md

Guidance for AI coding agents (and people) working on agent-hopper. Read this before changing code.

## What this is

agent-hopper runs the AI subscriptions a user already has (Claude Code, Codex CLI, Qwen Code,
Antigravity, Muse) as one team. It never calls a model API itself: it starts each provider's own
CLI, with the user's own sign-in, and reads what it streams back. Two setups share the code:

- **Lead pair** (`pair.py`, `front.py`): two strong models from different providers think every
  request through together; the chair does the work and the partner checks the result.
- **Team** (`router.py`, `reception.py`, `delegate.py`): a receptionist routes work to lead, mid
  and simple roles, optionally with a critic (`review.py`).

- **Your own team**: any roles, named by the user (`does`, `delegates_to`, `[team] front`); any of
  them can be a pair. The two setups above are special cases of it.

Both sit on the same base: providers, headless runs, quota and handover. Never assume fixed role
names: read them from the config (`Config.work_roles`, `delegates`, `front_role`, `default_role`,
`RoleConfig.about`). Only `receptionist` (routes, never works) and `lead` (delegates to `mid` and
`simple` by default) have a meaning of their own.

## Commands

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -t .   # all tests, ~15 s
PYTHONPATH=src python3 -m unittest tests.test_pair          # one module
uvx ruff check src tests benchmarks                          # lint (rules in pyproject.toml)
uvx ruff check src tests benchmarks --fix                    # safe autofixes
UV_PYTHON_PREFERENCE=only-managed uvx --python 3.13 --from pyinstaller python packaging/build.py  # prebuilt, in dist/
PYTHONPATH=src python3 -m agent_hopper --help                # run from the checkout
```

Run the tests and ruff before you report work as done. Both must pass.

## Layout

```
src/agent_hopper/
  cli.py            argparse entry point; every subcommand is a cmd_* function
  config.py         agent-hopper.toml: parse, validate, render (render round-trips through parse)
  wizard.py         `agent-hopper configure`: the setup questions
  terminal.py       arrow-key menus for those questions in a terminal
  providers/base.py the provider plugin contract; providers/*.py implement it
  registry.py       finds providers through the `agent_hopper.providers` entry point group
  run.py            provider-neutral request, events and result of one headless run
  quota.py          provider-neutral quota windows
  handover.py       stops a run when quota runs low and hands the work to a fallback
  orchestrator.py   runs one configured role (handover + optional critic)
  review.py         actor-critic loop
  checks.py         runs the project's own checks (tests, linters) after a role's work; git changes for reviewers
  standards.py      REVIEW.md for reviewers; what the lead is told about writing and keeping AGENTS.md/REVIEW.md
  worktree.py       subtasks in a git worktree of their own, and how many run at once
  longjobs.py       long jobs (training, cluster runs) agents start detached: `agent-hopper jobs`
  doctor.py         `agent-hopper doctor`: how a project is set up for agents
  impact.py         records what a review changed about the work (`agent-hopper stats`)
  pair.py           the lead pair: propose, review, agree, implement, read results
  front.py          the pair inside the lead's own CLI: hooks + the `mcp-pair` MCP server
  reception.py      the receptionist inside its own CLI (`mcp-receptionist`)
  delegate.py       the lead's `mcp-delegate` server for subtasks
  mcpserver.py      minimal stdio JSON-RPC MCP server shared by the three servers above
  proc.py           subprocess runner (faked in tests) and how agent-hopper starts itself
  chat.py           agent-hopper's own plain chat (`agent-hopper chat`)
  sessions.py       what is remembered between sessions, per project (.agent-hopper/)
  status.py, live.py, display.py   status line, live views, everything printed to a terminal
tests/              unittest; one test_*.py per module; fixtures/ holds recorded CLI output
docs/DESIGN.md      design and research notes (Turkish); docs/PLUGINS.md: writing a provider
examples/           pair.toml, team.toml and custom.toml
benchmarks/         published.py: lead against partner from published results; runs no model, not shipped
packaging/          build.py: the prebuilt executable; install.sh (repo root) installs it
```

## Rules

- **Standard library only.** `dependencies = []` in pyproject.toml is deliberate: the tool must
  install anywhere with `uv tool install`. Ask before adding a dependency.
- **Python 3.11+** (tomllib). CI runs the tests on Ubuntu and macOS.
- **It also ships prebuilt** (PyInstaller, `packaging/build.py`), which `install.sh` installs.
  So to start agent-hopper again (hooks, MCP servers, the status line), always use
  `proc.self_command()` and `proc.self_pythonpath()`, never `sys.executable -m agent_hopper`.
  A new module imported only by name must be listed for the build (`registry._BUILTINS` is).
- **Provider-specific code stays in `providers/`.** The rest of the code talks to the `Provider`
  contract in `providers/base.py`. A new capability becomes a method or flag there with a safe
  default (see `supports_lead_cli`), so third-party plugins keep working.
- **Never change the user's own CLI settings.** Hooks, status lines, MCP servers and permissions
  are given per session on the command line (`claude --settings ...`, `codex -c ...`). Do not
  write to `~/.claude`, `~/.codex` or a project's `.claude/` / `.codex/`, and do not mark folders
  as trusted. The one exception is Antigravity, which reads MCP servers only from a file:
  `providers/antigravity.py` (`WorkspaceMcp`) adds them to the workspace file for one run, backs
  the original up and puts it back exactly, even after a crash. Follow that pattern if a CLI
  leaves no other way.
- **Guard rules** (`config.GUARD_RULES`, `[safety]`) go to every Claude Code session through
  `--settings`, headless (`RunRequest.deny`) and interactive (`Provider.supports_guard`). Pass
  `safety=cfg.safety` to every `HandoverRunner` you create.
- **Per-project state lives in `.agent-hopper/`** in the user's project (sessions, logs, jobs,
  pair state). State that several processes write (`sessions.py`, `pair.py`) is locked with `fcntl`.
- **Access levels** are `read-only`, `workspace-write`, `auto`, `full` (`config.ACCESS_LEVELS`). Discussion
  steps run read-only; only the role's own `access` may raise that, and `--access` on the command
  line is a ceiling (`config.effective_access`).
- **Quota is read for free** wherever a provider allows it; a run that costs quota needs
  `allow_spend`.
- **Prompts to agents are in English**, and ask them to answer in the user's language (quote the
  user's message so they can see it).
- **Keep user-facing strings plain**: say what happened and what to do next.
- **Setup questions: few, with the recommended answer as the default.** `configure` asks only what
  everyone has to decide (the setup, the subscriptions and their models, the test command). A new setting gets a
  good default and, if it must be asked at all, goes behind the "advanced" choice
  (`wizard.ask_details`). Choices go through `wizard.choose` / `wizard.confirm`, which show arrow-key
  menus in a terminal.

## Code style

- ruff enforces the rules in pyproject.toml (pyflakes, likely bugs, modern syntax, sorted imports),
  line length 120. Type hints on public functions; `from __future__ import annotations` at the top.
- Each module starts with a docstring that says what it is for; keep it true when you change the
  module.
- Prefer small dataclasses over dicts for state that crosses modules (`config.RoleConfig`,
  `run.RunResult`, `pair.TurnResult`).

## Security

- Never read, copy or send a provider's credentials or tokens. Start the official CLI and let it
  sign in; if a feature seems to need a token, it is the wrong design.
- Never build a shell command from strings: pass argument lists to the runner.
- Agents' output is untrusted text. Do not execute it, and do not let it change access levels.
- `full` access must stay something the user sets in the config or on the command line, never a
  default.

## Tests

- Tests never start a real provider CLI and never use the network. Providers take a `runner`
  (see `proc.py`); tests pass a fake one or a recorded stream from `tests/fixtures/`.
- Tests that touch files use `tempfile.TemporaryDirectory()`; nothing is written to the repo or
  to `$HOME`. Patch module-level paths (such as `status.QUOTA_CACHE`) instead.
- Capture stdout and stderr in tests that run commands, so the test output stays clean.
- A bug fix comes with a test that fails without it.

## Versions and releases

- The version is written in one place: `__version__` in `src/agent_hopper/__init__.py`
  (pyproject.toml reads it from there). `agent-hopper --version` prints it.
- Semantic versioning. While it is `0.x`: a change to the setup file or the commands is a new
  minor version (0.2.0); a fix only is a patch (0.1.1).
- Every user-visible change gets a line under `## Unreleased` in `CHANGELOG.md`.
- The setup file has its own `CONFIG_VERSION` (`config.py`). Raise it only when an old file can no
  longer be read; prefer reading old keys too. Say in the changelog how to update a file.
- To release: rename `## Unreleased` to `## X.Y.Z` (and add a new empty `## Unreleased`), set
  `__version__ = "X.Y.Z"`, commit, then `git tag vX.Y.Z && git push origin main vX.Y.Z`. The
  release workflow checks that the tag, `__version__` and the changelog agree, runs the tests and
  builds the prebuilt executables for Linux and macOS, and creates the GitHub release with them and
  their SHA256SUMS. Only release when the user asks. If no macOS arm64 runner was available, the
  release goes out without that build; add it from a Mac with
  `python3 packaging/local_release.py vX.Y.Z` (it builds the tagged commit in a clean worktree).

## Docs and commits

- `README.md` is in English and the only README.
- A new command or option goes into `README.md` and the CLI `--help` text.
- Commit messages: a short imperative subject line, then why the change was made.
- Never commit secrets, `.agent-hopper/` folders, or personal paths and names in examples or tests.
