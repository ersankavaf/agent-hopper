# Changelog

What changed in each release. The version follows [semantic versioning](https://semver.org/):
while it starts with `0.`, a new minor version (0.2.0) may change the setup file or the commands;
a new patch version (0.1.1) only fixes things.

The setup file (`agent-hopper.toml`) has its own `version`. It changes only when an old file can
no longer be read, and the release notes say how to update it.

## Unreleased

- `partner_when = "auto"` on a role with a partner: you write your message as usual and the role
  decides whether to work alone, have its partner check the result, or think it through together.
  `pair: ...` (or `/pair` in the chat) sends a message to both all the same, `solo: ...` to one.
  The default, `"always"`, works as before. `agent-hopper configure` asks for it.
- `checks = ["pytest", ...]` on a role: agent-hopper runs these commands itself after the work. A
  failing one goes back to the agent once, and the critic or partner reads the output. In the
  lead's own CLI they run when a message changed files in a git project.
- Handovers: the next agent now always gets what agent-hopper recorded (last commit, git status and
  diff summary, files, last commands and the last test with its result). Until now it got them only
  when the previous agent could not write a note. Notes also say what was tried and failed, and what you ruled out.
- When the partner's CLI takes over the lead's, it is told the git state and which message was cut off.
- A critic that asks for changes without naming any no longer counts as an approval: the result
  says the work was not verified.
- The partner checks finished work in a new session, so that it does not defend a plan it helped
  to make. Reviewers say how to see each problem, and the agent that did the work may answer one
  with evidence instead of following it.
- `agent-hopper stats` shows what a partner or critic changed about the work in a project: how often
  it approved, asked for changes, and whether files and your `checks` changed afterwards, plus the
  tokens it used. It is recorded as you work, from now on, and runs no model.
- Long command output in logs and notes keeps its end, where the result is, and not only its start.

## 0.3.0

- Build your own team: roles can have any name and say what they are for (`does`); any role but
  the receptionist can be a pair (`partner`), and a pair works as a pair wherever its work comes
  from; `delegates_to` says who a role may hand subtasks to, and subtasks can delegate on;
  `[team] front` picks the role you talk to. `agent-hopper configure` has a "Your own team" setup,
  and `examples/custom.toml` shows one. Existing setup files work as before:
  `lead` still delegates to `mid` and `simple` unless it says otherwise.
- `agent-hopper` opens the CLI of the role you talk to even when it has no partner, with its
  delegate tool; `agent-hopper run --role` takes any role of the setup.
- `config show` says what each role does, who it hands work to, and which one you talk to.
- Two icons that GNOME Terminal (Ubuntu's default) draws narrower than other terminals are
  replaced, so text after them no longer overlaps there; a test keeps new icons safe.

## 0.2.0

- A lead pair's partner can have fallbacks too: `partner_fallbacks` in `[roles.lead]`.
- `agent-hopper configure` shows each subscription's quota, or why it cannot be used, next to
  it; asks who stands in for the lead and the partner (other subscriptions first); lets each
  team role's fallbacks be chosen; and lists Claude models by their full names too.
- When the chair can only fall back to a CLI that cannot be the lead's own (such as Antigravity),
  `agent-hopper` opens the partner's CLI instead of the plain chat.

## 0.1.0

First public release.

- Lead pair: two models from different providers think every request through together, check
  each other, and one does the work while the other checks the result. Works in the lead's own CLI
  (`agent-hopper`) and in agent-hopper's own chat (`agent-hopper chat`), with `solo:` / `/solo`
  for one model only.
- Team: a receptionist routes work to lead, mid and simple roles, with optional critics.
- Quota handover to fallbacks, `agent-hopper -c` to continue, a live status line.
- `agent-hopper configure`: guided setup.
- Prebuilt for Linux and macOS (x86_64 and arm64), installed with one line by `install.sh`; no
  Python needed.
- Providers: Claude Code, Codex CLI, Qwen Code, Antigravity CLI, Muse Code, and a plugin
  interface for more.
