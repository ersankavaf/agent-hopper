"""A pair in its chair's own CLI.

When the role you talk to ([team] front, by default lead when there is no
receptionist) has a `partner`, plain `agent-hopper` opens that role's own CLI (Claude Code for an Opus lead), so the user talks to
the lead directly with that CLI's whole interface. The partner works in the
background:

- hooks (for this session only): every message the user sends also goes to
  the partner (UserPromptSubmit), which starts researching it on its own at
  once; the lead's reply is recorded when it finishes (Stop), so the partner
  can catch up on what it did not take part in. A message that starts with
  "solo:" stays with the lead. With `partner_when = "auto"` the message is only
  recorded: the lead decides whether its partner joins and calls partner_start
  itself ("pair:" sends a message to both all the same).
- when a turn changed files, the Stop hook runs the role's `checks`; a failing
  one sends the lead back to work, up to CHECK_TRIES times per message, and
  then tells the user that they still fail.
- an MCP server (`agent-hopper mcp-pair`) gives the lead its partner as tools:
    partner_proposal  wait for and read the partner's independent proposal
    partner_discuss   send it the lead's proposal or critique; get its reply
    partner_check     after the work: the partner checks the result itself and
                      gives its own reading of the results
    partner_start     ask the partner about a message by hand (when no hook ran)
    partner_note      leave the partner a note (it reads it when it is back)
    quota

Quota: the lead's CLI is the first member of the pair with quota (Opus; if
Claude is out, the partner's CLI opens instead, as the lead, resuming the
session it used as the partner). If the partner is out, the tools say so and
the lead carries on alone. A member that comes back is told what it missed.

The hooks, the server and the chat share the role's pair folder (pair.pair_dir:
.agent-hopper/pair/ for lead).
"""

from __future__ import annotations

import dataclasses
import json
import os
import re
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import checks as checks_mod
from . import config as config_mod
from . import impact, longjobs, mcpserver, orchestrator, proc, standards
from . import run as run_mod
from . import status as status_mod
from .config import AgentSpec, Config
from .handover import Activity, Handoff, git_state
from .pair import PROPOSE, RESULT_REVIEW, WHEN_PARTNER, Member, Pair, split_meta
from .run import McpServer

SERVER_NAME = "agent_hopper_pair"
TOOLS = ("partner_proposal", "partner_discuss", "partner_check", "partner_start", "partner_note", "quota")
# Messages Claude Code itself puts in the conversation as if the user typed them: a background
# command or task that ended, a subagent handing back its report. They belong to the turn that is
# under way, not to a new one: a new turn would leave the partner researching the old message as
# stale (the lead then restarts it on the notice) and reset what the checks compare against.
# Only these tags: the user's own pasted text comes in tags too (<pasted_content>).
NOTICE_TAGS = ("task-notification", "agent-message", "bash-notification", "background-task", "subagent-result")
_NOTICE = re.compile(r"^\s*<(" + "|".join(NOTICE_TAGS) + r")[\s>]")


def is_notice(prompt: str) -> bool:
    """Whether a prompt is the CLI's own notice, not something the user wrote."""
    return bool(_NOTICE.match(prompt))


SOLO_PREFIX = "solo:"
PAIR_PREFIX = "pair:"
CHECK_BUDGET = 540.0  # seconds for all checks in the Stop hook; both CLIs stop a hook after 600
CHECK_TRIES = 3  # times failing checks send the lead back to work on one message, before the user is told
HOOK_DIR = Path(".agent-hopper") / "pair" / "hooks"  # the lead's; see hook_dir() for any role
INBOX = Path(".agent-hopper") / "pair" / "inbox"  # the lead's; see inbox_dir()
WAIT_LIMIT = 3600.0


def hook_dir(workdir: Path, role: str = "lead", session: str | None = None) -> Path:
    from .pair import pair_dir
    return pair_dir(workdir, role, session) / "hooks"


def inbox_dir(workdir: Path, role: str = "lead", session: str | None = None) -> Path:
    from .pair import pair_dir
    return pair_dir(workdir, role, session) / "inbox"


def title(cfg: Config, role: str) -> str:
    """How the prompts name the pair's job: 'lead engineer of this project'."""
    if role == "lead":
        return "lead engineer of this project"
    about = cfg.roles[role].about
    return f"{role} of this project" + (f" ({about})" if about else "")

