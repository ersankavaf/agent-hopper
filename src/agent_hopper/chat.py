"""The interactive chat: `agent-hopper` with no command.

You talk to the receptionist. For each message it either answers itself
(conversation, questions about the team or earlier jobs) or writes a complete,
self-contained task and hands it to one of the team's roles, whose work
streams into the chat. The receptionist keeps its own session, so it remembers
the conversation; a follow-up to an earlier job can continue that agent's
session.

Without a receptionist (or with [team] front naming another role), every
message goes to the front role; a role with a partner works as a pair (see
pair.py), wherever its work comes from.

Slash commands: /help /team /quota /role /access /details /clear /exit.
Ctrl+C stops the current job (not the chat); Ctrl+D or /exit leaves.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TextIO

from . import config as config_mod
from . import display, orchestrator
from . import pair as pair_mod
from . import run as run_mod
from .config import Config
from .handover import HandoverRunner, Resume
from .providers.base import Provider
from .sessions import SessionStore, role_agent

HISTORY_LIMIT = 8  # jobs and replies kept in the receptionist's prompt

CHAT_PROMPT = """You are the receptionist of a team of AI agents, chatting with the user in a terminal. \
You never do the work yourself and never change files. For each user message, decide one of:

- "reply": answer yourself, when the message is conversation, a question about the team or about \
earlier jobs, or anything that needs no work in the project. Keep it short. Use the user's language.
- "route": hand work to an agent. Pick the agent whose job fits, the cheapest that can clearly do it; \
when unsure pick {default}. Write "task" as complete, self-contained instructions in English: the agent does not see this \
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
  /role <name>     send the next messages straight to one role (/role auto: back to the usual)
  /access <level>  ceiling for this chat: read-only, workspace-write, full (/access default: from config)
  /details         the last pair's whole discussion
  /solo <message>  send this message only to the pair's chair: no discussion, no review
  /pair <message>  have both members think this message through (partner_when = "auto" leaves that to the chair)
  /clear           start a fresh conversation
  /help            this help
  /exit            leave (or Ctrl+D)
