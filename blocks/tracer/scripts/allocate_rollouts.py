#!/usr/bin/env python3
"""Which tasks each collector works on, bought once and on record.

A round of rollouts spends model calls on tasks, and what was spent has to be accounted whether a rollout solved,
failed or never ran. This draws, for each collector, tasks from the qualified training candidates that the sealed
audit lets it use (`--seal`: an audit task, a reserve or a withdrawn task under any name, and every task of their
repositories, is refused, by the seal's own rule). The draw takes whole units: a pair of two tasks of one
repository, which is then one fresh start and one handoff from the student's state of that same task, or the single
task of a repository that has but one. In a later round a quarter of the draw comes from repositories nobody has
worked on yet.

Usage, from blocks/tracer:
  python3 scripts/allocate_rollouts.py allocate --candidates training_ids.txt --seal <seal dir> --collectors teacher,student-S1 \
      --tasks 32 --seed 20261203 --ledger artifacts/rollouts/ledger.jsonl --out artifacts/rollouts/round-1.json [--retry-failed]
  python3 scripts/allocate_rollouts.py record --ledger artifacts/rollouts/ledger.jsonl --assignment <id> \
      --state done|failed [--solved] [--cost prompt_tokens=1200 ...]

An assignment's id is the first twelve characters of a hash of the allocation's inputs and its round, so the same
inputs give the same ids. Every assignment is one line of the ledger, `pending` until `record` says `done` or
`failed`, and it keeps its cost and whether the task was solved. A task is bought once in the ledger, whoever was
to work on it: what a student learned from its own collector was never also one of the teacher's repairs. A failed
one is bought again only by a round started with `--retry-failed`, which buys the failed tasks, for the collector
that failed them, and nothing else, each once. Nothing is written when the pool cannot fill a collector's draw.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import random
import sys
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = "legoflow.rollout_allocation.v1"
SUMMARY = "Which tasks each collector works on, bought once and on record."
BLOCK = Path(__file__).resolve().parents[1]
_SEAL = importlib.util.spec_from_file_location("seal_subsets", BLOCK.parent / "evaluator" / "scripts" / "seal_subsets.py")
assert _SEAL is not None and _SEAL.loader is not None
seal_tools = importlib.util.module_from_spec(_SEAL)
sys.modules.setdefault(_SEAL.name, seal_tools)
_SEAL.loader.exec_module(seal_tools)               # the audit's one rule for a task training may not touch
_DRAW = importlib.util.spec_from_file_location("seal_draw", BLOCK.parent / "evaluator" / "scripts" / "seal_draw.py")
assert _DRAW is not None and _DRAW.loader is not None
draw_tools = importlib.util.module_from_spec(_DRAW)
sys.modules.setdefault(_DRAW.name, draw_tools)
_DRAW.loader.exec_module(draw_tools)              # the draw's own names for a repository and its stratified sample
repository_of = draw_tools.repository_of
stratified_sample = draw_tools.stratified_sample
STATES = ("pending", "done", "failed")


def read_names(path: Path) -> list[str]:
    """The names in a text file, sorted; `#` starts a comment."""
    return sorted({line.split("#", 1)[0].strip() for line in path.read_text(encoding="utf-8").splitlines()} - {""})


def read_ledger(path: Path) -> list[dict]:
    """The ledger's lines. One that is no purchase (cut by a crash, changed by hand) is refused: a purchase it
    held would be made a second time."""
    if not path.is_file():
        return []
    rows = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            row = None
        if not isinstance(row, dict) or "assignment" not in row:
            raise ValueError(f"the ledger {path} holds a line that is no purchase (line {number}); repair it first")
        rows.append(row)
    return rows


def collector_seed(seed: int, collector: str) -> int:
    """A collector's own seed, from its name: the draw does not depend on the order the collectors were given in."""
    return random.Random(f"{seed}|{collector}").randrange(1 << 30)


def assignment_id(allocation: str, collector: str, task: str, kind: str, round_: int) -> str:
    """An id the inputs alone decide."""
    return hashlib.sha256(f"{allocation}|{round_}|{collector}|{task}|{kind}".encode()).hexdigest()[:12]


def units(population: dict[str, str]) -> tuple[dict[str, tuple[str, str]], dict[str, str]]:
    """The population as what a draw takes whole: pairs of two neighbouring tasks of one repository, which the
    pairing turns into one fresh start and one handoff, and the one task left over in a repository that has an odd
    number, alone."""
    grouped: dict[str, list[str]] = {}
    for task, repo in population.items():
        grouped.setdefault(repo, []).append(task)
    pairs: dict[str, tuple[str, str]] = {}
    singles: dict[str, str] = {}
    for repo, tasks in grouped.items():
        ordered = sorted(tasks)
        pairs.update({f"{repo}#{start // 2}": (ordered[start], ordered[start + 1]) for start in range(0, len(ordered) - 1, 2)})
        if len(ordered) % 2:
            singles[ordered[-1]] = repo
    return pairs, singles