LEAD_INSTRUCTIONS = """You are the {title}, working as a pair with {partner}, a model from \
another company. agent-hopper runs you both. The user talks to you here; your partner works in the background, \
and you talk to it through tools (they may appear as mcp__{server}__<name>).

How the pair works:
1. {start_rule}
2. Do your own research on the request first (read the code, run checks), without waiting for your partner. \
Then call `partner_proposal` to read your partner's independent proposal.
3. Compare. Call `partner_discuss` with your proposal and your view of theirs: where theirs is better, where it is \
wrong. It replies with its critique and its revised position. Discuss once more only if you still disagree on \
something that matters.
4. Answer the user: your joint recommendation, the alternatives and their trade-offs, where the two of you still \
differ (put your partner's view as fairly as your own), and what the user has to decide. When there is work, say \
what done means: the checks that will show it is right (tests, commands and their expected output, files to look at).
5. The work: when the user asked for work (code, commands, tests, videos, ...), you both agree, and nothing is \
left for the user to choose, do it yourself, now. Otherwise ask the user first. For work with more than a few \
steps, first write the plan and its checks to {plans}/<short-name>.md and tick each step off as you finish it, so \
that whoever continues after a handover knows where you stood.
6. After the work, call `partner_check` with a report your partner can verify: what you changed, the commands you \
ran with the key lines of their output (each check from step 4 with its result; one you could not run is "not \
verified"), the files the work produced (videos, logs, metrics) with their paths, and the risky parts. Your partner checks the result itself and gives its own reading of the results. Fix the real \
problems it finds; when it is wrong, leave the work as it is and answer with your evidence (partner_discuss). Look at the results yourself too, then tell the user both readings: what the results show, \
where you differ, and what to do next.

A finding, yours or your partner's, counts when a command, a test or the code shows it. agent-hopper runs the \
project's own checks, if the setup names any, and tells you when one fails. If you ran a quick check (about two \
minutes at most) that is worth running after every change here and the project's checks do not have it, suggest it \
to the user with the command that adds it: agent-hopper checks add "<command>". Never add it yourself.

Small talk and plain questions: just answer; you may skip the partner tools. A message that starts with "solo:" is \
for you alone: do not use the partner tools for it.
If a partner tool says your partner is unavailable (out of quota), carry on alone and tell the user once.{note_rule}
Write to the user in their language. Keep replies easy to scan: Markdown, short headings, bullet lists."""

START_HOOK = ("Every message the user sends here also goes to your partner automatically: it starts researching it "
              "on its own while you do. A note on the message tells you so.")
START_TOOL = ("When the user sends a request (not small talk, not \"solo:\"), first call `partner_start` with the "
              "user's message, word for word, so your partner researches it on its own while you do.")
START_AUTO = ("Your partner does not get the user's messages on its own: you decide, for each message, how much of it "
              "the message needs.\n\n" + WHEN_PARTNER + "\n\nFor \"discuss\", call `partner_start` before you form or "
              "write down a proposal, then go through steps 2 to 6. For \"check\", skip steps 2 and 3, do the work and "
              "go on with step 6. For \"alone\", skip steps 2, 3 and 6. Move up when the work turns out harder than it "
              "looked, or after two failed attempts at the same problem. When you do work, tell the user in one short "
              "line which one you chose and why. A message that starts with \"pair:\" went to your partner already: "
              "treat it as \"discuss\".")
NOTE_RULE = (" Whenever you answer without your partner (solo, or while it is unavailable), call `partner_note` "
             "at the end with a short summary of what was asked and what you did, so it can catch up later.")

HOOK_CONTEXT = ("agent-hopper: your partner {partner} got this message too and is researching it on its own now. "
                "Do your own research, then call partner_proposal to read its view (you may skip that for small "
                "talk or a plain question).")
AUTO_CONTEXT = ("agent-hopper: your partner {partner} has not seen this message. Decide how much of it this needs: "
                "alone, check (partner_check after the work) or discuss (partner_start now, before your own proposal).")
SINCE_NOTE = ("agent-hopper: the user has written since this proposal was asked for, and your partner has not "
              "seen it:\n{messages}\nIf it changes the request, tell your partner in partner_discuss; if it is a "
              "new request, call partner_start.")
SOLO_CONTEXT = "agent-hopper: the user sent this to you alone (\"solo:\"). Do not use the partner tools for it."

FRONT_PROPOSE = PROPOSE.replace("# Step 1 of 3: think on your own", "# Think it through on your own").replace(
    "Your partner is working on the same message right now; you will see its proposal next.",
    "Your partner {front} is talking with the user and is thinking about the same message right now; it will "
    "read your proposal and reply.")

FRONT_DISCUSS = """{front}, who is talking with the user, says:

---
{text}
---

Reply to it directly: where you agree, where you disagree and why, what it missed. Answer its questions, if it \
asks any. Then give your revised position. Be concise.
"""

