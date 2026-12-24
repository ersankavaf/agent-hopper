# agent-hopper

[Türkçe](README.tr.md)

Use the AI subscriptions you already pay for (Claude, ChatGPT/Codex, ...) together, as one
multi-agent team, without API keys. Each agent runs in its provider's own official CLI with your
own sign-in.

- **Lead pair:** you talk to one lead, and every message goes to two strong models at once
  (for example Claude Opus and GPT Astra). Both think it through on their own, check each other's
  proposal, and agree on an answer. One of them does the work and the other checks the result.
- **Team:** a cheap receptionist sends each request to the right level: lead, mid or simple.
  Each level has its own provider, model and effort, and optionally a critic from another provider.
- **Quota handover:** when one subscription's quota is about to run out, the work moves to another
  one together with its context.
- **Provider plugins:** a new service is added without touching agent-hopper.

Supported providers: **Claude Code** (`claude`), **OpenAI Codex CLI** (`codex`), **Qwen Code**
(`qwen`), **Google Antigravity CLI** (`agy`), **Meta Muse Code** (`muse`).

Status: early, used daily by its author. Tested on macOS; CI also runs the tests on Ubuntu.

## Quick start

You need Python 3.11+ and at least one provider CLI, installed and signed in (for a pair, two:
such as Claude Code and Codex). agent-hopper uses their subscriptions; it never asks for a key.

```bash
# 1. install (uv: https://docs.astral.sh/uv/ ; it fetches a suitable Python if needed)
uv tool install git+https://github.com/<owner>/agent-hopper

# 2. in your project folder, answer a few questions; this writes agent-hopper.toml
cd ~/my-project
agent-hopper configure

# 3. start
agent-hopper          # opens the lead's own CLI (such as Claude Code)
agent-hopper -c       # later: continue where you left off
```

Update with `uv tool upgrade agent-hopper`; `agent-hopper --version` shows which version you
have. To stay on one release, install its tag: `uv tool install git+https://github.com/<owner>/agent-hopper@v0.1.0`.
What changed in each release is in [CHANGELOG.md](CHANGELOG.md). `pipx install git+https://...`
works too.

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
```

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
  - If the partner runs out, the tools say so and Opus carries on alone.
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

## Safety

Agents run with the access you give them (`read-only`, `workspace-write` or `full`). With `full`,
Claude Code runs with `--dangerously-skip-permissions` and Codex outside its sandbox: they may run
any command on your machine without asking. Use it only in projects where that is what you want.

## Development

```bash
git clone https://github.com/<owner>/agent-hopper && cd agent-hopper
PYTHONPATH=src python3 -m unittest discover -s tests -t .   # tests (no network, no model calls)
uvx ruff check src tests                                     # lint
uv tool install -e .                                         # use your checkout as `agent-hopper`
```

See [AGENTS.md](AGENTS.md) for how the code is organised, [docs/PLUGINS.md](docs/PLUGINS.md) to
add a provider, and [docs/DESIGN.md](docs/DESIGN.md) for design and research notes (in Turkish).

## License

[MIT](LICENSE)
