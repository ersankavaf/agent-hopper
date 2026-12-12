"""The interactive chat: `agent-hopper` with no command.

You talk to the receptionist. For each message it either answers itself
(conversation, questions about the team or earlier jobs) or writes a complete,
self-contained task and hands it to lead, mid or simple, whose work streams
into the chat. The receptionist keeps its own session, so it remembers the
conversation; a follow-up to an earlier job can continue that agent's session.

Slash commands: /help /team /quota /role /access /clear /exit.
Ctrl+C stops the current job (not the chat); Ctrl+D or /exit leaves.
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, TextIO

from . import config as config_mod
from . import display, orchestrator
from .config import Config
from .handover import HandoverRunner
from .providers.base import Provider

WORK_ROLES = ("lead", "mid", "simple")
HISTORY_LIMIT = 8  # jobs and replies kept in the receptionist's prompt

CHAT_PROMPT = """You are the receptionist of a team of AI agents, chatting with the user in a terminal. \
You never do the work yourself and never change files. For each user message, decide one of:

- "reply": answer yourself, when the message is conversation, a question about the team or about \
earlier jobs, or anything that needs no work in the project. Keep it short. Use the user's language.
- "route": hand work to an agent. Pick the cheapest agent that can clearly do it; when unsure pick \
lead. Write "task" as complete, self-contained instructions in English: the agent does not see this \
chat, so include every detail from earlier messages it needs (files, names, decisions). Set \
"continue" to true only when the message follows up on the previous job of that same role (a fix, \
a change to what it just did), so it continues its own session.

Team:
{team}

Recent activity (oldest first):
{history}

Reply with JSON only, one of:
{{"action": "reply", "text": "..."}}
{{"action": "route", "role": "<one of: {roles}>", "task": "...", "continue": false, "reason": "<short>"}}

# User message

{message}
"""

HELP = """Talk to the receptionist; it answers or hands work to the team.
  /team            show the team
  /quota           show remaining quota for every provider
  /role <name>     send the next messages straight to lead, mid or simple (/role auto: receptionist)
  /access <level>  ceiling for this chat: read-only, workspace-write, full (/access default: from config)
  /clear           start a fresh conversation
  /help            this help
  /exit            leave (or Ctrl+D)
