# Changelog

What changed in each release. The version follows [semantic versioning](https://semver.org/):
while it starts with `0.`, a new minor version (0.2.0) may change the setup file or the commands;
a new patch version (0.1.1) only fixes things.

The setup file (`agent-hopper.toml`) has its own `version`. It changes only when an old file can
no longer be read, and the release notes say how to update it.

## Unreleased

## 0.4.8

- Fix: `agent-hopper stats` counted a Codex partner's tokens many times over. A resumed Codex
  session reports its totals so far, not the step's own, and each step's total was added up.
  agent-hopper now counts the difference to the last total it saw for that session.
- When you add a line while the lead and its partner are still working on your message, the
  partner's research is no longer thrown away: the lead gets it, with your new line and a note that
  the partner has not seen it, instead of being told to start the partner again.
- `agent-hopper doctor` says when the folder is not a git repository: agent-hopper then cannot see
  what the agents changed, so it never runs your checks, and reviewers get no diff. Starting
  agent-hopper with checks in such a folder says so too. In a new project with little code it no
  longer asks for AGENTS.md, REVIEW.md and checks: they come with the code.

## 0.4.7

- Fix: a subagent's report or a background task's notice (which Claude Code puts in the
  conversation as if you typed it) no longer starts a new turn of the pair. It made the partner's
  research on your message look stale, so the lead started the partner again, on the report
  itself, and it reset what the checks compare the work with. Such notices now stay in the turn
  under way.

## 0.4.6

- `agent-hopper --help` (and the new `agent-hopper help`) lists the commands by what you want to
  do, in color: starting and naming sessions (`--session NAME`, `-c`, `sessions`) come first, with
  `solo:` and `pair:` for use in a session. `agent-hopper help <command>` shows that command's
  options.

## 0.4.5

- `configure` lets you pick the model and how hard it thinks for every agent again, from the list;
  it no longer picks them for you.
- The question after the basics is now a choice of "continue" (the suggested settings for the
  rest) or "advanced" (fallbacks, access, review rounds, step limit), not a long yes/no question.
- The install script says what it did with color and icons: the version installed (and the one it
  replaced), the checksum check, the AI CLIs it found, and the commands to run next.

## 0.4.4

- `configure` asks with menus you move through with the arrow keys (or j/k, or a number), in color;
  Enter takes the selected one. Without a terminal it still reads numbers.
- `configure` asks only what it needs: the setup, the two subscriptions and the test command. The
  rest (models, effort, fallbacks, access, review rounds, step limit) gets the suggested settings,
  or the ones in your file, unless you say yes to setting the details yourself.
- The suggested choice is the default everywhere: "should the lead decide when to bring in its
  partner?" now starts on `auto` (the recommended one), not `always`.
- When Claude Code or Codex is not installed, `configure` offers to install it (Claude Code's own
  installer, or npm; Codex with Homebrew or npm), after showing the command.
- AGENTS.md and REVIEW.md: a new, empty project is no longer offered a REVIEW.md draft. The lead
  writes AGENTS.md and REVIEW.md once there is working code and keeps them true as the project
  changes; in a project with code but without them, it offers to write them, once.

## 0.4.3

- Several sessions with a pair in one project. A new `agent-hopper` starts a new session and no
  longer wipes the one before it (it did: a second window reset the first one's pair). `-c` opens
  the only session, or lets you pick one; `--session NAME` opens one by name; `agent-hopper
  sessions` lists them, and `sessions forget NAME` drops one. Your existing conversation is the
  session "main". agent-hopper warns when another session is open in the same project, since both
  work on the same files.
- The setup questions say plainly what they ask, what the answer is for and how to answer it
  (test commands, the step limit, access, review rules, the partner).
- `doctor` and `configure` suggest test commands that fit the project: `uv run` in a uv project,
  and pytest for plain `def test_...` functions, which unittest would not run at all.

## 0.4.2

- `acceptance = "tests/acceptance"` on a role: tests you wrote first, which agents must make pass
  and may not change. Claude Code is refused edits there (also in its own CLI), every agent is told
  they are yours, and a change to them counts as a failing check that goes back to the agent.
- Long jobs: agents with `auto` or `full` access start long work (training, long evaluations,
  cluster jobs) detached and register it with `agent-hopper jobs add`, instead of waiting in their
  turn. `agent-hopper jobs` lists them, the next message in the lead's own CLI is told which ended,
  and `agent-hopper jobs wait [name] --review` waits and then has the role you talk to read the
  results. agent-hopper tells that a job ended from its process and its result file only.

## 0.4.1

- `agent-hopper configure` suggests what Claude Code and Codex now advise: `access = "auto"` where a
  role uses Claude Code (Codex keeps `workspace-write`), a turn limit of 200 for unattended Claude
  Code runs (`max_turns`), and it marks `partner_when = "auto"` as recommended; the default stays
  `"always"`. What an existing setup file says is kept.

## 0.4.0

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
- Done means something: every plan the pair agrees on ends with *Done when*, the checks that will
  show it works, and whoever does the work runs them and reports their output, calling what it
  could not check "not verified". The agreed plan is kept in `.agent-hopper/pair/plans/`, so work
  that is handed over starts from it.
- In the lead's own CLI, failing `checks` send the lead back to work up to three times per message
  (was once), and then you are told.
- Reviewers (partner and critic) get the project's review standard, `REVIEW.md`, and what changed
  according to git, with the diff, which a read-only reviewer cannot run itself. They are asked for
  `file:line` evidence, to name a mistake that repeats, and for five minor points at most.
- No `REVIEW.md`? `agent-hopper configure` and the first `agent-hopper` in a project with reviewers
  offer to draft one from the project's own files, once. `agent-hopper review-guide` drafts one any
  time (`--write` saves it). No model is run for it.
- `[safety]`: every Claude Code session agent-hopper starts refuses force pushes, `git reset --hard`,
  `git clean`, merges and reading `.env`, SSH and cloud keys and the CLIs' own sign-ins, whatever
  its permission mode. `deny = [...]` adds rules of your own, `guard = false` turns them off. A
  refused action is reported.
- `access = "auto"`: Claude Code's auto mode, between `workspace-write` and `full`.
- `max_turns` and `sandbox = true` on a role: a turn limit for headless Claude Code runs, and Claude
  Code's OS-level sandbox for shell commands.
- `isolation = "worktree"` on a role: its subtasks work in a git worktree of their own, up to
  `[safety] max_parallel` (3) at once, and their changes are applied back as a patch; one that no
  longer applies is kept on a branch. `.worktreeinclude` names ignored files they need.
- Subtasks in the project folder itself now really run one at a time, also when they are asked for
  at once.
- After two fixes that did not satisfy the reviewer, the next one starts in a new session, told
  what was tried.
- `agent-hopper doctor` checks how a project is set up for agents: AGENTS.md (and whether CLAUDE.md
  imports it), test commands, `checks`, `REVIEW.md`, worktrees and safety, and says what to fix.
- `agent-hopper stats --lessons` lists what reviewers keep finding, to turn into tests, lint rules
  or `REVIEW.md` lines.
- Getting `checks` in place: `configure` asks for them in every setup, "Your own team" included,
  with the commands the project's files suggest; the first `agent-hopper` in a project whose main
  role has none asks once. Agents suggest the quick checks they keep running ("Suggested check:"),
  and agent-hopper shows them; only you add them, with `agent-hopper checks add "..."`, which keeps
  the setup file's comments (and a `.bak`).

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