Ctrl+C stops the job that is running."""


@dataclass
class Decision:
    action: str  # reply / route
    text: str = ""
    role: str = ""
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
        pair = f" with {role.partner.describe()} as a pair" if role.partner else ""
        lines.append(f"- {name}: {role.about} ({role.primary.describe()}{pair})")
    return "\n".join(lines)


@dataclass
class ChatState:
    history: list[str] = field(default_factory=list)
    receptionist_session: str | None = None
    # role -> [agent (describe()), session id] of the agent that did its last work
    # (a bare id, from older versions, is the primary's)
    role_sessions: dict[str, Any] = field(default_factory=dict)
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
        self.roles = cfg.work_roles()
        self.store = SessionStore(opts.workdir)
        # Messages go to the receptionist, or straight to this role when there is none.
        self.front = None if cfg.front_role() == config_mod.RECEPTIONIST else cfg.front_role()
        self.pairs: dict[str, pair_mod.Pair] = {}
        self.last_pair: pair_mod.Pair | None = None
        self.pair = self._pair(self.front) if self.front else None  # the front role's pair, if it is one

    # ------------------------------------------------------------- sessions

    SAVED = ("history", "receptionist_session", "role_sessions", "last_role")

    def save(self) -> None:
        """Remember the conversation, so `agent-hopper chat -c` continues it."""
        try:
            self.store.set_chat({k: getattr(self.state, k) for k in self.SAVED})
        except OSError:
            pass

    def restore(self) -> bool:
        saved = self.store.chat()
        if not saved:
            return False
        for key in self.SAVED:
            if key in saved:
                setattr(self.state, key, saved[key])
        return True

    def _role_session(self, role_name: str) -> Resume | None:
        saved, role = self.state.role_sessions.get(role_name), self.cfg.roles[role_name]
        if isinstance(saved, str):
            return role.primary, saved
        if isinstance(saved, list) and len(saved) == 2:
            spec = role_agent(role, saved[0])
            return (spec, saved[1]) if spec else None
        return None

    # ---------------------------------------------------------------- output

    def _notice(self, text: str) -> None:
        display.notice(text, self.err)

    def _pair(self, role: str | None) -> pair_mod.Pair | None:
        """The pair of `role` (made once), or None when it has no partner."""
        if not role or not pair_mod.has_pair(self.cfg, role):
            return None
        if role not in self.pairs:
            self.pairs[role] = pair_mod.Pair(self.cfg, self.providers, self.opts, on_notice=self._notice,
                                             on_event=self._pair_event, on_impl_event=self._event,
                                             on_answer=self._pair_answer, role=role)
        return self.pairs[role]

    def _pair_event(self, member, spec, event) -> None:
        """A pair member's step: show what it looks at, not its draft text."""
        if event.kind == run_mod.TOOL_CALL:
            print("  " + display.provider_name(spec.provider, self.err) + display._tool_line(event, self.err),
                  file=self.err, flush=True)
        elif event.kind == run_mod.ERROR:
            display.event(event, self.out, self.err)

    def _pair_answer(self, text: str) -> None:
        self._say("")
        self._say(display.markdown(text, self.out))

    def _event(self, spec, event) -> None:
        if event.kind == "message":
            self._printed_message = True
        display.event(event, self.out, self.err)

    def _help(self) -> str:
        lines = HELP.split("\n")
        out = [display.style(lines[0], display.BOLD, self.out)]
        for line in lines[1:]:
            if line.startswith("  /"):
                cmd, _, rest = line[2:].partition(" ")
                arg, _, desc = rest.strip().partition("  ")
                left = display.style(cmd, display.BOLD, display.CYAN, self.out) + \
                    (" " + display.style(arg, display.CYAN, self.out) if arg and arg.startswith("<") else "")
                desc = desc.strip() if arg.startswith("<") else rest.strip()
                out.append("  " + display.pad(left, 17) + display.style(desc, display.GRAY, self.out))
            else:
                out.append(display.style(line, display.GRAY, self.out))
        return "\n".join(out)

    def _say(self, text: str) -> None:
        print(text, file=self.out, flush=True)

    # ------------------------------------------------------------------ loop

    def banner(self) -> None:
        display.team_banner(self.cfg, self.out, subtitle="chat",
                            footer=f"{self.cfg.path}  ·  /help for commands")
        if self.pair:
            self._notice(f"every message goes to the {self.front} pair: {self.pair.a.name} ⇄ {self.pair.b.name}")
        elif self.front:
            self._notice(f"every message goes to {self.front}")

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
            finally:
                self.save()

    def _prompt(self) -> str:
        role = self.state.forced_role
        arrow = display.style("❯ " if display._fancy(self.out) else "> ", display.BOLD, display.MAGENTA, self.out)
        # readline needs \001..\002 around color codes to measure the prompt correctly
        prompt = (display.role_tag(role, self.out) + " " if role else "") + arrow
        return display._ANSI.sub(lambda m: f"\001{m.group(0)}\002", prompt) if display._color(self.out) else prompt

    # --------------------------------------------------------------- handling

    def handle(self, line: str) -> bool:
        """Handle one input line. Returns False when the chat should end."""
        line = line.strip()
        if not line:
            return True
        if line.startswith("/"):
            return self._command(line)
        target = self.state.forced_role or self.front
        if target and self._pair(target):
            self._pair_turn(line, user=line, role=target)
            return True
        if target:
            self._run_job(target, self._with_history(line), continue_previous=False, user=line)
            return True
        decision = self._ask_receptionist(line)
        if decision.action == "reply":
            self._say(display.markdown(decision.text, self.out))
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
            self._say(self._help())
        elif cmd == "/team":
            gray = lambda text: display.style(text, display.GRAY, self.out)  # noqa: E731
            for name, role in self.cfg.roles.items():
                access = config_mod.effective_access(role.access, self.state.access) if name in self.roles else "read-only"
                self._say(display.pad(display.role_tag(name, self.out), 17) + display.agent_text(role.primary, self.out)
                          + "  " + display.access_tag(access, self.out))
                for fb in role.fallbacks:
                    self._say(gray("   ↳ fallback  ") + display.agent_text(fb, self.out)
                              + (gray("  (for the lead)") if role.partner else ""))
                if role.partner:
                    self._say(gray("   ⇄ partner   ") + display.agent_text(role.partner, self.out))
                    for fb in role.partner_fallbacks:
                        self._say(gray("   ↳ fallback  ") + display.agent_text(fb, self.out)
                                  + gray("  (for the partner)"))
                elif role.critic:
                    self._say(gray(f"   {display.icon('critic', self.out)} critic   ")
                              + display.agent_text(role.critic, self.out))
        elif cmd == "/quota":
            self._quota()
        elif cmd == "/details":
            self._details()
        elif cmd in ("/solo", "/pair"):
            target = self.state.forced_role or self.front
            if not self._pair(target):
                self._notice(f"{target or 'the receptionist'} is not a pair: messages already go to one agent")
            elif not arg:
                self._notice(f"usage: {cmd} <message>")
            else:
                self._pair_turn(arg, user=line, solo=cmd == "/solo", together=cmd == "/pair", role=target)
        elif cmd == "/role":
            if arg in ("", "auto"):
                self.state.forced_role = None
                self._notice(f"messages go to {self.front or 'the receptionist'}")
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
            for pair in self.pairs.values():
                pair.reset()
            self._notice("started a fresh conversation")
        else:
            self._notice(f"unknown command {cmd} (/help)")
        return True

    def _quota(self) -> None:
        from concurrent.futures import ThreadPoolExecutor

        providers = list(self.providers.values())
        with ThreadPoolExecutor(max_workers=max(1, len(providers))) as pool:
            reports = list(pool.map(lambda p: p.read_quota(), providers))
        out = self.out
        gray = lambda text: display.style(text, display.GRAY, out)  # noqa: E731
        for rep in reports:
            name = display.pad(display.provider_name(rep.provider, out), 12)
            if not rep.ok:
                self._say(f"{name} {display.icon('warn', out)} " + gray(rep.error or "unknown"))
            elif not rep.windows:
                state = display.style(f"{display.icon('stop', out)} BLOCKED", display.BOLD, display.RED, out) \
                    if rep.blocked else gray("no limits reported")
                self._say(f"{name} {state}" + (gray(f"  {rep.note}") if rep.note else ""))
            else:
                windows = "   ".join(f"{gray(w.label)} {display.bar(w.used, 8, out)} "
                                     + display.style(f"{w.used:.0%}", display.usage_color(w.used), out)
                                     for w in rep.windows)
                self._say(f"{name} {windows}" + (display.style("  BLOCKED", display.BOLD, display.RED, out)
                                                  if rep.blocked else ""))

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
        default = self.cfg.default_role() or ""
        if config_mod.RECEPTIONIST not in self.cfg.roles:
            return Decision("route", role=default, task=self._with_history(message))
        prompt = CHAT_PROMPT.format(team=team_lines(self.cfg), history=self._history_text(),
                                    roles=", ".join(self.roles), message=message, default=default)
        runner = HandoverRunner(self.cfg.roles[config_mod.RECEPTIONIST], self.cfg.handover, self.providers,
                                workdir=self.opts.workdir, access="read-only", timeout=180,
                                on_notice=lambda t: None, safety=self.cfg.safety)
        chain = runner.run(prompt, resume=self.state.receptionist_session)
        for path in chain.handoffs:  # the receptionist's own handover notes are noise
            path.unlink(missing_ok=True)
        if chain.final and chain.final.session_id and chain.attempts and \
                chain.attempts[-1].agent == self.cfg.roles[config_mod.RECEPTIONIST].primary:
            self.state.receptionist_session = chain.final.session_id
        else:
            self.state.receptionist_session = None  # another agent answered: its session is not ours
        if not chain.ok:
            self._notice(f"receptionist unavailable; sending this to {default}")
            return Decision("route", role=default, task=self._with_history(message))
        decision = parse_decision(chain.final_text, self.roles)
        if decision is None:  # plain text: treat it as the receptionist's answer
            text = chain.final_text.strip()
            return Decision("reply", text=text) if text else Decision("route", role=default,
                                                                      task=self._with_history(message))
        return decision

    # -------------------------------------------------------------------- jobs

    def _details(self) -> None:
        last = self.last_pair.last if self.last_pair else {}
        if not last.get("steps"):
            self._notice("no pair discussion yet")
            return
        for who, step, text in last["steps"]:
            self._say(display.rule(display.style(f"{who} · {step}", display.BOLD, stream=self.out), self.out))
            self._say(display.markdown(text, self.out))
        self._say("")

    def _pair_turn(self, message: str, *, user: str, solo: bool = False, together: bool = False,
                   role: str | None = None) -> None:
        role = role or self.front
        pair = self._pair(role)
        opts = orchestrator.RunOptions(**{**self.opts.__dict__, "access": self.state.access})
        pair.opts = opts
        self.last_pair = pair
        try:
            result = (pair.solo if solo else pair.turn if together else pair.run)(message)
        except KeyboardInterrupt:
            self._notice("stopped the pair")
            self._remember(f"user: {user}\n{role} pair: stopped by the user")
            return
        if result.implemented:
            display.finish(result.impl_status, bool(result.impl_ok), False, self.err)
        elif not result.ok:
            display.error(result.answer, self.err)
        if result.log:
            self._notice(f"the whole discussion: /details or {result.log}")
        self.state.last_role = role
        self._remember(f"user: {user}\n{role} pair ({', '.join(result.members)}): {result.answer[:700]}")

    def _run_job(self, role_name: str, task: str, *, continue_previous: bool, user: str) -> None:
        if self._pair(role_name):
            self._pair_turn(task, user=user, role=role_name)
            return
        resume = self._role_session(role_name) if continue_previous else None
        if continue_previous and resume:
            self._notice(f"continuing {role_name}'s previous session ({resume[0].describe()})")
        opts = orchestrator.RunOptions(**{**self.opts.__dict__, "access": self.state.access})
        self._printed_message = False
        try:
            role, reviewed = orchestrator.run_role(self.cfg, role_name, task, providers=self.providers, opts=opts,
                                                   on_event=self._event, on_notice=self._notice, resume=resume)
        except KeyboardInterrupt:
            self._notice(f"stopped {role_name}")
            cut = self.store.resume_for("roles", self.cfg.roles[role_name])  # recorded mid-run
            if cut:
                self.state.role_sessions[role_name] = [cut[0].describe(), cut[1]]
            self._remember(f"user: {user}\njob → {role_name}: stopped by the user\ntask: {task[:400]}")
            return
        if not self._printed_message and reviewed.final_text.strip():
            self._say(display.markdown(reviewed.final_text.strip(), self.out))  # some CLIs send it only at the end
        line = orchestrator.status_line(role, reviewed, opts)
        chain = reviewed.chain
        display.finish(line, chain.ok, chain.out_of_quota, self.err)
        if not chain.ok and chain.final and chain.final.error and not chain.out_of_quota:
            display.error(chain.final.error, self.err)
        session = orchestrator.last_session(reviewed)
        if session:
            self.state.role_sessions[role_name] = [session[0].describe(), session[1]]
        else:
            self.state.role_sessions.pop(role_name, None)
        self.state.last_role = role_name
        result = (reviewed.final_text or (chain.final.error if chain.final else "") or "(no output)")[:700]
        self._remember(f"user: {user}\njob → {role_name} ({line})\ntask: {task[:400]}\nresult: {result}")


def run_chat(cfg: Config, opts: orchestrator.RunOptions, continue_: bool = False) -> int:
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
    providers = orchestrator.load_providers(cfg, display.warning)
    chat = Chat(cfg, providers, opts)
    if continue_:
        if chat.restore():
            display.notice(f"continuing the last chat ({len(chat.state.history)} earlier exchange(s))")
        else:
            display.notice("no earlier chat here; starting a new one")
    return chat.loop()
