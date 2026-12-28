"""What could a second model add to the lead? Answered from published results: no model is run.

    python3 benchmarks/published.py
    python3 benchmarks/published.py --list
    python3 benchmarks/published.py --lead claude-opus-5.6_xhigh --partner gpt-6.3-astra_xhigh

SWE-Bench-ProMax V2 (swe-bench-promax/SWE-Bench-ProMax-Trajectories on Hugging Face) publishes
three independent runs per model on the same 80 large refactoring tasks. This compares them task
by task. The models never worked together there, so it does not measure agent-hopper. See README.md
in this folder.
"""

from __future__ import annotations

import argparse
import csv
import json
import urllib.request
from collections.abc import Iterable

DATASET = "swe-bench-promax/SWE-Bench-ProMax-Trajectories"

Runs = dict[str, dict[int, bool]]  # task -> run number -> solved


def group(rows: Iterable[tuple[str, int, int | None]]) -> Runs:
    """Runs by task. A run without a saved result is left out."""
    runs: Runs = {}
    for task, run, resolved in rows:
        if resolved is not None:
            runs.setdefault(task, {})[run] = bool(resolved)
    return runs


def _mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def compare(lead: Runs, partner: Runs) -> dict[str, float | int | None]:
    """Shares over the tasks both models have. Every lead run is paired with every partner run of
    the same task, and with the lead's other runs: a second try is what a partner has to beat."""
    tasks = sorted(lead.keys() & partner.keys())
    mixed = [[(a, b) for a in lead[t].values() for b in partner[t].values()] for t in tasks]
    again = [[(a, b) for i, a in lead[t].items() for j, b in lead[t].items() if i != j] for t in tasks]

    def rescued(groups: list[list[tuple[bool, bool]]]) -> float | None:
        return _mean([b for pairs in groups for a, b in pairs if not a])

    def either(groups: list[list[tuple[bool, bool]]]) -> float | None:
        return _mean([sum(a or b for a, b in pairs) / len(pairs) for pairs in groups if pairs])

    return {
        "tasks": len(tasks),
        "lead": _mean([sum(lead[t].values()) / len(lead[t]) for t in tasks]),
        "partner": _mean([sum(partner[t].values()) / len(partner[t]) for t in tasks]),
        "rescued_by_retry": rescued(again),
        "rescued_by_partner": rescued(mixed),
        "either_retry": either(again),
        "either_partner": either(mixed),
    }


def report(lead: str, partner: str, res: dict[str, float | int | None]) -> str:
    def pct(key: str) -> str:
        return "-" if res[key] is None else f"{res[key]:.1%}"

    return "\n".join([
        f"Lead {lead}, partner {partner}: {res['tasks']} tasks",
        "",
        "| | Solved |",
        "|---|---|",
        f"| Lead alone | {pct('lead')} |",
        f"| Partner alone | {pct('partner')} |",
        f"| At least one of two lead runs | {pct('either_retry')} |",
        f"| At least one of a lead and a partner run | {pct('either_partner')} |",
        "",
        f"When a lead run failed, another lead run solved the task {pct('rescued_by_retry')} of the time, "
        f"a partner run {pct('rescued_by_partner')}.",
        "",
        "The runs were independent. 'At least one' assumes the right one is always picked, so read it as a rough",
        "ceiling, not as what agent-hopper reaches.",
    ])


def differences(lead: Runs, partner: Runs) -> str:
    """The tasks where one model solved at least two thirds of its runs and the other at most one third."""
    lines: dict[bool, list[str]] = {True: [], False: []}
    for t in sorted(lead.keys() & partner.keys()):
        a, b = list(lead[t].values()), list(partner[t].values())
        low, high = sorted((sum(a) / len(a), sum(b) / len(b)))
        if low <= 1 / 3 and high >= 2 / 3:
            lines[sum(b) * len(a) > sum(a) * len(b)].append(
                f"- {t}: lead {sum(a)} of {len(a)}, partner {sum(b)} of {len(b)}")
    return "\n".join([f"Partner clearly better on {len(lines[True])} tasks:", *lines[True], "",
                      f"Lead clearly better on {len(lines[False])} tasks:", *lines[False], "",
                      "A clear difference can be a guess the hidden tests reward, not skill: see README.md."])


def fetch() -> tuple[str, dict[str, Runs]]:
    """The dataset's current revision, and the runs of every configuration (model_effort) in it."""
    with urllib.request.urlopen(f"https://huggingface.co/api/datasets/{DATASET}", timeout=60) as res:
        revision = json.load(res)["sha"]
    url = f"https://huggingface.co/datasets/{DATASET}/resolve/{revision}/manifest.csv"
    with urllib.request.urlopen(url, timeout=60) as res:
        text = res.read().decode("utf-8")
    rows: dict[str, list[tuple[str, int, int | None]]] = {}
    for row in csv.DictReader(text.splitlines()):
        solved = int(row["passed"]) if row["passed"] in ("0", "1") else None
        rows.setdefault(row["configuration"], []).append((row["instance_id"], int(row["round"]), solved))
    return revision, {name: group(r) for name, r in sorted(rows.items())}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--list", action="store_true", help="show the models that have published results")
    parser.add_argument("--lead", default="claude-opus-5.6_medium", help="default: %(default)s")
    parser.add_argument("--partner", default="gpt-6.3-astra_medium", help="default: %(default)s")
    args = parser.parse_args(argv)
    revision, runs = fetch()
    if args.list:
        print("\n".join(runs))
        return 0
    if unknown := [m for m in (args.lead, args.partner) if m not in runs]:
        parser.error(f"no published results for {', '.join(unknown)}; --list shows the models there are")
    lead, partner = runs[args.lead], runs[args.partner]
    print(report(args.lead, args.partner, compare(lead, partner)))
    print(f"\n{differences(lead, partner)}\n\nSource: {DATASET}, revision {revision[:12]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
