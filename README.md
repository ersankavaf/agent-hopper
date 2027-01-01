<div align="center">

# 🐇 agent-hopper

**The AI subscriptions you already pay for, working as one team. Best practices built in.**

Claude Code, Codex CLI, Qwen Code, Antigravity CLI and Muse Code each take a role,<br>
think on their own in parallel and check each other's work before anything reaches you.<br>
Plans end with a check, reviews follow your standard, and what cannot be undone is refused.

[![test](https://github.com/ersankavaf/agent-hopper/actions/workflows/test.yml/badge.svg)](https://github.com/ersankavaf/agent-hopper/actions/workflows/test.yml)
[![release](https://img.shields.io/github/v/release/ersankavaf/agent-hopper?color=blue)](https://github.com/ersankavaf/agent-hopper/releases/latest)
![platforms](https://img.shields.io/badge/platform-Linux%20%7C%20macOS-lightgrey)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

</div>

## ⚡ Install

Linux or macOS. No Python, no `sudo`, no API keys.

```bash
curl -fsSL https://raw.githubusercontent.com/ersankavaf/agent-hopper/main/install.sh | sh
```

Then, in your project folder, pick your team: the subscriptions and models, from lists you move
through with the arrow keys (Enter takes the suggestion). It offers to install Claude Code or Codex
if one is missing. The advanced settings (fallbacks, access, limits) keep the suggested values
unless you choose to set them:

```bash
cd path/to/your/project
agent-hopper configure
```

And start talking to it:

```bash
agent-hopper
```

### 🔄 Update

Run the install line again. It replaces agent-hopper with the latest release and keeps your
settings (`agent-hopper.toml`) and sessions:

```bash
curl -fsSL https://raw.githubusercontent.com/ersankavaf/agent-hopper/main/install.sh | sh
```

`agent-hopper --version` shows the version you have; [CHANGELOG.md](CHANGELOG.md) says what changed.

<details>
<summary><b>No AI CLI yet?</b> Install Claude Code and Codex CLI first</summary>

agent-hopper drives the official CLIs, signed in with **your own** accounts and plans.

```bash
curl -fsSL https://claude.ai/install.sh | bash
```

```bash
curl -fsSL https://chatgpt.com/codex/install.sh | sh
```

Then run `claude` and `codex` once each and sign in. On a fresh Ubuntu, `sudo apt install -y curl`
first. Instructions from [Claude Code](https://code.claude.com/docs/en/setup) and
[Codex CLI](https://github.com/openai/codex).

</details>

<details>
<summary><b>More ways to install</b>: wget, one fixed version, uv or pipx, remove</summary>

No `curl`? The same with `wget`:

```bash
wget -qO- https://raw.githubusercontent.com/ersankavaf/agent-hopper/main/install.sh | sh
```

Stay on one release:

```bash
curl -fsSL https://raw.githubusercontent.com/ersankavaf/agent-hopper/main/install.sh | AGENT_HOPPER_VERSION=0.3.0 sh
```

With Python 3.11+, as a Python tool:

```bash
uv tool install git+https://github.com/ersankavaf/agent-hopper
```

- **Update** an install made with uv: `uv tool upgrade agent-hopper` (with pipx:
  `pipx upgrade agent-hopper`).
- **What it installs:** the prebuilt agent-hopper for your machine (it brings its own Python),
  checked against the release's SHA256SUMS, in `~/.local/share/agent-hopper`, with the command in
  `~/.local/bin`.
- **Remove:** delete those two paths.

</details>

## 🤝 How it works

You talk to one **lead**. Behind it are two models from different companies:

```mermaid
flowchart TB
    you(["🧑 You: one message"])
    you --> opus["🧠 Claude Opus · the lead<br/>researches on its own"]
    you --> astra["🤝 GPT Astra · the partner<br/>researches on its own"]
    opus --> review{{"🔍 each reads and critiques<br/>the other's proposal"}}
    astra --> review
    review --> answer(["💬 one joint answer, with the alternatives"])
    answer --> work["🛠️ Opus does the work"]
    work --> check["✅ Astra checks the result: tests, outputs, metrics"]
```

1. **Independent first:** both research your request on their own, in parallel, without seeing
   each other.
2. **Cross-check:** each reads and critiques the other's proposal.
3. **One answer:** you get what they recommend, the alternatives, and where they still disagree.
4. **Work, then verification:** one does the work, the other checks the actual result.

## ✨ Why agent-hopper

- 📐 **Best practices, built in.** How coding agents work best is the default here, for every agent
  you run, not homework: see [Work you can check](#-work-you-can-check).
- 🎭 **Any agent, any role.** Name your own roles, pick the provider, model and effort for each, and
  say who hands work to whom, in one file, or let `configure` ask you.
- 🔀 **Two opinions, not one.** Models from different companies make different mistakes, so they
  catch each other's.
- 🔋 **Never stuck on a quota.** When one subscription runs low, the work moves on with its context,
  and comes back later.
- 🔐 **Your CLIs, your sign-ins.** Each agent is the provider's own unmodified CLI; agent-hopper
  never touches your credentials.

## 🧱 Build your own team

The lead pair is one setup. You can also design the whole team: as many roles as you like, with
names of your own, each done by one agent or by a pair, handing work to each other.

```toml
[team]
front = "architect"                  # the role you talk to

[roles.architect]
does = "designs the solution, splits the work, reviews results"
provider = "claude"
model = "opus"
partner = { provider = "codex", model = "gpt-6.3-astra" }   # this role is a pair
delegates_to = ["coder", "video"]                           # it may hand subtasks to these

[roles.coder]
does = "writes and fixes code, with tests"
provider = "codex"
model = "gpt-6.3-astra"
partner = { provider = "claude", model = "opus" }           # a pair too, the other way round

[roles.video]
does = "ffmpeg and other video jobs"
provider = "claude"
model = "haiku"
access = "full"                                             # may run commands
```

- **`does`** says what a role is for; the receptionist and the roles that delegate pick by it.
- **`partner`** turns any role into a pair, wherever its work comes from: you, the receptionist,
  or another role that delegates to it.
- **`delegates_to`** lists who a role may hand subtasks to. Circles are refused by
  `agent-hopper config check`.
- **`front`** is who you talk to: any role, or `receptionist` for a cheap agent that sends each
  request to the role that fits.

`agent-hopper configure` builds such a team with you, question by question ("Your own team"). The
full example is [examples/custom.toml](examples/custom.toml).

## ✅ Work you can check

Coding agents do their best work when the rules live in the setup, not the prompt: a goal and a
check, a fresh reviewer and a written standard, a refusal for what cannot be undone, parallel work
kept apart. agent-hopper applies this by default to every agent it starts, Claude Code, Codex,
Qwen Code, Antigravity and Muse Code alike, so you do not set it up in each CLI yourself. (Where it
comes from: the agent makers' own guides, such as
[Claude Code's](https://code.claude.com/docs/en/best-practices),
[its update](https://claude.dev/blog/rethinking-claude-code-best-practices/) and
[Codex's](https://learn.chatgpt.com/guides/best-practices).)


- 🎯 **Done means something.** Every plan ends with *Done when*: the tests, commands and files that
  will show it works. Whoever does the work runs them and reports their output; what it could not
  check, it calls "not verified".
- 🧪 **Your tests have the last word.** With `checks = ["pytest"]`, agent-hopper runs them itself
  after the work and sends failures back, up to three times per message, before you are told. No
  checks yet? `configure` and the first `agent-hopper` ask once, with the commands your project
  suggests, and agents suggest the quick checks they keep running. Only you add them:
  `agent-hopper checks add "python3 -m pytest -q"`.
- 🔒 **Acceptance tests the agents cannot bend.** Write them first, name them with
  `acceptance = "tests/acceptance"`, and agents may only make them pass: Claude Code is refused any
  edit there, and every agent's work that changes them anyway is sent back.
- ⏳ **Long jobs that outlast a turn.** A 30-minute validation or a two-day training run is started
  detached and registered with `agent-hopper jobs add`; the next message tells the agents it ended,
  and `agent-hopper jobs wait --review` has them read the results as soon as it does.
- 🔍 **Reviews by your standard.** Reviewers get the diff from git and your `REVIEW.md`: evidence
  with `file:line`, no style nits.
- 📝 **Notes for agents that grow with the project.** A new, empty project is not asked for an
  `AGENTS.md` or `REVIEW.md`: the lead writes them once there is working code, and keeps them true
  as the project changes. A project with code but without them gets the lead's offer to write them
  from the code, once.
- 🛡️ **What cannot be undone is refused.** Force pushes, `reset --hard`, `git clean`, merges and
  reading `.env` or your CLIs' sign-ins are denied in every Claude Code session, even with full
  access; the other CLIs keep to their own sandbox.
- 🌳 **Parallel without stepping on each other.** Subtasks of a role with `isolation = "worktree"`
  each work in a git worktree of their own, and their changes come back as a patch.
- 🩺 **`agent-hopper doctor`** looks at your AGENTS.md, CLAUDE.md, checks and review standard, and
  says what to fix.
- ⚙️ **Sensible defaults in `configure`.** Claude Code roles get `access = "auto"` (its own default:
  each risky command is checked first) and a turn limit for unattended runs; Codex keeps its
  default sandbox; `partner_when = "auto"`, so the second model thinks along on complex work rather
  than on every message. The recommended choice is always the one already selected, and your
  existing settings are kept.

## 🧩 Works with

| CLI | As the lead you talk to | As partner, fallback or team member |
| --- | :---: | :---: |
| **Claude Code** (`claude`) | ✅ | ✅ |
| **OpenAI Codex CLI** (`codex`) | ✅ | ✅ |
| **Qwen Code** (`qwen`) | in agent-hopper's chat | ✅ |
| **Google Antigravity CLI** (`agy`) | in agent-hopper's chat | ✅ |
| **Meta Muse Code** (`muse`) | in agent-hopper's chat | ✅ |

More can be added as [plugins](docs/PLUGINS.md).

## 💬 Everyday use

| Type | What happens |
| --- | --- |
| `agent-hopper` | Opens the CLI of the role you talk to (such as Claude Code). With a pair, every message also goes to the partner. |
| `solo: ...` | This message stays with the lead alone: faster and cheaper. |
| `pair: ...` | This message goes to both, also when the lead normally decides (`partner_when = "auto"`). |
| `agent-hopper -c` | Continue where you left off, with both members' sessions. With several sessions in the project, you pick one. |
| `agent-hopper --session training` | Open (or start) a named session; several can run side by side. `agent-hopper sessions` lists them. |
| `agent-hopper configure` | Change the team. Shows each subscription's quota while you choose. |
| `agent-hopper quota` | Live quota of every subscription. |
| `agent-hopper stats` | What your partner or critic changed about the work in this project. |
| `agent-hopper stats --lessons` | What reviewers keep finding, to turn into tests or `REVIEW.md` lines. |
| `agent-hopper doctor` | Is this project set up the way agents work best? Says what to fix. |
| `agent-hopper checks add "..."` | Add a test or lint command that agent-hopper runs after the work. |
| `agent-hopper jobs` | Long jobs the agents started (training, evaluations), and how they stand. |
| `agent-hopper jobs wait --review` | Wait for a long job; then the role you talk to reads its results. |

## 📖 Details

<details>
<summary><b>The lead pair, step by step</b></summary>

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

`agent-hopper` opens the lead's **own CLI** (Claude Code for Opus), with its full interface, and
the partner works in the background:

- **Your messages reach the partner too.** Claude Code's UserPromptSubmit hook hands each message
  to the partner before Opus sees it, so both start researching at once.
- **Opus talks to the partner through tools:** `partner_proposal` reads the partner's independent
  proposal, `partner_discuss` sends its own proposal and critique and gets the reply, and
  `partner_check` has the partner check the result itself (outputs, tests, metrics).
- **`solo:`** keeps a message with Opus alone. Claude Code's Stop hook records Opus's answers, so
  the partner catches up on what it missed.
- **Let the lead decide.** By default every message goes to both. With `partner_when = "auto"` you
  just write, and the lead picks one of three for each message and tells you which:
  - *alone*: questions and small work whose result it can verify by running it;
  - *check*: clear but large or risky work, which the partner checks when it is done;
  - *discuss*: design choices, unclear bugs and costly mistakes; both think it through first.
- **Your tests have the last word.** With `checks`, agent-hopper runs your tests itself instead of
  relying on what an agent says about them. A failing one sends the lead back to work, up to three
  times per message, and the partner reads the output:

  ```toml
  partner_when = "auto"
  checks = ["python3 -m unittest", "ruff check src"]
  ```

  They run when a message changed files (this needs a git project), without a shell, one command
  per entry, and at most nine minutes in all. They work on any role, with or without a partner, but
  run outside the agents' sandbox: see [SECURITY.md](SECURITY.md).
- **Is the partner worth it?** `agent-hopper stats` answers that from your own work, without running
  a model. Whenever the partner (or a critic) checks finished work, agent-hopper records its verdict,
  the result of your `checks` and whether files changed afterwards:

  ```bash
  agent-hopper stats          # how often it approved, asked for changes, and what followed
  agent-hopper stats --list   # each piece of work, with the problems it named
  ```

  Without `checks` and a git project it cannot tell better from worse. It does not measure what the
  partner adds by planning along, and it counts only the partner's tokens, as its CLI reports them.
  The record stays in `.agent-hopper/reviews.jsonl`.
- **Fresh eyes:** the partner checks the work in a new session, not the one where it helped plan it.
- **Quota:**
  - If the partner runs out, Opus carries on alone, unless the partner has `partner_fallbacks`:
    then the first one with quota stands in.
  - If Opus runs out, Claude Code stops; `agent-hopper -c` then opens the **partner's CLI** (Codex)
    as the lead, in the session it used as the partner, so it knows the whole discussion.
  - When Opus's quota is back, `agent-hopper -c` opens Opus again, with a summary of what happened.
- Codex runs with its own hooks too. They are given for that session only, so Codex warns that hook
  trust was skipped.

</details>

<details>
<summary><b>The same pair in agent-hopper's own chat</b> (<code>agent-hopper chat</code>)</summary>

Every message goes to both models at once:

1. **On their own first:** both research in parallel and write their own proposal, without
   changing files and without seeing each other's.
2. **Then they read each other's proposal,** say where it is better or wrong, and update their own.
3. **Joint answer:** the recommended way, the alternatives, and both views where they still differ.
   If there is something for you to decide, they ask.
4. **The work:** only if you asked for work, both agree and nothing is left for you to choose. The
   chair does it and reports evidence (commands and their output, files, risky spots). The partner
   reviews the **result**: output files, videos, metrics, test results; the code only where it
   matters.
5. **Both read the results:** each runs the tests, watches the video or computes the metrics itself
   and writes what it shows and what to do next.

A simple question skips steps 2 and 3. If one member runs out of quota, the other carries on alone
and the missing one gets a summary when it is back. `/solo <message>` goes to the chair alone,
`/pair <message>` to both when `partner_when = "auto"` leaves the choice to the chair,
`/details` shows the last whole discussion, `/clear` starts over, and `agent-hopper chat -c`
continues. Everything is also written to `.agent-hopper/logs/`.

</details>

<details>
<summary><b>The team setup</b>: a receptionist with lead, mid and simple agents</summary>

[examples/team.toml](examples/team.toml): a cheap Claude receptionist, GPT Astra as the lead
(staff engineer and researcher), Claude Opus as mid (developer), cheap Claude for simple jobs such
as ffmpeg, with fallbacks for each role and an Opus critic for the lead.

`agent-hopper` opens the receptionist's own CLI (Claude Code, Codex or Qwen Code). It answers chat
itself and hands work to the right role through a `dispatch` tool; follow-ups continue the same
agent's session. It never changes files itself.

```
$ agent-hopper
» receptionist: claude haiku effort=low in Claude Code; team tools: dispatch, quota
> shrink test.mp4 to 320x180 and save it as small.mp4
  ⏺ agent_hopper - dispatch (role: "simple", task: "Resize the video file test.mp4 ...")
  I shrank test.mp4 to 320x180 and saved it as small.mp4. ...
```

</details>

<details>
<summary><b>Fallbacks</b>: who takes over when a quota runs out</summary>

Any role can list fallbacks; the first one whose provider still has quota gets the work.

```toml
[roles.lead]
provider = "codex"
model = "gpt-6.3-astra"
fallbacks = [
  { provider = "claude", model = "opus", effort = "high" },
  { provider = "antigravity", model = "gemini-4-hydrogen-xhigh" },
]
```

- **Out of quota:** each new job checks the primary first and moves to the next fallback.
- **Quota back:** the next job starts on the primary again; a running job finishes where it is.
- **Runs out mid-job:** the agent writes a handover note and the work moves on with it. agent-hopper
  adds what it saw itself: the git state, the files, the last commands and the last test result.
- **Follow-ups** continue the session of whichever agent did the work last.

</details>

<details>
<summary><b>Safety, limits and parallel work</b>: <code>[safety]</code>, <code>auto</code>, <code>max_turns</code>, worktrees</summary>

```toml
[safety]
# guard = false                      # on by default: see below
deny = ["Bash(terraform apply*)"]     # more rules of your own, in Claude Code's syntax
max_parallel = 3                     # subtasks in worktrees that may run at once

[roles.lead]
access = "auto"                      # Claude Code checks each risky command first
max_turns = 80                       # a headless run stops here instead of going on and on
sandbox = true                       # shell commands in Claude Code's OS sandbox

[roles.video]
isolation = "worktree"               # its subtasks work in a git worktree of their own

[roles.trainer]
acceptance = "eval/acceptance"       # your tests: agents make them pass, never edit them
```

- **The guard** refuses, in every Claude Code session agent-hopper starts, whatever permission mode:
  force pushes, `git reset --hard`, `git clean`, `git checkout -- …`, dropping stashes, `gh pr
  merge`, and reading `.env`, `~/.ssh`, `~/.aws` and the Claude and Codex sign-in files. The rules
  are given per session (`--settings`); your own settings files are not changed. A refused action
  is reported, and the work goes on without it. Codex has no such rules: below `full` its sandbox
  keeps it in the project.
- **`access = "auto"`** sits between `workspace-write` and `full`: Claude Code's auto mode lets the
  agent edit and run commands, and a classifier checks each risky one. Codex works as with
  `workspace-write` (in its own CLI it asks you before it goes further).
- **`max_turns`** caps one headless Claude Code run; a run that hits it says so.
- **`sandbox = true`** runs Claude Code's shell commands in its OS-level sandbox, strictly (a
  command it stops is not retried outside). Linux needs `bubblewrap` and `socat`.
- **`isolation = "worktree"`**: each subtask for that role starts from your project as it is (the
  last commit plus every change not committed yet), works in its own git worktree under
  `.agent-hopper/worktrees/`, and its changes are applied to your folder when it is done. If they no
  longer apply, nothing is changed: they are kept on a branch and as a `.patch` file. Ignored files
  a subtask needs (such as `.env`) go in `.worktreeinclude`. Up to `max_parallel` run at once;
  subtasks in your folder itself still run one at a time.
- **`acceptance`** names a file or folder of tests you wrote first. Claude Code gets edit rules
  that refuse it, every agent is told the tests are yours, and agent-hopper compares them before and
  after the work: a change counts as a failing check and goes back to the agent. Run them with your
  `checks`, or, when they take long (an evaluation over many seeds), as a long job.
- **Long jobs** (`agent-hopper jobs`): agents with `auto` or `full` access are told to start
  anything that runs longer than a few minutes detached, with a log and a result file, and to
  register it (`agent-hopper jobs add <name> --pid … --log … --result …`) instead of waiting. A job
  is finished when its result file appears (and its process has ended), stopped when its process
  ended without one. A cluster job needs only the result file its job writes where your machine can
  see it. agent-hopper runs nothing the agent wrote to find this out.
- **Two failed fixes, then a fresh start.** When a reviewer sends the work back a third time, the
  fix starts in a new session, told what was tried, instead of repeating itself in the old one.

</details>

<details>
<summary><b>All commands</b></summary>

```bash
agent-hopper help               # these commands, grouped; agent-hopper help <command> for its options
agent-hopper configure          # set up this folder by answering questions (also: init)
agent-hopper configure --defaults  # no questions: recommended settings
agent-hopper config show        # summary of the setup
agent-hopper config check       # check the setup (models, effort, thresholds)
agent-hopper run "task"         # one task, headless; quota handover included
agent-hopper run --role lead "task"                                # skip the receptionist
agent-hopper run --no-review "task"                                # skip the critic
agent-hopper run --from-handoff .agent-hopper/handoffs/<file>.md   # continue handed-over work
agent-hopper run --provider codex --model gpt-6-luna "task"
agent-hopper sessions           # your conversations with the pair here (forget <name>)
agent-hopper --session NAME     # open one by name, or start a new one with that name
agent-hopper checks             # the commands run after each role's work (add "...", clear, --role)
agent-hopper jobs               # long jobs: list, add, forget, wait [name] --review
agent-hopper doctor             # how this project is set up for agents, and what to fix
agent-hopper review-guide       # draft a REVIEW.md from this project's files (--write saves it)
agent-hopper stats --lessons    # what reviewers keep finding
agent-hopper providers          # installed plugins
agent-hopper quota              # live quota per provider (Ctrl-C to quit)
agent-hopper quota --once       # print once and exit
agent-hopper quota codex --json # machine-readable
```

```
PROVIDER  WINDOW      USED              RESETS
claude    5h session  9%    #.........  12:20 (in 4h 01m)
          weekly      41%   ####......  Dec 13 16:00 (in 1d 7h)
codex     5h          100%  ##########  12:01 (in 3h 42m)         BLOCKED
          weekly      16%   ##........  Dec 19 07:01 (in 6d 22h)
```

Reading quota is free: no model is called.

</details>

<details>
<summary><b>Live status line and display</b></summary>

When agent-hopper opens Claude Code or Codex, their own status line shows the team, every
provider's quota and the running jobs:

```
🐇 agent-hopper  💁 haiku  🧠 gpt-6.3-astra  👷 opus  ⚡ haiku
📊  claude 5h 39% wk 56%  codex 5h 13% wk 18%  agy wk 19%
⏳ 🧠 lead · codex gpt-6.3-astra (high) · 3m12s · 🤝 delegate → simple: Make clip.mp4…
```

It is given for that session only; your settings files are not changed. `agent-hopper --no-status`
turns it off. `NO_COLOR=1` turns colors off, `AGENT_HOPPER_ASCII=1` uses plain ASCII instead of
emoji. Continuing later (`agent-hopper -c`) brings back the conversation, every role's session and
jobs that were cut off; the state lives in the project's `.agent-hopper/` folder.

</details>

<details>
<summary><b>Terms of use and safety</b></summary>

agent-hopper runs each provider's official, unmodified CLI on your own machine, signed in with your
own account, the way you would run it yourself. It does not read, store or share sign-ins or
tokens, and it is not a proxy or an API: it cannot serve other people from your subscription.
Your provider's terms still apply, including usage limits that assume ordinary, individual use and
rules on automated use; see for example
[Claude Code's legal and compliance page](https://code.claude.com/docs/en/legal-and-compliance) and
[OpenAI's terms of use](https://openai.com/policies/row-terms-of-use/). agent-hopper is an
independent project, not made or endorsed by any of the providers.

Agents run with the access you give them: `read-only`, `workspace-write`, `auto` or `full`. With
`full`, Claude Code runs with `--dangerously-skip-permissions` and Codex outside its sandbox, so they
may run any command without asking; the guard rules still refuse what cannot be undone in Claude
Code. Use it only where that is what you want, or try `auto`. See [SECURITY.md](SECURITY.md).

</details>

## 🛠️ Contributing

Bug reports, provider plugins and fixes are welcome: see [CONTRIBUTING.md](CONTRIBUTING.md).

```bash
git clone https://github.com/ersankavaf/agent-hopper && cd agent-hopper
```

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -t .
```

[AGENTS.md](AGENTS.md) explains how the code is organised (for coding agents and people alike),
[docs/PLUGINS.md](docs/PLUGINS.md) how to add a provider, and [docs/DESIGN.md](docs/DESIGN.md) holds
the design notes (in Turkish).

<div align="center">

**[MIT](LICENSE)** · made for people who pay for more than one AI subscription

</div>
