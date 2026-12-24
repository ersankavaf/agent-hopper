# Changelog

What changed in each release. The version follows [semantic versioning](https://semver.org/):
while it starts with `0.`, a new minor version (0.2.0) may change the setup file or the commands;
a new patch version (0.1.1) only fixes things.

The setup file (`agent-hopper.toml`) has its own `version`. It changes only when an old file can
no longer be read, and the release notes say how to update it.

## Unreleased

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
