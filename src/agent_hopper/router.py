"""The receptionist: a cheap agent that reads the user's request and picks the
role that should do it. Only requests from the user go through it; a role that
splits work delegates directly (see delegate.py).
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from . import config as config_mod
from .providers.base import Provider

ROUTER_PROMPT = """You are the receptionist of a team of AI agents. Read the request below and decide \
which agent should handle it. Do not do the work yourself.

Agents:
{roles}

Choose the agent whose job fits the request best. Work that needs understanding a problem, design \
decisions, several steps or splitting into subtasks goes to the strongest fitting agent; a cheaper one only \
when the request is clearly within its reach. When unsure, choose `{default}`.

Reply with JSON only, no other text:
{{"role": "<one of: {names}>", "reason": "<one short sentence>"}}

# Request

{request}
"""


@dataclass(frozen=True)
class Route:
    role: str
    reason: str
    by_receptionist: bool  # False when the default was used


def available_roles(cfg: config_mod.Config) -> list[str]:
    return cfg.work_roles()


def router_prompt(cfg: config_mod.Config, request: str) -> str:
    roles = available_roles(cfg)
    described = "\n".join(f"- {r}: {cfg.roles[r].about} ({cfg.roles[r].primary.describe()})" for r in roles)
    return ROUTER_PROMPT.format(roles=described, names=", ".join(roles), request=request.strip(),
                                default=cfg.default_role())


def parse_route(text: str, allowed: list[str]) -> tuple[str, str] | None:
    """Find {"role": ..., "reason": ...} in the receptionist's reply."""
    for match in re.finditer(r"\{[^{}]*\}", text or "", re.S):
        try:
            data = json.loads(match.group(0))
        except json.JSONDecodeError:
            continue
        role = str(data.get("role", "")).strip().lower()
        if role in allowed:
            return role, str(data.get("reason", "")).strip()
    return None


Notice = Callable[[str], None]


def route(cfg: config_mod.Config, request: str, providers: dict[str, Provider], *, workdir: Path,
          timeout: float = 180.0, on_notice: Notice | None = None) -> Route:
    from .handover import HandoverRunner

    notice = on_notice or (lambda text: None)
    allowed = available_roles(cfg)
    default = cfg.default_role() or ""
    if config_mod.RECEPTIONIST not in cfg.roles:
        return Route(default, "no receptionist configured", False)
    if len(allowed) == 1:
        return Route(allowed[0], "only one role configured", False)

    runner = HandoverRunner(cfg.roles[config_mod.RECEPTIONIST], cfg.handover, providers, workdir=workdir,
                            access="read-only", timeout=timeout, on_notice=notice, safety=cfg.safety)
    chain = runner.run(router_prompt(cfg, request))
    # The receptionist's own handover notes are noise for the user's project.
    for path in chain.handoffs:
        path.unlink(missing_ok=True)
    parsed = parse_route(chain.final_text, allowed) if chain.ok else None
    if parsed is None:
        why = "the receptionist could not decide" if chain.ok else "the receptionist is unavailable"
        return Route(default, why, False)
    return Route(parsed[0], parsed[1], True)
