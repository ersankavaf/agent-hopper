# agent-hopper

[![test](https://github.com/ersankavaf/agent-hopper/actions/workflows/test.yml/badge.svg)](https://github.com/ersankavaf/agent-hopper/actions/workflows/test.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)

[Türkçe](README.tr.md)

**Put the AI coding agents you already subscribe to on one team.** agent-hopper gives each of
your agents (Claude Code, Codex CLI, Qwen Code, ...) a role, runs them in parallel without them
seeing each other's work, and has them check each other before anything reaches you.

- **Assign agents to roles in one file.** Any provider, model and effort for any role, with
  fallbacks. Change the team by editing `agent-hopper.toml` or running `agent-hopper configure`.
- **Independent work, then a cross-check.** In a lead pair, two models from different providers
  research every request on their own, in parallel, then read and critique each other's proposal
  and agree on one answer, with the alternatives and where they still differ. One does the work;
  the other checks the result: outputs, test results, metrics.
- **Keeps going when a quota runs out.** When one subscription is nearly used up, its work moves
  to another agent with a handover note, and comes back when the quota does.
- **Your own CLIs, your own sign-ins.** Every agent is the provider's unmodified official CLI,
  signed in with your own account, so it uses your subscription and its usual interface.
  agent-hopper never touches your credentials.

```
you ──► lead pair ──► Claude Opus ─┐  propose on their own, in parallel
                    └► GPT Astra  ─┤  review each other's proposal
                                   └► one joint answer ──► Opus does the work ──► Astra checks the result
```

Two setups:

- **Lead pair** (recommended): you talk to the lead in its own CLI (such as Claude Code), and every
  message also goes to its partner from another provider.
- **Team:** a cheap receptionist sends each request to a lead, mid or simple agent, each with its
  own provider and model, optionally with a critic from another provider.

Providers: **Claude Code** (`claude`), **OpenAI Codex CLI** (`codex`), **Qwen Code** (`qwen`),
**Google Antigravity CLI** (`agy`), **Meta Muse Code** (`muse`), and more as
[plugins](docs/PLUGINS.md).

Status: early (0.x), used every day by its author. Tested on macOS; CI runs the tests on Ubuntu and
macOS.

## Quick start

You need at least one AI CLI installed and signed in (for a pair, two: such as Claude Code and
Codex CLI). agent-hopper uses their subscriptions; it never asks for a key.

```bash
# 1. install (Linux and macOS; no Python, uv or sudo needed)
curl -fsSL https://raw.githubusercontent.com/ersankavaf/agent-hopper/main/install.sh | sh

# 2. in your project folder, answer a few questions; this writes agent-hopper.toml
cd ~/my-project
agent-hopper configure

# 3. start
agent-hopper          # opens the lead's own CLI (such as Claude Code)
agent-hopper -c       # later: continue where you left off
```

The installer downloads the prebuilt agent-hopper for your machine from the latest release,
checks it against the release's checksums, and installs it for your user only
(`~/.local/share/agent-hopper`, with the command in `~/.local/bin`). It works with `curl` or
`wget`, whichever you have. Run the same line again to update; `agent-hopper --version` shows what
you have. To stay on one release: `curl -fsSL .../install.sh | AGENT_HOPPER_VERSION=0.2.0 sh`. To
remove it, delete those two paths. What changed in each release is in [CHANGELOG.md](CHANGELOG.md).

With Python 3.11+ you can also install it as a Python tool:
`uv tool install git+https://github.com/ersankavaf/agent-hopper` (or `pipx install ...`).

`agent-hopper configure` asks which setup you want (pair or team), which subscription and model
each member uses, how hard they think, and what they may do in your project. Its defaults come from
the providers installed on your machine, or from your existing `agent-hopper.toml`, which it keeps
as `agent-hopper.toml.bak` when you replace it. `agent-hopper config check` checks a file you
wrote by hand.

## Lead pair: two models think together

Give the lead a `partner` and it becomes two models ([examples/pair.toml](examples/pair.toml)):

```toml
[roles.lead]
provider = "claude"          # the chair: writes the joint answer and does the work
model = "opus"
effort = "high"
partner = { provider = "codex", model = "gpt-6.3-astra", effort = "high" }
# optional: who stands in when one of them runs out of quota, in order
# fallbacks = [{ provider = "antigravity", model = "gemini-helium-high" }]           # for the lead
# partner_fallbacks = [{ provider = "antigravity", model = "gemini-helium-high" }]   # for the partner
```

Without fallbacks, the member that still has quota carries on alone. `agent-hopper configure`
asks about both, and shows each subscription's quota while you choose.

### In the lead's own CLI (`agent-hopper`)

`agent-hopper` opens the lead's **own CLI** (Claude Code for Opus). You talk to Opus with Claude
Code's full interface, and the partner works in the background:

- **Your messages reach the partner too.** Claude Code's UserPromptSubmit hook gives each message
  to the partner before Opus sees it. The partner starts researching on its own right away, while
  Opus does its own research.
- **Opus talks to the partner through tools:**
  - `partner_proposal`: reads the partner's independent proposal.
  - `partner_discuss`: sends its own proposal and its critique of the partner's, and gets the reply.
  - `partner_check`: after the work, the partner checks the result itself (outputs, tests,
    metrics) and gives its own reading of it.
- **You get the joint answer:** the recommendation, the alternatives, and where they still differ.
  Opus does the work in Claude Code.
- **A message starting with `solo:`** stays with Opus alone. (Claude Code uses `/` for its own
  commands, so the prefix replaces `/solo`.)
- **Opus's answers are recorded** by Claude Code's Stop hook, so the partner later reads the
  messages it was not part of (such as `solo:` ones).
- **`agent-hopper -c`** opens the same conversation; both members continue their own sessions.
- **Quota:**
  - If the partner runs out, the tools say so and Opus carries on alone, unless the partner has
    fallbacks (`partner_fallbacks`): then the first one with quota stands in for it.
  - If Opus runs out, Claude Code stops. `agent-hopper -c` then opens the **partner's CLI**
    (Codex) as the lead, in the session it used as the partner, so it knows the whole discussion.
  - When Opus's quota is back, `agent-hopper -c` opens Opus again, with a summary of what happened
    meanwhile.
- **Codex runs with its own hooks too.** They are given for that session only, so Codex shows a
  warning that hook trust was skipped.

### In agent-hopper's own chat (`agent-hopper chat`)

The same pair works in agent-hopper's plain chat. Every message goes to both models at once:

1. **On their own first:** both research in parallel and write their own proposal, without
   changing files and without seeing each other's.
2. **Then they read each other's proposal,** say where it is better or wrong, and update their
   own position.
3. **Joint answer:** the chair writes the pair's answer: the recommended way, the alternatives, and
   both views where they still differ. If there is something for you to decide, they ask.
4. **The work:** done only if you asked for work (code, commands, tests, videos...), both agree and
   nothing is left for you to choose. The chair does it in the session where it discussed it and
   reports evidence: the commands it ran and their output, the files it made, the risky spots. The
   partner reviews the **result** in its own session: output files, videos, metrics and test
   results. It reads the code only where it matters.
5. **Both read the results:** each looks at the results itself (runs the tests, watches the video,
   computes the metrics) and writes what they show, what worked, what surprised, and what to do
   next. If there is something to discuss, they read each other's reading and the chair merges
   them; otherwise both readings are shown.

A chat message or a simple question needs no discussion: steps 2 and 3 are skipped and the chair
answers.

**Quota:** if one member runs out during the work, the other carries on alone. The screen says so,
the missing member is checked again on the next message, and when it is back it gets a summary of
the turns it missed. If the chair runs out while working, the partner takes the work over; then
nobody is left to review it, so the result is reported as "not reviewed".

**One model, lower cost: `/solo <message>`.** The message goes to the chair alone, in its own
session: no discussion, no check, no reading of results. The partner gets it as a summary with the
next normal message.

`/details` shows the last message's whole discussion. Everything is also written to
`.agent-hopper/logs/*-pair-*.log`. `/clear` starts new sessions for both; `agent-hopper chat -c`
continues. `agent-hopper run --role lead "..."` runs the same process once.

## The team setup

[examples/team.toml](examples/team.toml): a cheap Claude receptionist, GPT Astra as the lead
(staff engineer and researcher), Claude Opus as mid (developer), cheap Claude for simple jobs
(such as ffmpeg; only this role has `access = "full"`), with fallbacks for each role and an Opus
critic for the lead.

In the project folder, `agent-hopper` opens the receptionist's **own CLI** (Claude Code, Codex or
Qwen Code) with two additions: an instruction that it is the receptionist and does not do the work
itself, and an MCP server that gives it the team as tools, `dispatch(role, task, continue)` and
`quota()`.

```
$ agent-hopper
» receptionist: claude haiku effort=low in Claude Code; team tools: dispatch, quota
> shrink test.mp4 to 320x180 and save it as small.mp4
  ⏺ agent_hopper - dispatch (role: "simple", task: "Resize the video file test.mp4 ...")
  I shrank test.mp4 to 320x180 and saved it as small.mp4. ...
```

- The receptionist answers chat itself. For work it writes the full task and `dispatch`es it to the
  right role; a follow-up (`continue: true`) continues the same agent's session.
- Progress goes through MCP progress notifications and into `.agent-hopper/logs/`
  (`tail -f` to watch).
- The receptionist never changes files itself: Claude has `Edit/Write/Bash` off, Codex a read-only
  sandbox.
- If the receptionist's provider can't host this (Antigravity, Muse), or there is no receptionist,
  agent-hopper's own chat opens; `agent-hopper chat` always opens it.

## Commands

```bash
agent-hopper configure          # set up this folder by answering questions (also: init)
agent-hopper configure --defaults  # no questions: recommended settings
agent-hopper config show        # summary of the setup
agent-hopper config check       # check the setup (models, effort, thresholds)
agent-hopper run "task"         # the receptionist picks the role; quota handover included
agent-hopper run --role lead "task"                                # skip the receptionist
agent-hopper run --no-review "task"                                # skip the critic
agent-hopper run --from-handoff .agent-hopper/handoffs/<file>.md   # continue handed-over work
agent-hopper run --no-handover "task"                              # primary agent only
agent-hopper run --role simple --access read-only "task"
agent-hopper run --provider codex --model gpt-6-luna "task"
agent-hopper run --resume <session_id> "continue"
agent-hopper providers          # installed plugins
agent-hopper quota              # quota per provider, stays open and updates (Ctrl-C to quit)
agent-hopper quota --once       # print once and exit
agent-hopper quota codex --json # machine-readable, once
```

```
PROVIDER  WINDOW      USED              RESETS
claude    5h session  9%    #.........  12:20 (in 4h 01m)
          weekly      41%   ####......  Dec 13 16:00 (in 1d 7h)
codex     5h          100%  ##########  12:01 (in 3h 42m)         BLOCKED
          weekly      16%   ##........  Dec 19 07:01 (in 6d 22h)
```

Reading quota is free (no model call). `--allow-spend` allows a tiny model call when the free way
does not work.

## Fallbacks: who takes over when quota runs out

A role can list any number of fallbacks; the first one whose provider still has quota gets the
work.

```toml
[roles.lead]
provider = "codex"
model = "gpt-6.3-astra"
fallbacks = [
  { provider = "claude", model = "opus", effort = "high" },
  { provider = "antigravity", model = "gemini-4-hydrogen-xhigh" },
]
```

- **Quota used up:** each new job checks the primary first and goes to the next fallback if it is
  out.
- **Quota back:** the next job starts on the primary again. A job already running on a fallback
  finishes there.
- **Quota runs out mid-job:** the agent is stopped, asked to write a handover note, and the work
  moves to the fallback with the note.
- **Follow-ups** continue the session of whichever agent did the work last; if it can't run, the
  new agent is told who did the work before and to check the files first.

## Continue where you left off: `agent-hopper -c`

Close agent-hopper and later run `agent-hopper -c` in the same folder: the conversation, each
role's last agent session and any jobs that were cut off come back. Agents that were cut off
continue in their own session and are told to check what was done and finish. State lives in the
project's `.agent-hopper/` folder (keep it out of git).

## Live status line

When agent-hopper opens Claude Code or Codex, that CLI's own status line shows the team, every
provider's quota (green, yellow, red) and the running jobs with their last step. It is given for
that session only; your settings files are not changed. `agent-hopper --no-status` turns it off.

```
🐇 agent-hopper  💁 haiku  🧠 gpt-6.3-astra  👷 opus  ⚡ haiku
📊  claude 5h 39% wk 56%  codex 5h 13% wk 18%  agy wk 19%
⏳ 🧠 lead · codex gpt-6.3-astra (high) · 3m12s · 🤝 delegate → simple: Make clip.mp4…
```

`NO_COLOR=1` turns colors off, `FORCE_COLOR=1` keeps them in a pipe, `AGENT_HOPPER_ASCII=1` uses
plain ASCII instead of emoji.

## Terms of use

agent-hopper runs each provider's official, unmodified CLI on your own machine, signed in with your
own account, the way you would run it yourself. It does not read, store or share sign-ins or
tokens, and it is not a proxy or an API: it cannot serve other people from your subscription.

Your provider's terms still apply to how you use it, including usage limits that assume ordinary,
individual use, and rules on automated use. Read them for the plans you use, for example
[Claude Code's legal and compliance page](https://code.claude.com/docs/en/legal-and-compliance) and
[OpenAI's terms of use](https://openai.com/policies/row-terms-of-use/). agent-hopper is an
independent project, not made or endorsed by any of the providers.

## Safety

See also [SECURITY.md](SECURITY.md). Agents run with the access you give them (`read-only`, `workspace-write` or `full`). With `full`,
Claude Code runs with `--dangerously-skip-permissions` and Codex outside its sandbox: they may run
any command on your machine without asking. Use it only in projects where that is what you want.

## Development

```bash
git clone https://github.com/ersankavaf/agent-hopper && cd agent-hopper
PYTHONPATH=src python3 -m unittest discover -s tests -t .   # tests (no network, no model calls)
uvx ruff check src tests                                     # lint
uv tool install -e .                                         # use your checkout as `agent-hopper`
```

See [CONTRIBUTING.md](CONTRIBUTING.md) to contribute, [AGENTS.md](AGENTS.md) for how the code is organised, [docs/PLUGINS.md](docs/PLUGINS.md) to
add a provider, and [docs/DESIGN.md](docs/DESIGN.md) for design and research notes (in Turkish).

## License

[MIT](LICENSE)
