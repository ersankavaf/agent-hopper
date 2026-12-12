"""Command line: `agent-hopper providers`, `agent-hopper quota`."""

from __future__ import annotations

import argparse
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from . import __version__, registry
from .quota import QuotaReport


def _human_delta(when: datetime, now: datetime) -> str:
    minutes = int((when - now).total_seconds() // 60)
    if minutes < 0:
        return "passed"
    days, rem = divmod(minutes, 1440)
    hours, mins = divmod(rem, 60)
    if days:
        return f"in {days}d {hours}h"
    if hours:
        return f"in {hours}h {mins:02d}m"
    return f"in {mins}m"


def _format_reset(when: datetime | None, now: datetime) -> str:
    if when is None:
        return "?"
    local = when.astimezone()
    stamp = local.strftime("%H:%M") if local.date() == now.astimezone().date() else local.strftime("%b %d %H:%M")
    return f"{stamp} ({_human_delta(when, now)})"


def _bar(used: float, width: int = 10) -> str:
    filled = round(used * width)
    return "#" * filled + "." * (width - filled)


def _print_table(reports: list[QuotaReport]) -> None:
    now = datetime.now(timezone.utc)
    rows = [("PROVIDER", "WINDOW", "USED", "", "RESETS", "")]
    for rep in reports:
        if not rep.ok:
            rows.append((rep.provider, "-", "-", "", "-", f"ERROR: {rep.error}"))
            continue
        for i, w in enumerate(rep.windows):
            note = "BLOCKED" if rep.blocked and i == 0 else ""
            rows.append((rep.provider if i == 0 else "", w.label, f"{w.used * 100:.0f}%",
                         _bar(w.used), _format_reset(w.resets_at, now), note))
    widths = [max(len(r[c]) for r in rows) for c in range(len(rows[0]) - 1)]
    for r in rows:
        print("  ".join(cell.ljust(widths[c]) for c, cell in enumerate(r[:-1])) + ("  " + r[-1] if r[-1] else ""))


def cmd_providers(args: argparse.Namespace) -> int:
    providers = registry.available()
    if args.json:
        print(json.dumps([{"name": n, "display_name": c.display_name, "installed": c().is_installed(),
                           "module": c.__module__} for n, c in providers.items()], indent=2))
        return 0
    for name, cls in providers.items():
        mark = "installed" if cls().is_installed() else "not installed"
        print(f"{name:<10} {cls.display_name:<22} {mark}")
    return 0


def cmd_quota(args: argparse.Namespace) -> int:
    available = registry.available()
    names = args.providers or [n for n, c in available.items() if c().is_installed()]
    if not names:
        print("no installed providers found (try: agent-hopper providers)", file=sys.stderr)
        return 1

    instances = []
    for name in names:
        try:
            instances.append(registry.get(name)())
        except registry.ProviderLoadError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2

    with ThreadPoolExecutor(max_workers=len(instances)) as pool:
        reports = list(pool.map(lambda p: p.read_quota(allow_spend=args.allow_spend), instances))

    if args.json:
        print(json.dumps([r.to_dict() for r in reports], indent=2))
    else:
        _print_table(reports)
        if args.verbose:
            for r in reports:
                print(f"  {r.provider}: source = {r.source}")
    return 0 if any(r.ok for r in reports) else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agent-hopper", description=__doc__)
    parser.add_argument("--version", action="version", version=f"agent-hopper {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("providers", help="list provider plugins")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_providers)

    q = sub.add_parser("quota", help="show remaining quota per provider")
    q.add_argument("providers", nargs="*", help="provider names (default: every installed provider)")
    q.add_argument("--json", action="store_true", help="machine-readable output")
    q.add_argument("--allow-spend", action="store_true",
                   help="if no free method works, allow a tiny model call that costs a little quota")
    q.add_argument("-v", "--verbose", action="store_true", help="show where each number came from")
    q.set_defaults(func=cmd_quota)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
