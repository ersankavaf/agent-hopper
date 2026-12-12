"""Discovers provider plugins.

Providers come from the `agent_hopper.providers` entry-point group. The
built-in Claude and Codex providers are registered there too (pyproject.toml),
so they are loaded exactly like third-party plugins. `register()` adds a
provider at runtime, which is handy for tests and local experiments.
"""

from __future__ import annotations

import warnings
from importlib.metadata import entry_points

from .providers.base import API_VERSION, Provider

ENTRY_POINT_GROUP = "agent_hopper.providers"

# Used when agent-hopper runs from a source checkout without being installed,
# so entry points are not available.
_BUILTINS = {
    "claude": "agent_hopper.providers.claude:ClaudeProvider",
    "codex": "agent_hopper.providers.codex:CodexProvider",
    "qwen": "agent_hopper.providers.qwen:QwenProvider",
    "antigravity": "agent_hopper.providers.antigravity:AntigravityProvider",
    "muse": "agent_hopper.providers.muse:MuseProvider",
}

_runtime: dict[str, type[Provider]] = {}


class ProviderLoadError(Exception):
    pass


def register(cls: type[Provider]) -> type[Provider]:
    """Register a provider class at runtime. Usable as a decorator."""
    _validate(cls, origin="register()")
    _runtime[cls.name] = cls
    return cls


def unregister(name: str) -> None:
    _runtime.pop(name, None)


def _import(target: str) -> type[Provider]:
    module_name, _, attr = target.partition(":")
    module = __import__(module_name, fromlist=[attr])
    return getattr(module, attr)


def _validate(cls: object, *, origin: str) -> None:
    if not (isinstance(cls, type) and issubclass(cls, Provider)):
        raise ProviderLoadError(f"{origin}: {cls!r} is not a Provider subclass")
    for attr in ("name", "display_name"):
        if not getattr(cls, attr, None):
            raise ProviderLoadError(f"{origin}: {cls.__name__} has no '{attr}'")
    if cls.api_version > API_VERSION:
        raise ProviderLoadError(
            f"{origin}: {cls.__name__} needs plugin API v{cls.api_version}, "
            f"this agent-hopper supports up to v{API_VERSION}; upgrade agent-hopper"
        )


def available() -> dict[str, type[Provider]]:
    """All known provider classes by name. Broken plugins are skipped with a
    warning instead of taking the whole tool down."""
    found: dict[str, type[Provider]] = {}

    sources: list[tuple[str, object]] = []  # (origin, loader)
    # Built-ins first, so they work from a source checkout too and a plugin
    # cannot silently take over a built-in name.
    for name, target in _BUILTINS.items():
        sources.append((f"built-in '{name}'", lambda t=target: _import(t)))
    builtin_targets = set(_BUILTINS.values())
    for ep in entry_points(group=ENTRY_POINT_GROUP):
        if ep.value in builtin_targets:  # our own registration of a built-in
            continue
        sources.append((f"entry point '{ep.name}' ({ep.value})", ep.load))

    for origin, load in sources:
        try:
            cls = load()  # type: ignore[operator]
            _validate(cls, origin=origin)
        except Exception as exc:  # a bad plugin must not break the others
            warnings.warn(f"skipping provider {origin}: {exc}", stacklevel=2)
            continue
        if cls.name in found:
            warnings.warn(f"duplicate provider name '{cls.name}' from {origin}; keeping the first", stacklevel=2)
            continue
        found[cls.name] = cls

    found.update(_runtime)
    return dict(sorted(found.items()))


def get(name: str) -> type[Provider]:
    providers = available()
    try:
        return providers[name]
    except KeyError:
        known = ", ".join(providers) or "none"
        raise ProviderLoadError(f"unknown provider '{name}' (known: {known})") from None
