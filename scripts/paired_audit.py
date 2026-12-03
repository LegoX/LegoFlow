#!/usr/bin/env python3
"""The audit's paired verdict: two checkpoints on the same sealed tasks, assignment by assignment.

A fine-tuned model is compared with the model it came from on the same tasks, so that what differs is the model and
not the tasks. From two efficiency reports (`efficiency_metrics.py`, one row an assignment) over the same tasks this
gives:

- who solved what: the tasks only the candidate solved (wins), only the baseline solved (losses), both, neither;
- pass@1 for each, their difference, and an interval from resampling whole repositories with a fixed seed: tasks of
  one repository are not independent drawings, so a repository is drawn as a unit, with replacement, each with a
  probability in proportion to how many audit tasks it holds; fewer than 100 resamplings make no interval;
- the cost per assignment and per solve for each, turns, input and output, and their ratios;
- a verdict fixed before any score: `positive` when the whole interval is above zero, `negative` when it is all
  below, and `inconclusive` otherwise. A point estimate alone never promotes anything.

General knowledge is checked the same way (`retention`): the paired change on fixed items, and whether the lower
bound of its interval stays above -3 points.

Usage:
  python3 scripts/paired_audit.py --candidate <metrics.json> --baseline <metrics.json> [--runs 2000] [--seed 7] [--out verdict.json]
  python3 scripts/paired_audit.py --knowledge <candidate.json> --knowledge-baseline <baseline.json>   # per-item accuracies
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import random
import sys
from pathlib import Path

SCHEMA = "legoflow.paired_audit.v1"
SUMMARY = "Two checkpoints on the same sealed tasks, assignment by assignment, with an interval drawn by repository."
COSTS = ("turns", "input_tokens", "output_tokens")
RETENTION_FLOOR = -3.0        # points: the paired lower bound of the knowledge change must stay above this
MIN_RUNS = 100                # fewer resamplings than these cannot place the 2.5% and 97.5% points of an interval

_DRAW = importlib.util.spec_from_file_location("seal_draw", Path(__file__).resolve().parent.parent / "blocks" / "evaluator" / "scripts" / "seal_draw.py")
assert _DRAW is not None and _DRAW.loader is not None
draw_tools = importlib.util.module_from_spec(_DRAW)
_DRAW.loader.exec_module(draw_tools)             # the one name for an issue's repository


def wilson(wins: int, of: int, z: float = 1.96) -> tuple[float, float]:
    """The Wilson interval for a proportion."""
    if not of:
        return 0.0, 0.0
    share = wins / of
    spread = z * (share * (1 - share) / of + z * z / (4 * of * of)) ** 0.5 / (1 + z * z / of)
    centre = (share + z * z / (2 * of)) / (1 + z * z / of)
    return (max(0.0, centre - spread), min(1.0, centre + spread))


def mean(rows: list[dict], key: str) -> float | None:
    return sum(float(row.get(key) or 0) for row in rows) / len(rows) if rows else None


def by_task(report: dict) -> dict[str, dict]:
    """The report's rows, one a task. A task held twice is refused: an assignment is one task attempted once, and a
    second row would be counted twice."""
    rows: dict[str, dict] = {}
    for row in report.get("rows") or []:
        if isinstance(row, dict) and row.get("task"):
            if str(row["task"]) in rows:
                raise ValueError(f"the report holds the task {row['task']} more than once")
            rows[str(row["task"])] = row
    return rows


def cost_of(rows: list[dict]) -> dict:
    """Turns, input and output per assignment (the mean over the assignments) and per solve (everything the
    assignments consumed over the number of solves, the failures included). A cost per solve is None when nothing
    was solved: a cost over nothing is undefined, never zero."""
    solved = [row for row in rows if row.get("solved")]

    def mean(group: list[dict], key: str) -> float | None:
        return sum(float(row.get(key) or 0) for row in group) / len(group) if group else None

    return {"assignment": {key: mean(rows, key) for key in COSTS},
            "solve": {key: (mean(rows, key) * len(rows) / len(solved) if rows and solved else None) for key in COSTS}}


def over(candidate: float | None, baseline: float | None) -> float | None:
    """Candidate over baseline; None where the baseline has no value (nothing solved) or is zero."""
    return candidate / baseline if candidate is not None and baseline else None


def ratio(candidate: dict, baseline: dict) -> dict:
    """Candidate over baseline for each cost."""
    return {key: over(candidate.get(key), baseline.get(key)) for key in candidate}


def compare(candidate: dict, baseline: dict, runs: int = 2000, seed: int = 7) -> dict:
    """The paired comparison of two efficiency reports over the same tasks. The interval resamples whole
    repositories, each drawn with a probability in proportion to how many tasks it holds: drawn with equal chances,
    a repository of forty losses would be outvoted by three of one win."""
    left, right = by_task(candidate), by_task(baseline)
    if set(left) != set(right):
        raise ValueError("the two reports must be over the same tasks")
    if runs < MIN_RUNS:
        raise ValueError(f"runs is a number of resamplings, at least {MIN_RUNS}")
    tasks = sorted(left)
    repositories: dict[str, list[str]] = {}
    for task in tasks:
        repositories.setdefault(draw_tools.repository_of(task), []).append(task)
    net_of = {task: int(bool(left[task].get("solved"))) - int(bool(right[task].get("solved"))) for task in tasks}
    wins = [task for task in tasks if net_of[task] == 1]
    losses = [task for task in tasks if net_of[task] == -1]
    solved = {"candidate": sum(1 for task in tasks if left[task].get("solved")),
              "baseline": sum(1 for task in tasks if right[task].get("solved"))}
    difference = (solved["candidate"] - solved["baseline"]) / len(tasks) if tasks else 0.0
    groups = sorted(repositories)
    sizes = [len(repositories[repo]) for repo in groups]
    chooser = random.Random(seed)
    drawn = []
    for _ in range(runs if tasks else 0):
        picked: list[str] = []
        while len(picked) < len(tasks):             # whole repositories, until as many tasks as the audit holds
            picked += repositories[chooser.choices(groups, sizes)[0]]
        drawn.append(sum(net_of[task] for task in picked) / len(picked))
    drawn.sort()
    interval = [drawn[int(0.025 * (runs - 1))], drawn[int(0.975 * (runs - 1))]] if drawn else [0.0, 0.0]
    verdict = "positive" if interval[0] > 0 else "negative" if interval[1] < 0 else "inconclusive"
    costs = {"candidate": cost_of(list(left.values())), "baseline": cost_of(list(right.values()))}
    both_solved = [task for task in tasks if left[task].get("solved") and right[task].get("solved")]
    joint = {name: {key: mean([rows[task] for task in both_solved], key) for key in COSTS} if both_solved else None
             for name, rows in (("candidate", left), ("baseline", right))}     # on the tasks both solved, each side's own
    rates = {name: {key: over(costs[name]["solve"][key], costs[name]["assignment"][key]) for key in COSTS}
             for name in costs}                # a solve's cost over an assignment's: how much more a solve spends
    return {"schema": SCHEMA, "tasks": len(tasks), "repositories": len(groups), "wins": len(wins), "losses": len(losses),
            "both": sum(1 for task in tasks if left[task].get("solved") and right[task].get("solved")),
            "neither": sum(1 for task in tasks if not left[task].get("solved") and not right[task].get("solved")),
            "pass_at_1": {name: (solved[name] / len(tasks) if tasks else 0.0) for name in ("candidate", "baseline")},
            "pass_at_1_interval": {name: list(wilson(solved[name], len(tasks))) for name in ("candidate", "baseline")},
            "difference": difference, "interval": interval, "success": verdict, "runs": runs, "seed": seed,
            "won_tasks": wins, "lost_tasks": losses, "cost": costs, "on_tasks_both_solved": joint,
            "solve_over_assignment": rates,
            "ratio": {name: ratio(costs["candidate"][name], costs["baseline"][name]) for name in ("assignment", "solve")}}


def retention(candidate: list[float], baseline: list[float], runs: int = 2000, seed: int = 7) -> dict:
    """The paired change in general knowledge, and whether its lower bound stays above the floor."""
    if len(candidate) != len(baseline) or not candidate:
        raise ValueError("the two accuracy lists hold the same items, at least one")
    if runs < MIN_RUNS:
        raise ValueError(f"runs is a number of resamplings, at least {MIN_RUNS}")
    chooser = random.Random(seed)
    changes = [a - b for a, b in zip(candidate, baseline, strict=True)]
    change = sum(changes) / len(changes)
    drawn = sorted(sum(chooser.choice(changes) for _ in changes) / len(changes) for _ in range(runs))
    lower, upper = drawn[int(0.025 * (runs - 1))], drawn[int(0.975 * (runs - 1))]
    return {"schema": SCHEMA, "items": len(candidate), "change": change, "interval": [lower, upper], "lower_bound": lower,
            "floor": RETENTION_FLOOR, "retained": lower > RETENTION_FLOOR}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=SUMMARY)
    parser.add_argument("--candidate", type=Path, help="the candidate's efficiency report")
    parser.add_argument("--baseline", type=Path, help="the baseline's efficiency report, over the same tasks")
    parser.add_argument("--knowledge", type=Path, help="the candidate's per-item knowledge accuracies (a JSON list)")
    parser.add_argument("--knowledge-baseline", type=Path)
    parser.add_argument("--runs", type=int, default=2000)
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv if argv is not None else sys.argv[1:])
    try:
        if args.knowledge:
            verdict = retention(json.loads(args.knowledge.read_text(encoding="utf-8")),
                                json.loads(args.knowledge_baseline.read_text(encoding="utf-8")), args.runs, args.seed)
        elif args.candidate and args.baseline:
            verdict = compare(json.loads(args.candidate.read_text(encoding="utf-8")),
                              json.loads(args.baseline.read_text(encoding="utf-8")), args.runs, args.seed)
        else:
            print("ERROR: give --candidate and --baseline, or --knowledge and --knowledge-baseline", file=sys.stderr)
            return 2
    except (OSError, ValueError, KeyError, TypeError) as failure:
        print(f"ERROR: {failure}", file=sys.stderr)
        return 2
    if args.out:
        args.out.write_text(json.dumps(verdict, indent=1) + "\n", encoding="utf-8")
    if "pass_at_1" in verdict:
        print(f"{verdict['tasks']} tasks over {verdict['repositories']} repositories: {verdict['wins']} won, {verdict['losses']} lost; "
              f"pass@1 {verdict['pass_at_1']['candidate']:.3f} against {verdict['pass_at_1']['baseline']:.3f}; "
              f"difference {verdict['difference']:+.3f}, interval {verdict['interval']}: {verdict['success']}")
    else:
        print(f"knowledge over {verdict['items']} items: {verdict['change']:+.2f} points, interval {verdict['interval']}; "
              f"{'retained' if verdict['retained'] else 'NOT retained'} (floor {RETENTION_FLOOR})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