Ctrl+C stops the job that is running."""


@dataclass
class Decision:
    action: str  # reply / route
    text: str = ""
    role: str = "lead"
    task: str = ""
    continue_previous: bool = False
    reason: str = ""


def parse_decision(text: str, roles: list[str]) -> Decision | None:
    decoder = json.JSONDecoder()
    for start in (i for i, ch in enumerate(text or "") if ch == "{"):
        try:
            data, _ = decoder.raw_decode(text, start)
        except json.JSONDecodeError:
            continue
        if not isinstance(data, dict):
            continue
        action = str(data.get("action", "")).lower()
        if action == "reply" and str(data.get("text", "")).strip():
            return Decision("reply", text=str(data["text"]).strip())
        if action == "route":
            role = str(data.get("role", "")).lower()
            task = str(data.get("task", "")).strip()
            if role in roles and task:
                return Decision("route", role=role, task=task, continue_previous=bool(data.get("continue")),
                                reason=str(data.get("reason", "")).strip())
    return None


def team_lines(cfg: Config) -> str:
    lines = []
    for name, role in cfg.roles.items():
        what = config_mod.ROLES[name]
        lines.append(f"- {name}: {what} ({role.primary.describe()})")
    return "\n".join(lines)


@dataclass
class ChatState:
    history: list[str] = field(default_factory=list)
    receptionist_session: str | None = None
    role_sessions: dict[str, str] = field(default_factory=dict)  # role -> primary agent's session
    last_role: str | None = None
    forced_role: str | None = None
    access: str | None = None


class Chat:
    def __init__(self, cfg: Config, providers: dict[str, Provider], opts: orchestrator.RunOptions, *,
                 read_line: Callable[[str], str] = input, out: TextIO | None = None,
                 err: TextIO | None = None) -> None:
        self.cfg, self.providers, self.opts = cfg, providers, opts
        self.read_line = read_line
        self.out, self.err = out or sys.stdout, err or sys.stderr
        self.state = ChatState(access=opts.access)
        self.roles = [r for r in WORK_ROLES if r in cfg.roles]

    # ---------------------------------------------------------------- output

    def _notice(self, text: str) -> None:
        display.notice(text, self.err)

    def _event(self, spec, event) -> None:
        if event.kind == "message":
            self._printed_message = True
        display.event(event, self.out, self.err)

    def _say(self, text: str) -> None:
        print(text, file=self.out, flush=True)

    # ------------------------------------------------------------------ loop

    def banner(self) -> None:
        self._say(display.style("agent-hopper", display.BOLD, self.out)
                  + display.style(f"  ·  {self.cfg.path}  ·  /help for commands", display.DIM, self.out))
        for name, role in self.cfg.roles.items():
            self._say(display.style(f"  {name:<13} {role.primary.describe()}", display.DIM, self.out))
        if "receptionist" not in self.cfg.roles:
            self._notice("no receptionist in the config: every message goes to lead")

    def loop(self) -> int:
        self.banner()
        while True:
            try:
                line = self.read_line(self._prompt())
            except EOFError:
                self._say("")
                return 0
            except KeyboardInterrupt:  # Ctrl+C at the prompt clears the line
                self._say("")
                continue
            try:
                if not self.handle(line):
                    return 0
            except KeyboardInterrupt:
                self._notice("stopped")

    def _prompt(self) -> str:
        tag = self.state.forced_role or ""
        return display.style(f"{tag}› " if tag else "› ", display.BOLD, self.out)

    # --------------------------------------------------------------- handling

    def handle(self, line: str) -> bool:
        """Handle one input line. Returns False when the chat should end."""
        line = line.strip()
        if not line:
            return True
        if line.startswith("/"):
            return self._command(line)
        if self.state.forced_role:
            self._run_job(self.state.forced_role, self._with_history(line), continue_previous=False, user=line)
            return True
        decision = self._ask_receptionist(line)
        if decision.action == "reply":
            self._say(decision.text)
            self._remember(f"user: {line}\nreceptionist: {decision.text}")
        else:
            self._notice(f"receptionist → {decision.role}" + (f" ({decision.reason})" if decision.reason else ""))
            self._run_job(decision.role, decision.task, continue_previous=decision.continue_previous, user=line)
        return True

    def _command(self, line: str) -> bool:
        cmd, _, arg = line.partition(" ")
        arg = arg.strip()
        if cmd in ("/exit", "/quit"):
            return False
        if cmd == "/help":
            self._say(HELP)
        elif cmd == "/team":
            for name, role in self.cfg.roles.items():
                access = config_mod.effective_access(role.access, self.state.access) if name in self.roles else "read-only"
                self._say(f"{name:<13} {role.primary.describe()}  [{access}]")
                for fb in role.fallbacks:
                    self._say(f"  fallback    {fb.describe()}")
                if role.critic:
                    self._say(f"  critic      {role.critic.describe()}")
        elif cmd == "/quota":
            self._quota()
        elif cmd == "/role":
            if arg in ("", "auto"):
                self.state.forced_role = None
                self._notice("messages go to the receptionist")
            elif arg in self.roles:
                self.state.forced_role = arg
                self._notice(f"messages go straight to {arg} (/role auto to undo)")
            else:
                self._notice(f"unknown role '{arg}' (choose: {', '.join(self.roles)}, auto)")
        elif cmd == "/access":
            if arg in ("", "default"):
                self.state.access = self.opts.access
                self._notice("access: from the config")
            elif arg in config_mod.ACCESS_LEVELS:
                self.state.access = arg
                self._notice(f"access ceiling for this chat: {arg}")
            else:
                self._notice(f"unknown level '{arg}' (choose: {', '.join(config_mod.ACCESS_LEVELS)}, default)")
        elif cmd == "/clear":
            self.state = ChatState(access=self.state.access, forced_role=self.state.forced_role)
            self._notice("started a fresh conversation")
        else:
            self._notice(f"unknown command {cmd} (/help)")
        return True

    def _quota(self) -> None:
        from concurrent.futures import ThreadPoolExecutor

        providers = list(self.providers.values())
        with ThreadPoolExecutor(max_workers=max(1, len(providers))) as pool:
            reports = list(pool.map(lambda p: p.read_quota(), providers))
        for rep in reports:
            if not rep.ok:
                self._say(f"{rep.provider:<12} ? ({rep.error})")
            elif not rep.windows:
                self._say(f"{rep.provider:<12} {'BLOCKED' if rep.blocked else 'no limits reported'}"
                          + (f": {rep.note}" if rep.note else ""))
            else:
                windows = ", ".join(f"{w.label} {w.used:.0%} used" for w in rep.windows)
                self._say(f"{rep.provider:<12} {windows}" + ("  BLOCKED" if rep.blocked else ""))

    # ------------------------------------------------------------ receptionist

    def _history_text(self) -> str:
        return "\n\n".join(self.state.history[-HISTORY_LIMIT:]) or "(nothing yet)"

    def _with_history(self, message: str) -> str:
        if not self.state.history:
            return message
        return f"Context from earlier in this chat:\n{self._history_text()}\n\n# Request\n\n{message}"

    def _remember(self, entry: str) -> None:
        self.state.history.append(entry[:1500])

    def _ask_receptionist(self, message: str) -> Decision:
        if "receptionist" not in self.cfg.roles:
            return Decision("route", role="lead", task=self._with_history(message))
        prompt = CHAT_PROMPT.format(team=team_lines(self.cfg), history=self._history_text(),
                                    roles=", ".join(self.roles), message=message)
        runner = HandoverRunner(self.cfg.roles["receptionist"], self.cfg.handover, self.providers,
                                workdir=self.opts.workdir, access="read-only", timeout=180,
                                on_notice=lambda t: None)
        chain = runner.run(prompt, resume=self.state.receptionist_session)
        for path in chain.handoffs:  # the receptionist's own handover notes are noise
            path.unlink(missing_ok=True)
        if chain.final and chain.final.session_id and chain.attempts and \
                chain.attempts[-1].agent == self.cfg.roles["receptionist"].primary:
            self.state.receptionist_session = chain.final.session_id
        else:
            self.state.receptionist_session = None  # another agent answered: its session is not ours
        if not chain.ok:
            self._notice("receptionist unavailable; sending this to lead")
            return Decision("route", role="lead", task=self._with_history(message))
        decision = parse_decision(chain.final_text, self.roles)
        if decision is None:  # plain text: treat it as the receptionist's answer
            text = chain.final_text.strip()
            return Decision("reply", text=text) if text else Decision("route", role="lead",
                                                                      task=self._with_history(message))
        return decision

    # -------------------------------------------------------------------- jobs

    def _run_job(self, role_name: str, task: str, *, continue_previous: bool, user: str) -> None:
        resume = self.state.role_sessions.get(role_name) if continue_previous else None
        if continue_previous and resume:
            self._notice(f"continuing {role_name}'s previous session")
        opts = orchestrator.RunOptions(**{**self.opts.__dict__, "access": self.state.access})
        self._printed_message = False
        try:
            role, reviewed = orchestrator.run_role(self.cfg, role_name, task, providers=self.providers, opts=opts,
                                                   on_event=self._event, on_notice=self._notice, resume=resume)
        except KeyboardInterrupt:
            self._notice(f"stopped {role_name}")
            self._remember(f"user: {user}\njob → {role_name}: stopped by the user\ntask: {task[:400]}")
            return
        if not self._printed_message and reviewed.final_text.strip():
            self._say(reviewed.final_text.strip())  # some CLIs send the answer only in their result event
        line = orchestrator.status_line(role, reviewed, opts)
        print(display.style(f"· {line}", display.DIM, self.err), file=self.err, flush=True)
        chain = reviewed.chain
        if not chain.ok and chain.final and chain.final.error and not chain.out_of_quota:
            print(display.style(f"! {chain.final.error}", display.RED, self.err), file=self.err, flush=True)
        session = orchestrator.last_session(role, reviewed)
        if session:
            self.state.role_sessions[role_name] = session
        else:
            self.state.role_sessions.pop(role_name, None)
        self.state.last_role = role_name
        result = (reviewed.final_text or (chain.final.error if chain.final else "") or "(no output)")[:700]
        self._remember(f"user: {user}\njob → {role_name} ({line})\ntask: {task[:400]}\nresult: {result}")


def run_chat(cfg: Config, opts: orchestrator.RunOptions) -> int:
    try:
        import readline  # noqa: F401  (line editing and history for input())
        history = Path.home() / ".config" / "agent-hopper" / "history"
        history.parent.mkdir(parents=True, exist_ok=True)
        try:
            readline.read_history_file(history)
        except OSError:
            pass
        import atexit
        atexit.register(lambda: readline.write_history_file(history))
    except ImportError:
        pass
    providers = orchestrator.load_providers(cfg, lambda w: display.notice(f"warning: {w}"))
    return Chat(cfg, providers, opts).loop()