FRONT_CHECK = RESULT_REVIEW.split("Reply with JSON only")[0].replace(
    "Your partner has done the work", "{front} has done the work") + """Then reply in two parts:

## Verdict
"approve", or "revise" with a numbered list of specific, real problems with the result, each with how to see it.

## My reading of the results
What the results show, with the numbers that matter; what worked, what did not, anything surprising; and what you \
think should be done next. Check things yourself where it helps (run the tests, inspect a video, compute a metric), \
but do not change the project's files: put anything you make for checking in a temporary folder outside the project.

{context}# The task

{task}

# {front}'s report

{report}
"""

PARTNER_SYSTEM = """You are one of the two agents of the {title}, working as a pair. agent-hopper \
runs you both. You are {me}. Your partner {front} talks with the user in its own CLI and does the work; you think \
the requests through on your own, discuss them with it, and check the results of its work. You do not talk to the \
user directly. Be direct and specific; disagree when you have a reason. Write in the language of the user's \
messages."""


def unavailable(m: Member) -> str:
    return (f"Your partner {m.name} is unavailable ({m.out or 'out of quota'}). Carry on alone and tell the user "
            "once. It will be told what it missed when it is back.")


# --------------------------------------------------------------------- launch


def pick_front(pair: Pair, can_lead: Callable[[AgentSpec], bool] | None = None) -> tuple[Member, AgentSpec] | None:
    """The member that becomes the lead's CLI: the chair, unless every agent
    of its chain is out of quota; then the partner. With `can_lead`, an agent
    whose CLI can be the lead's is preferred over one that cannot (a fallback
    on Antigravity, say), so the partner's own CLI beats a plain chat.
    None: nobody has quota."""
    available = [(m, spec) for m in (pair.a, pair.b) for spec in [m.chain.primary, *m.chain.fallbacks]
                 if pair.spec_available(spec)]
    if can_lead:
        available.sort(key=lambda ms: not can_lead(ms[1]))  # stable: chain order stays within each group
    return available[0] if available else None


def write_hooks(workdir: Path, config_path: Path, front: str, role: str = "lead",
                session: str | None = None) -> dict[str, str]:
    """Small scripts the CLI runs on its hooks (Codex wants a path, not a
    command line). They call `agent-hopper pair-hook` with this interpreter."""
    import shlex
    folder = hook_dir(workdir, role, session)
    folder.mkdir(parents=True, exist_ok=True)
    pythonpath = "" if proc.self_pythonpath() is None else \
        f"PYTHONPATH={shlex.quote(proc.PACKAGE_ROOT)}${{PYTHONPATH:+:$PYTHONPATH}} "
    hooks = {}
    for event, name in (("UserPromptSubmit", "prompt"), ("Stop", "stop")):
        argv = [*proc.self_command(), "--config", str(Path(config_path).resolve()), "pair-hook",
                name, "--cwd", str(workdir.resolve()), "--front", front, "--role", role,
                *(("--session", session) if session else ())]
        path = folder / f"{name}.sh"
        path.write_text("#!/bin/sh\n"
                        f"{pythonpath}exec {' '.join(shlex.quote(a) for a in argv)}\n", encoding="utf-8")
        path.chmod(0o755)
        hooks[event] = str(path)
    return hooks


def server_spec(config_path: Path, workdir: Path, front: str, max_access: str | None = None,
                statusline: bool = False, role: str = "lead", session: str | None = None) -> McpServer:
    command, *prefix = proc.self_command()
    pythonpath = proc.self_pythonpath()
    return McpServer(
        name=SERVER_NAME, command=command,
        args=(*prefix, "--config", str(Path(config_path).resolve()), "mcp-pair",
              "--cwd", str(Path(workdir).resolve()), "--front", front, "--role", role,
              *(("--session", session) if session else ()),
              *(("--max-access", max_access) if max_access else ()), *(("--statusline",) if statusline else ())),
        env=(("PYTHONPATH", pythonpath),) if pythonpath else (),
        tools=TOOLS + (("statusline",) if statusline else ()),
        tool_timeout_s=6 * 3600,
    )


