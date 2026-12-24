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

Both sit on the same base: providers, headless runs, quota and handover.

## Commands

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -t .   # all tests, ~15 s
PYTHONPATH=src python3 -m unittest tests.test_pair          # one module
uvx ruff check src tests                                     # lint (rules in pyproject.toml)
uvx ruff check src tests --fix                               # safe autofixes
PYTHONPATH=src python3 -m agent_hopper --help                # run from the checkout
```

Run the tests and ruff before you report work as done. Both must pass.

## Layout

```
src/agent_hopper/
  cli.py            argparse entry point; every subcommand is a cmd_* function
  config.py         agent-hopper.toml: parse, validate, render (render round-trips through parse)
  wizard.py         `agent-hopper configure`: the setup questions
  providers/base.py the provider plugin contract; providers/*.py implement it
  registry.py       finds providers through the `agent_hopper.providers` entry point group
  run.py            provider-neutral request, events and result of one headless run
  quota.py          provider-neutral quota windows
  handover.py       stops a run when quota runs low and hands the work to a fallback
  orchestrator.py   runs one configured role (handover + optional critic)
  review.py         actor-critic loop
  pair.py           the lead pair: propose, review, agree, implement, read results
  front.py          the pair inside the lead's own CLI: hooks + the `mcp-pair` MCP server
  reception.py      the receptionist inside its own CLI (`mcp-receptionist`)
  delegate.py       the lead's `mcp-delegate` server for subtasks
  mcpserver.py      minimal stdio JSON-RPC MCP server shared by the three servers above
  chat.py           agent-hopper's own plain chat (`agent-hopper chat`)
  sessions.py       what is remembered between sessions, per project (.agent-hopper/)
  status.py, live.py, display.py   status line, live views, everything printed to a terminal
tests/              unittest; one test_*.py per module; fixtures/ holds recorded CLI output
docs/DESIGN.md      design and research notes (Turkish); docs/PLUGINS.md: writing a provider
examples/           pair.toml and team.toml
```

## Rules

- **Standard library only.** `dependencies = []` in pyproject.toml is deliberate: the tool must
  install anywhere with `uv tool install`. Ask before adding a dependency.
- **Python 3.11+** (tomllib). CI runs the tests on Ubuntu and macOS.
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
- **Per-project state lives in `.agent-hopper/`** in the user's project (sessions, logs, jobs,
  pair state). State that several processes write (`sessions.py`, `pair.py`) is locked with `fcntl`.
- **Access levels** are `read-only`, `workspace-write`, `full` (`config.ACCESS_LEVELS`). Discussion
  steps run read-only; only the role's own `access` may raise that, and `--access` on the command
  line is a ceiling (`config.effective_access`).
- **Quota is read for free** wherever a provider allows it; a run that costs quota needs
  `allow_spend`.
- **Prompts to agents are in English**, and ask them to answer in the user's language (quote the
  user's message so they can see it).
- **Keep user-facing strings plain**: say what happened and what to do next.

## Tests

- Tests never start a real provider CLI and never use the network. Providers take a `runner`
  (see `proc.py`); tests pass a fake one or a recorded stream from `tests/fixtures/`.
- Tests that touch files use `tempfile.TemporaryDirectory()`; nothing is written to the repo or
  to `$HOME`. Patch module-level paths (such as `status.QUOTA_CACHE`) instead.
- Capture stdout and stderr in tests that run commands, so the test output stays clean.
- A bug fix comes with a test that fails without it.

## Docs and commits

- `README.md` (English) and `README.tr.md` (Turkish) say the same thing: change both.
- A new command or option goes into both READMEs and the CLI `--help` text.
- Commit messages: a short imperative subject line, then why the change was made.
- Never commit secrets, `.agent-hopper/` folders, or personal paths and names in examples or tests.