def draw(population: dict[str, str], count: int, seen: set[str], exploration: float, seed: int,
         round_: int, max_pairs: int | None = None) -> list[tuple[str, bool]]:
    """`count` tasks from the population, in whole units and stratified by repository; a share `exploration` of them,
    in a later round, from repositories no earlier assignment touched. Each task says whether it is one of those."""
    pairs, singles = units(population)
    of_pair = {unit: population[pair[0]] for unit, pair in pairs.items()}
    picked: list[tuple[str, bool]] = []
    used: set[str] = set()
    pair_budget = count // 2 if max_pairs is None else min(count // 2, max(0, max_pairs))

    def take(candidates: dict, number: int, offset: int) -> list[str]:
        limit = min(number, len(candidates))
        return stratified_sample(candidates, limit, seed + offset)[0] if candidates and limit > 0 else []

    def collect(pair_pool: dict, single_pool: dict, wanted: int, exploring: bool, offset: int) -> None:
        """`wanted` tasks as whole units: pairs, and a single task for the odd one."""
        nonlocal pair_budget
        wanted_pairs = min(wanted // 2, pair_budget)
        taken = take({unit: repo for unit, repo in pair_pool.items() if unit not in used}, wanted_pairs, offset)
        used.update(taken)
        pair_budget -= len(taken)
        picked.extend((task, exploring) for unit in taken for task in pairs[unit])
        alone = take({task: repo for task, repo in single_pool.items() if task not in used}, wanted % 2, offset)
        used.update(alone)
        picked.extend((task, exploring) for task in alone)

    exploring = min(round(count * exploration), count) if seen else 0
    unseen = lambda pool: {key: value for key, value in pool.items() if value not in seen}   # noqa: E731
    collect(unseen(of_pair), unseen(singles), exploring, True, 100 * round_)   # from repositories not yet worked on
    collect(of_pair, singles, count - len(picked), False, 0)                    # the rest from anywhere
    while len(picked) < count:                         # too few pairs of a kind: single tasks top the draw up
        picked_tasks = {task for task, _ in picked}
        spare = {task: repo for task, repo in singles.items() if task not in used and task not in picked_tasks}
        if not spare:
            spare = {task: of_pair[unit] for unit, pair in pairs.items()
                     if unit not in used for task in pair if task not in picked_tasks}
        alone = take(spare, count - len(picked), seed)
        if not alone:
            break
        used.update(alone)
        picked.extend((task, False) for task in alone)
    return picked


def pair_kinds(tasks: list[tuple[str, bool]], seed: int) -> list[dict]:
    """Tasks of one repository form blocks of two, in order; in each block one task is a handoff and the other a
    fresh start, which one decided by the seed. A block never straddles two repositories; a task left over is a
    fresh start."""
    grouped: dict[str, list[tuple[str, bool]]] = {}
    for task, explore in tasks:
        grouped.setdefault(repository_of(task), []).append((task, explore))
    rows: list[dict] = []
    number = 0                                            # a task left over is a block of its own
    for repo in sorted(grouped):
        members = sorted(grouped[repo])
        for offset in range(0, len(members), 2):
            block = [dict(task=task, exploration=explore, block=number, kind="fresh")
                     for task, explore in members[offset:offset + 2]]
            if len(block) == 2:
                block[random.Random(f"{seed}|{number}").randint(0, 1)]["kind"] = "handoff"
            rows += block
            number += 1
    return rows


def allocate(args: argparse.Namespace) -> dict:
    """This round's assignments for every collector, appended to the ledger."""
    seal = seal_tools.intact(json.loads((args.seal / "seal.json").read_text(encoding="utf-8")), args.seal)
    candidates = read_names(args.candidates)
    refused = seal_tools.check_training(seal, candidates)
    eligible = [task for task in candidates if task not in {name for name, _ in refused}]
    ledger = read_ledger(args.ledger)
    held = {str(row["task"]) for row in ledger}       # a task is bought once, whoever was to work on it
    failed = ({str(row["task"]) for row in ledger if row["state"] == "failed"}
              - {str(row["task"]) for row in ledger if row["state"] != "failed"})
    round_ = 1 + max((int(row.get("round") or 0) for row in ledger), default=0)
    seen = {repository_of(str(row["task"])) for row in ledger}
    plan, lines = {}, []
    ordered_collectors = sorted(args.collectors)
    for idx, collector in enumerate(ordered_collectors):  # by name: a task is bought once, so who draws first must not depend on the order given
        seed = collector_seed(args.seed, collector)
        if args.retry_failed:                   # this round buys the tasks whose assignment failed, and nothing else
            last = {str(row["task"]): row for row in ledger if str(row["task"]) in failed and row.get("collector") == collector}
            rows = [dict(task=task, exploration=False, block=0, kind=str(last[task].get("kind") or "fresh"))
                    for task in sorted(last)]                                     # the same condition it failed under
        else:
            population = {task: repository_of(task) for task in eligible if task not in held}
            if len(population) < args.tasks:
                raise ValueError(f"{collector} can be given {len(population)} of {args.tasks} tasks; nothing is allocated")
            avail_pairs, _ = units(population)
            rem_collectors = len(ordered_collectors) - idx
            rows = pair_kinds(draw(population, args.tasks, seen, args.exploration, seed, round_,
                                   max_pairs=len(avail_pairs) // rem_collectors), seed)
        for row in rows:
            row |= {"assignment": assignment_id(args.name, collector, row["task"], row["kind"], round_), "collector": collector,
                    "round": round_, "state": "pending", "cost": {}, "recorded_at": None}
        held.update(row["task"] for row in rows)           # what this collector bought, the next one does not
        plan[collector] = rows
        lines += rows
    total = len(ledger) + len(lines)
    if args.max_total and total > args.max_total:
        raise ValueError(f"{total} assignments would pass the ceiling of {args.max_total}")
    if lines:
        args.ledger.parent.mkdir(parents=True, exist_ok=True)
        with args.ledger.open("a", encoding="utf-8") as handle:
            if args.ledger.stat().st_size and not args.ledger.read_bytes().endswith(b"\n"):
                handle.write("\n")             # a last line left without its end must not swallow the next
            handle.write("".join(json.dumps(row, sort_keys=True) + "\n" for row in lines))
    return {"schema": SCHEMA, "name": args.name, "round": round_, "seed": args.seed, "tasks": args.tasks,
            "exploration": args.exploration, "eligible": len(eligible), "refused": len(refused),
            "collectors": plan, "ledger": str(args.ledger)}


def record(ledger: Path, assignment: str, state: str, costs: list[str], solved: bool = False) -> int:
    """Set one assignment's state, whether it solved the task, and its cost in the ledger; its other lines stay as
    they were. A purchase counts as a repair only when it is done and solved (`scripts/round_fork.py`)."""
    rows = read_ledger(ledger)
    hits = [row for row in rows if row.get("assignment") == assignment]
    if len(hits) != 1:
        print(f"ERROR: {len(hits)} ledger lines hold the assignment {assignment!r}", file=sys.stderr)
        return 2
    hits[0]["state"] = state
    hits[0]["solved"] = bool(solved and state == "done")
    for item in costs:
        key, _, value = item.partition("=")
        try:
            hits[0]["cost"][key.strip()] = float(value)
        except ValueError:
            print(f"ERROR: a cost is name=number, not {item!r}", file=sys.stderr)
            return 2
    hits[0]["recorded_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    temporary = ledger.with_name(ledger.name + ".tmp")      # written whole, then moved into place: never a half-written ledger
    temporary.write_text("".join(json.dumps(row, sort_keys=True) + "\n" for row in rows), encoding="utf-8")
    temporary.replace(ledger)
    return 0


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=SUMMARY)
    sub = parser.add_subparsers(dest="subcommand", required=True)
    buying = sub.add_parser("allocate", help="draw this round's tasks for every collector")
    buying.add_argument("--candidates", type=Path, required=True, help="qualified training task names, one a line")
    buying.add_argument("--seal", type=Path, required=True, help="the audit's seal directory (seal_subsets.py)")
    buying.add_argument("--collectors", required=True, help="comma-separated: a teacher, a student by name")
    buying.add_argument("--tasks", type=int, default=32, help="tasks bought for each collector this round")
    buying.add_argument("--seed", type=int, default=20261203)
    buying.add_argument("--exploration", type=float, default=0.25,
                        help="share of a later round drawn from repositories no earlier assignment touched")
    buying.add_argument("--max-total", type=int, default=0, help="ceiling on every assignment in the ledger (0: none)")
    buying.add_argument("--name", default="rollouts", help="the allocation's name, part of every assignment id")
    buying.add_argument("--ledger", type=Path, required=True)
    buying.add_argument("--out", type=Path, required=True)
    buying.add_argument("--retry-failed", action="store_true", help="buy again the tasks whose assignment failed, once")
    marking = sub.add_parser("record", help="set an assignment's state and cost")
    marking.add_argument("--ledger", type=Path, required=True)
    marking.add_argument("--assignment", required=True)
    marking.add_argument("--state", required=True, choices=STATES)
    marking.add_argument("--cost", action="append", default=[], help="name=number; repeat for each")
    marking.add_argument("--solved", action="store_true", help="the rollout solved its task: the purchase is a repair")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv if argv is not None else sys.argv[1:])
    try:
        if args.subcommand == "record":
            return record(args.ledger, args.assignment, args.state, args.cost, args.solved)
        args.collectors = [name.strip() for name in args.collectors.split(",") if name.strip()]
        if not args.collectors or len(set(args.collectors)) != len(args.collectors):
            raise ValueError("the collectors are distinct names, comma-separated")
        plan = allocate(args)
    except (OSError, ValueError, KeyError, TypeError) as failure:
        print(f"ERROR: {failure}", file=sys.stderr)
        return 2
    if not any(plan["collectors"].values()):
        print("nothing to retry: no assignment failed, so nothing was bought and nothing written")
        return 0
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(plan, indent=1) + "\n", encoding="utf-8")
    bought = sum(len(rows) for rows in plan["collectors"].values())
    print(f"round {plan['round']}: {bought} assignments over {len(plan['collectors'])} collector(s) from {plan['eligible']} "
          f"eligible tasks ({plan['refused']} refused by the seal); ledger {args.ledger}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