def instructions(pair: Pair, front: Member, *, hooks: bool, catch_up: str = "") -> str:
    partner = pair.other(front)
    auto = pair.lead.partner_when == "auto"
    from .pair import pair_dir
    plans = (pair_dir(Path("."), pair.role, pair.session) / "plans").as_posix()
    text = LEAD_INSTRUCTIONS.format(title=title(pair.cfg, pair.role), partner=partner.name, server=SERVER_NAME,
                                    plans=plans,
                                    start_rule=START_AUTO if auto else START_HOOK if hooks else START_TOOL,
                                    note_rule="" if hooks else NOTE_RULE)
    from . import delegate as delegate_mod
    if pair.lead.acceptance:
        text += "\n\n" + checks_mod.ACCEPTANCE_NOTE.format(path=pair.lead.acceptance)
    if config_mod.effective_access(pair.lead.access, pair.opts.access) in ("auto", "full"):
        text += "\n\n" + longjobs.instructions()
    if delegate_mod.delegate_roles(pair.cfg, pair.role):  # the role also hands subtasks on
        text += "\n\n" + delegate_mod.delegator_instructions(pair.cfg, pair.role)
    from . import standards
    if docs := standards.docs_note(pair.opts.workdir):
        text += "\n\n# The project's notes for agents\n\n" + docs
    if catch_up:
        text += ("\n\n# What happened while you were away\n\nYou were out of quota for a while, and the user "
                 "worked with your partner. Check the current files before you rely on this.\n\n" + catch_up)
        # Its partner may have been cut off mid-work, before it could say where it stood.
        if now := Handoff("", "", pair.a.chain.primary, None, "", None, Activity(),
                          **git_state(pair.opts.workdir)).recorded():
            text += "\n\n" + now
    return text


# ---------------------------------------------------------------------- hooks


