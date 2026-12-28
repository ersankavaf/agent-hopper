# Security policy

## Reporting a vulnerability

Please report security problems privately, through
[GitHub's private vulnerability reporting](https://github.com/ersankavaf/agent-hopper/security/advisories/new),
not in a public issue. Include what you ran, what happened, and what an attacker could do with it.
The maintainer will reply as soon as possible.

Only the latest release gets security fixes.

## What agent-hopper can do on your machine

agent-hopper starts the official CLIs of your AI providers (Claude Code, Codex CLI, ...) and gives
them the access level you choose in `agent-hopper.toml`:

- `read-only`: the agents may read files but not change them.
- `workspace-write`: they may change files in the project folder.
- `full`: they may run any command without asking. Claude Code runs with
  `--dangerously-skip-permissions` and Codex outside its sandbox.

Treat `full` like giving a person a shell on your machine. Text that an agent reads (web pages,
files, issues) can try to steer it, so use `full` only in projects where that risk is acceptable.

`checks` in a role are commands you write in `agent-hopper.toml`, and agent-hopper runs them itself
after the role's work, with your rights and outside the agents' sandbox. They run your project's
code, including what an agent has just written: with `checks`, a `workspace-write` role can get code
run that its sandbox would have held back. Leave them out where that matters. A setup file from
somebody else can name any command, so read it before you start agent-hopper in their project.

agent-hopper itself never reads, stores or sends your provider sign-ins or tokens; each CLI keeps
its own. It changes no settings of those CLIs: hooks, MCP servers and permissions are given on the
command line for one session.