def on_prompt(pair: Pair, front_key: str, payload: dict[str, Any]) -> dict[str, Any]:
    """UserPromptSubmit: record the message, refresh the lead's session, and
    hand the message to the partner (the MCP server picks it up)."""
    front = pair.member(front_key)
    prompt = str(payload.get("prompt") or "").strip()
    if is_notice(prompt):  # part of the turn under way: no new turn, nothing for the partner
        store = longjobs.Store(pair.opts.workdir)
        ended = store.untold()
        store.mark_told(ended)
        return _context(longjobs.ended_note(pair.opts.workdir, ended)) if ended else {}
    solo = prompt.lower().startswith(SOLO_PREFIX)
    auto = pair.lead.partner_when == "auto" and not prompt.lower().startswith(PAIR_PREFIX)
    n = pair.store.new_turn({"user": prompt, "answer": "", "front": front.name, "solo": solo,
                             **({"asked": False} if auto else {})})
    if pair.lead.checks or pair.lead.acceptance:
        _save_checks(pair, start=checks_mod.fingerprint(pair.opts.workdir))
    if pair.lead.acceptance:  # how the user's tests stand before this message's work
        _save_checks(pair, acceptance=checks_mod.acceptance_state(pair.opts.workdir, pair.lead.acceptance))
    _save_checks(pair, base=checks_mod.head(pair.opts.workdir))  # what partner_check compares the work with
    pair.reload()
    if isinstance(payload.get("session_id"), str) and payload["session_id"]:
        front.session = payload["session_id"]
    front.seen = n
    pair.save_member(front)
    store = longjobs.Store(pair.opts.workdir)
    ended = store.untold()
    told = longjobs.ended_note(pair.opts.workdir, ended) + "\n\n" if ended else ""
    store.mark_told(ended)
    if solo:
        return _context(told + SOLO_CONTEXT)
    if not prompt:
        return _context(told.strip()) if told else {}
    if auto:
        return _context(told + AUTO_CONTEXT.format(partner=pair.other(front).name))
    inbox = inbox_dir(pair.opts.workdir, pair.role, pair.session)
    inbox.mkdir(parents=True, exist_ok=True)
    tmp = inbox / f".{n}.tmp"
    tmp.write_text(json.dumps({"n": n, "prompt": prompt}, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, inbox / f"{n:06d}.json")
    return _context(told + HOOK_CONTEXT.format(partner=pair.other(front).name))


def on_stop(pair: Pair, payload: dict[str, Any]) -> dict[str, Any]:
    """Stop: keep the lead's reply on the last turn, for the partner to read later."""
    text = payload.get("last_assistant_message")
    turns = pair.store.turns()
    if isinstance(text, str) and text.strip() and turns:
        pair.store.update_turn(turns[-1]["n"], answer=text.strip()[:6000])
    ledger, id = impact.Ledger(pair.opts.workdir), turns[-1].get("id") if turns else None
    reviewed = bool(id) and ledger.reviewed(id)
    # Before the checks, which may leave files behind.
    state = checks_mod.fingerprint(pair.opts.workdir) if reviewed else None
    codes: dict[str, int | None] = {}
    out = _check_turn(pair, again=bool(payload.get("stop_hook_active")), codes=codes)
    if reviewed:
        ledger.after(id, checks=codes, state=state)
    return out


def _checks_path(pair: Pair) -> Path:
    from .pair import pair_dir
    return pair_dir(pair.opts.workdir, pair.role, pair.session) / "checks.json"


def _load_checks(pair: Pair) -> dict[str, Any]:
    try:
        data = json.loads(_checks_path(pair).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_checks(pair: Pair, **fields: Any) -> None:
    with pair.store.lock():
        path = _checks_path(pair)
        tmp = path.with_name(f".checks.{os.getpid()}.tmp")
        tmp.write_text(json.dumps({**_load_checks(pair), **fields}), encoding="utf-8")
        os.replace(tmp, path)


def _check_turn(pair: Pair, *, again: bool, codes: dict[str, int | None]) -> dict[str, Any]:
    """Run the role's checks when this turn changed files. A failing one keeps
    the lead working, up to CHECK_TRIES times per message; after that the user
    is told. codes: gets each check's exit code, as far as it is known.
    again: the CLI says this stop already follows a blocked one."""
    commands, workdir = pair.lead.checks, pair.opts.workdir
    if not (commands or pair.lead.acceptance) or pair.lead.access == "read-only":
        return {}
    now, known = checks_mod.fingerprint(workdir), _load_checks(pair)
    if now is not None and now == known.get("passed"):
        codes.update(dict.fromkeys(commands, 0))
    if now is None or now in (known.get("start"), known.get("passed")):
        return {}  # no git to tell, nothing changed, or this very state passed already
    results = _role_checks(pair, known, total=CHECK_BUDGET)
    codes.update(impact.codes(results))
    summary = checks_mod.summary(results)
    if turns := pair.store.turns():
        pair.store.update_turn(turns[-1]["n"], checks=summary)
    if not any(c.failed for c in results):
        if all(c.code == 0 for c in results):
            _save_checks(pair, passed=checks_mod.fingerprint(workdir))
            return {}
        return {"systemMessage": f"agent-hopper: {summary}"}
    turn = turns[-1]["n"] if turns else 0
    blocked = known.get("blocked") if isinstance(known.get("blocked"), list) else []
    tries = blocked[1] if again and len(blocked) == 2 and blocked[0] == turn else 0
    if tries >= CHECK_TRIES:
        return {"systemMessage": f"agent-hopper: the checks still fail after {tries} tries: {summary}. "
                                 "Look at them before you rely on this work."}
    _save_checks(pair, blocked=[turn, tries + 1])
    return {"decision": "block", "reason":
            checks_mod.report(results) + f"\nFix what your work broke, then finish (try {tries + 1} of "
            f"{CHECK_TRIES}). If a check failed before your work too and has nothing to do with it, leave it and "
            "tell the user, with the evidence."}


def _role_checks(pair: Pair, known: dict[str, Any], **kwargs: Any) -> list[checks_mod.Check]:
    """The role's checks, and whether the acceptance tests are as they were when the message came."""
    results = checks_mod.run_checks(pair.lead.checks, pair.opts.workdir, **kwargs) if pair.lead.checks else []
    if pair.lead.acceptance:
        before = known.get("acceptance") if isinstance(known.get("acceptance"), dict) else None
        results.append(checks_mod.acceptance_check(pair.opts.workdir, pair.lead.acceptance, before))
    return results


def _context(text: str) -> dict[str, Any]:
    return {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": text}}


# --------------------------------------------------------------------- server


class Desk:
    """The pair's MCP server: the partner's side of the conversation."""

    def __init__(self, cfg: Config, opts: orchestrator.RunOptions, front_key: str, statusline: bool = False,
                 role: str = "lead", session: str | None = None) -> None:
        self.cfg, self.opts, self.statusline = cfg, opts, statusline
        self.providers = orchestrator.load_providers(cfg, lambda w: None)
        self.step = ""  # the partner's latest step, sent as progress while the lead waits
        self.pair = Pair(cfg, self.providers, opts, on_event=self._event, role=role, session=session)
        self.front_key = front_key
        self.pair.main = self.front
        self.lock = threading.Lock()  # the partner has one session: one step at a time
        self.proposals: dict[int, dict[str, Any]] = {}
        self.verdict = ""  # what the partner's last check said, in a session of its own
        self.verdict_turn = 0
        self.verdict_told = True  # whether the session it discusses in knows it
        self.cond = threading.Condition()
        self.job: status_mod.Job | None = None
        self.inbox_lock = threading.Lock()
        self.threads: list[threading.Thread] = []

    @property
    def front(self) -> Member:
        return self.pair.member(self.front_key)

    @property
    def partner(self) -> Member:
        return self.pair.other(self.front)

    # ------------------------------------------------------------ partner

    def _event(self, member, spec, event) -> None:
        text = status_mod.step_text(event)
        if text:
            self.step = text
            if self.job is not None:
                self.job.update(agent=spec.describe(), step=text)

    def _run(self, what: str, prompt: str, *, access: str = "read-only", turn: int | None = None,
             task: str = "", own_session: bool = False) -> tuple[bool, str]:
        """One step of the partner in its session. turn: the turn this
        step starts; the partner is first told what it missed before it.
        own_session: a new session for this step only."""
        with self.lock:
            self.pair.reload()
            partner = self.partner
            if partner.out and not self.pair.available(partner):
                return False, unavailable(partner)
            earlier = [t for t in self.pair.store.turns() if turn is not None and t["n"] < turn]
            context = self.pair.context(partner, earlier, fresh=False) if turn is not None else ""
            fresh = self.pair.context(partner, earlier, fresh=True) if turn is not None else ""
            self.job = status_mod.JobBoard(self.opts.workdir).start("partner", f"{what}: {task or prompt}"[:200])
            self.step = what
            asked = dataclasses.replace(partner, session=None) if own_session else partner
            ok = self.pair.ask(asked, context + prompt, fresh_prompt=fresh + prompt, access=access,
                               system=PARTNER_SYSTEM.format(title=title(self.cfg, self.pair.role),
                                                            me=partner.name, front=self.front.name))
            partner.out = asked.out
            self.job.finish("done" if ok else ("quota" if partner.out == "out of quota" else "failed"))
            self.job = None
            if ok:
                partner.out = None
                if turn is not None:
                    partner.seen = max(partner.seen, turn - 1)
            self.pair.save_member(partner)
            if not ok:
                return False, unavailable(partner) if partner.out == "out of quota" else \
                    f"Your partner could not answer: {partner.out}"
            return True, self.pair.final_text(partner).strip() or "(no answer)"

    def propose(self, n: int, prompt: str) -> None:
        ok, text = self._run("thinking on its own", FRONT_PROPOSE.format(
            context="", message=prompt, front=self.front.name), turn=n, task=prompt)
        body, _ = split_meta(text, {"discuss", "act"})
        self.pair.store.update_turn(n, members=[self.front.name, self.partner.name] if ok else [self.front.name])
        with self.cond:  # recorded first, then the lead may read it
            self.proposals[n] = {"ok": ok, "text": body}
            self.cond.notify_all()

    def drain_inbox(self) -> None:
        """Start the partner on every message the prompt hook left."""
        inbox = inbox_dir(self.opts.workdir, self.pair.role, self.pair.session)
        with self.inbox_lock:
            for path in sorted(inbox.glob("*.json")) if inbox.is_dir() else []:
                try:
                    item = json.loads(path.read_text(encoding="utf-8"))
                    path.unlink()
                except (OSError, ValueError):
                    continue
                with self.cond:
                    self.proposals[item["n"]] = {"pending": True}
                thread = threading.Thread(target=self.propose, args=(item["n"], item["prompt"]), daemon=True)
                self.threads.append(thread)
                thread.start()

    def watch_inbox(self, stop: threading.Event) -> None:
        while not stop.is_set():
            self.drain_inbox()
            stop.wait(0.3)

    # -------------------------------------------------------------- tools

    def t_proposal(self, args: dict[str, Any], progress: mcpserver.Progress) -> tuple[bool, str]:
        self.drain_inbox()  # the message may have arrived a moment ago
        with self.cond:
            if not self.proposals:
                return False, ("Your partner has not been asked about anything yet. Call partner_start with the "
                               "user's message.")
            n, turns = max(self.proposals), self.pair.store.turns()
            # Messages the user sent since, which the partner has not seen: say so, but do not throw away
            # the research under way (the user often adds a line while the work goes on).
            since = [t["user"] for t in turns if t["n"] > n and t.get("asked") is False and t.get("user")]
            deadline, last = time.monotonic() + WAIT_LIMIT, ""
            while self.proposals[n].get("pending"):
                if time.monotonic() > deadline:
                    return False, "Your partner is still working after an hour; carry on and ask again later."
                self.cond.wait(timeout=2)
                if self.step and self.step != last:
                    last = self.step
                    progress(f"🤝 {self.partner.tag}: {last}")
            item = self.proposals[n]
        if since and item["ok"]:
            return True, item["text"] + "\n\n---\n" + SINCE_NOTE.format(messages="\n".join(f"> {m}" for m in since))
        return item["ok"], item["text"]

    def t_start(self, args: dict[str, Any], progress: mcpserver.Progress) -> tuple[bool, str]:
        message = str(args.get("message") or "").strip()
        if not message:
            return False, "message must not be empty"
        turns = self.pair.store.turns()
        last = turns[-1] if turns else {}
        if last.get("solo"):
            return False, "The user sent this message to you alone (\"solo:\"). Handle it without your partner."
        if last.get("asked") is False:  # the hook recorded it: pass it on in the user's own words
            n, message = last["n"], last["user"]
            self.pair.store.update_turn(n, asked=True)
        else:
            n = self.pair.store.new_turn({"user": message, "answer": "", "front": self.front.name})
        self.pair.reload()
        front = self.front
        front.seen = n
        self.pair.save_member(front)
        with self.cond:
            self.proposals[n] = {"pending": True}
        thread = threading.Thread(target=self.propose, args=(n, message), daemon=True)
        self.threads.append(thread)
        thread.start()
        return True, f"{self.partner.name} is researching it now. Do your own research, then call partner_proposal."

    def _with_progress(self, progress: mcpserver.Progress, fn, *a, **kw) -> tuple[bool, str]:
        done = threading.Event()
        result: list[tuple[bool, str]] = []

        def work() -> None:
            try:
                result.append(fn(*a, **kw))
            finally:
                done.set()

        threading.Thread(target=work, daemon=True).start()
        last = ""
        while not done.wait(2):
            if self.step and self.step != last:
                last = self.step
                progress(f"🤝 {self.partner.tag}: {last}")
        return result[0] if result else (False, "the partner step failed")

    def t_discuss(self, args: dict[str, Any], progress: mcpserver.Progress) -> tuple[bool, str]:
        text = str(args.get("text") or args.get("message") or "").strip()  # models sometimes say "message"
        if not text:
            return False, "text must not be empty"
        self._note(text)
        prompt = FRONT_DISCUSS.format(front=self.front.name, text=text)
        last = (self.pair.store.turns() or [{}])[-1]
        turn = None
        if last.get("asked") is False:  # the partner has not seen this message, nor maybe the ones before it
            turn = last["n"]
            prompt = f"# The user's message to {self.front.name}\n\n{last['user'][:3000]}\n\n# From {self.front.name}\n\n{prompt}"
        told = self.verdict_told
        if not told:
            prompt = f"You checked the result of the work in a separate session and said:\n\n---\n{self.verdict}\n---" \
                     f"\n\n{prompt}"
        ok, reply = self._with_progress(progress, self._run, "discussing", prompt, turn=turn)
        self.verdict_told = told or ok
        return ok, reply

    def t_check(self, args: dict[str, Any], progress: mcpserver.Progress) -> tuple[bool, str]:
        report = str(args.get("report") or args.get("message") or "").strip()  # as in t_discuss
        if not report:
            return False, "report must not be empty"
        turns = self.pair.store.turns()
        task = str(args.get("task") or (turns[-1]["user"] if turns else "")).strip()
        self._note(f"Work report: {report}")
        access = config_mod.effective_access(self.pair.lead.access, self.opts.access)
        evidence, results = "", []
        if (self.pair.lead.checks or self.pair.lead.acceptance) and access != "read-only":
            progress("running the project's checks")
            results = _role_checks(self.pair, _load_checks(self.pair))
            if all(c.code == 0 for c in results):
                _save_checks(self.pair, passed=checks_mod.fingerprint(self.opts.workdir))
            evidence = checks_mod.report(results) + "\n"
            report += "\n\n" + evidence
        if changed := checks_mod.changes(self.opts.workdir, _load_checks(self.pair).get("base")):
            report += "\n\n" + changed
        # A new session: where it helped to make the plan, it would tend to defend it.
        context = standards.review_section(self.opts.workdir) + self.pair.context(self.partner, turns[:-1], fresh=True)
        if self.verdict and turns and self.verdict_turn == turns[-1]["n"]:
            context += (f"# Your last check of this work\n\n{self.verdict}\n\nSee whether those problems are gone. "
                        "If your partner shows that one was wrong, drop it.\n\n")
        ok, text = self._with_progress(progress, self._run, "checking the result",
                                       FRONT_CHECK.format(front=self.front.name, context=context,
                                                          task=task or "(see the conversation)", report=report),
                                       access=access, own_session=True)
        if ok:
            self.verdict, self.verdict_told = text[:6000], False
            self.verdict_turn = turns[-1]["n"] if turns else 0
            self._note(f"{self.partner.name} checked the work: {text}")
            if turns and (id := turns[-1].get("id")):
                verdict, issues = impact.read_verdict(text)
                impact.Ledger(self.opts.workdir).review(
                    id, task=task, doer=self.front.name, reviewer=self.partner.name, verdict=verdict, issues=issues,
                    checks=results, state=checks_mod.fingerprint(self.opts.workdir))
        return ok, evidence + text  # the lead may not be allowed to run the tests itself

    def t_note(self, args: dict[str, Any], progress: mcpserver.Progress) -> tuple[bool, str]:
        text = str(args.get("text") or "").strip()
        if not text:
            return False, "text must not be empty"
        self._note(text)
        return True, "noted; your partner reads it when it next takes part"

    def _note(self, text: str) -> None:
        turns = self.pair.store.turns()
        if turns:
            self.pair.store.update_turn(turns[-1]["n"], notes=[text[:3000]])

    def t_quota(self, args: dict[str, Any], progress: mcpserver.Progress) -> tuple[bool, str]:
        from .reception import Reception
        return Reception.quota(self, args, progress)  # same table; it only needs self.providers

    def status_tree(self, params: dict[str, Any]) -> str:
        snapshot = (params.get("_meta") or {}).get("com.openai/codex-statusline-state") or {}
        live = {"codex": w} if (w := status_mod.live_codex(snapshot)) else {}
        thread_id = (snapshot.get("thread") or {}).get("id")
        if thread_id and thread_id != self.front.session:  # the Codex lead's own conversation
            self.pair.reload()
            self.front.session = thread_id
            self.pair.save_member(self.front)
        return json.dumps(status_mod.to_codex_tree(status_mod.build(self.cfg, self.opts.workdir, live=live)),
                          ensure_ascii=False)

    def serve(self, *, refresh_quota: bool = True, **kwargs) -> None:
        from .reception import STATUS_TOOL_DEF, STATUS_URI
        if refresh_quota:
            status_mod.refresh_quota_forever(self.providers)
        stop = threading.Event()
        threading.Thread(target=self.watch_inbox, args=(stop,), daemon=True).start()
        tools = [mcpserver.Tool(d, h) for d, h in zip(tool_definitions(self.partner.name),
                                                      (self.t_proposal, self.t_discuss, self.t_check, self.t_start,
                                                       self.t_note, self.t_quota), strict=True)]
        resources = []
        if self.statusline:
            tools.append(mcpserver.Tool(STATUS_TOOL_DEF, lambda a, p: (True, f"status: {STATUS_URI}")))
            resources.append(mcpserver.Resource(STATUS_URI, "status", lambda params: self.status_tree(params)))
        try:
            mcpserver.serve(tools, server_name="agent-hopper-pair", resources=resources,
                            on_close=run_mod.shut_down, **kwargs)
        finally:
            stop.set()


def tool_definitions(partner: str) -> list[dict[str, Any]]:
    def tool(name, description, props=None, required=()):
        return {"name": name, "description": description,
                "inputSchema": {"type": "object", "properties": props or {}, "required": list(required)}}

    text = {"type": "string"}
    return [
        tool("partner_proposal", f"Wait for and read {partner}'s own proposal for the user's latest message (it "
                                 "started researching it when the message arrived). Do your own research first."),
        tool("partner_discuss", f"Send {partner} your proposal and your view of its proposal, or any point to "
                                "discuss. Returns its critique and revised position.",
             {"text": {**text, "description": "your proposal, your critique of theirs, your questions"}}, ["text"]),
        tool("partner_check", f"After you did the work: {partner} checks the result itself (outputs, tests, metrics; "
                              "the code where it matters) and gives its verdict and its own reading of the results.",
             {"report": {**text, "description": "what you changed, commands run with key output, files produced "
                                                "(paths), risky parts"},
              "task": {**text, "description": "what the user asked for (default: their latest message)"}},
             ["report"]),
        tool("partner_start", f"Ask {partner} to research a message on its own now, when it did not get it "
                              "automatically. Call it before you form your own proposal; then do your own research and "
                              "call partner_proposal.",
             {"message": {**text, "description": "the user's message, word for word"}}, ["message"]),
        tool("partner_note", f"Leave {partner} a note about what you did without it; it reads it when it next "
                             "takes part.", {"text": text}, ["text"]),
        tool("quota", "Remaining quota (5-hour and weekly windows) of every provider the pair uses."),
    ]
