#!/usr/bin/env python3
"""Which lessons a round trains on, and how two siblings are compared fairly.

A lesson is one training window: a task's repair as the student would see it, with the labels it supervises. Three
sources feed a round, in fixed shares of the coding labels: `collector`, the collector's own verified successes;
`handoff`, a teacher's continuation out of a state the collector reached; and `inherited`, a teacher's own repairs
and the lessons of earlier rounds. The first fork trains on 25/50/25% of them, a second fork on 50/25/25% once
eight distinct repairs came from the student itself.

- A lesson is taken once for a window (the same task and content twice is one lesson: the copy that supervises more
  is kept), never when its replay is not certified, and never for a task the sealed audit protects or a repository
  holding one. A budget that is not positive, or a sibling with nothing to train on, is an error.
- A source with too little supply gives the share it can, and the report says how far short it fell.
- A sibling whose own collector solved fewer than four distinct tasks has no own experience to compare, however
  many windows those tasks produced. When either sibling has fewer, both are compared on the continuations alone
  (handoffs and inherited lessons) and the report says `continuation_only`.
- Otherwise two siblings are matched down to what both have. Inherited lessons are compared as lessons: each keeps
  the ones both hold, the same task and the same content. A sibling's own solves and the continuations out of its
  own states cannot be another sibling's lesson (each collector worked on its own tasks), so there each keeps as
  many tasks as the other holds. What was dropped is listed as unused supply.
- The first training, the bootstrap, is teacher repairs alone: the action that reached the first passing state
  of 32 distinct tasks where the supply allows, and at least 16 over 8 repositories or nothing is selected.

Usage:
  python3 scripts/select_lessons.py select --lessons lessons.jsonl --sibling active --mix first_fork --budget 200000 \
      [--seal <seal dir>] --out active.json
  python3 scripts/select_lessons.py compare --active active.json --frozen frozen.json --out compare.json
  python3 scripts/select_lessons.py bootstrap --lessons lessons.jsonl [--seal <seal dir>] --out bootstrap.json

A lesson is one JSON line: {id, task, source, labels, content_sha256, certified, sibling}. Reports are
`legoflow.lesson_mix.v1`.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import random
import sys
from pathlib import Path

SCHEMA = "legoflow.lesson_mix.v1"
SUMMARY = "Which lessons a round trains on, and how two siblings are compared fairly."
SOURCES = ("collector", "handoff", "inherited")
FRESH_MIN = 4                               # distinct tasks the collector itself must have solved
MIXES = {"first_fork": {"collector": 0.25, "handoff": 0.50, "inherited": 0.25},
         "second_fork": {"collector": 0.50, "handoff": 0.25, "inherited": 0.25},
         "equal_budget": {"collector": 0.50, "handoff": 0.50, "inherited": 0.0},
         "teacher_only": {"collector": 0.0, "handoff": 0.0, "inherited": 1.0}}
BOOTSTRAP = {"target": 32, "min_tasks": 16, "min_repos": 8}
_SEAL = importlib.util.spec_from_file_location("seal_subsets", Path(__file__).resolve().parent.parent / "blocks" / "evaluator" / "scripts" / "seal_subsets.py")
assert _SEAL is not None and _SEAL.loader is not None
seal_tools = importlib.util.module_from_spec(_SEAL)
sys.modules.setdefault(_SEAL.name, seal_tools)
_SEAL.loader.exec_module(seal_tools)       # the audit's one rule for a task training may not touch
repository_of = seal_tools.repository_of


def load(path: Path) -> list[dict]:
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("task") and row.get("source") in SOURCES:
            rows.append(row)
    return rows


def protection(seal: Path | None) -> tuple[set[str], set[str]]:
    if seal is None:
        return set(), set()
    sealed = seal_tools.intact(json.loads((seal / "seal.json").read_text(encoding="utf-8")), seal)
    return set(sealed["protected"]["ids"]), set(sealed["protected"]["repositories"])


def counts(rows: list[dict], duplicates: int = 0) -> dict:
    """Tasks, lessons, labels and windows counted twice a source holds in a selection."""
    return {"tasks": len({window["task"] for window in rows}), "lessons": len(rows), "duplicates": duplicates,
            "labels": sum(int(window["labels"]) for window in rows)}


def select(lessons: list[dict], sibling: str, shares: dict[str, float], budget: int, protected: set[str],
           repositories: set[str], seed: int) -> dict:
    """One sibling's lessons for a round: each source up to its share of `budget` labels. A lesson is a task and a
    content: of two windows that show it, the one that supervises more is kept."""
    if budget <= 0:
        raise ValueError("the budget is a positive number of coding labels")
    refused = 0
    duplicates: dict[str, int] = dict.fromkeys(SOURCES, 0)
    best: dict[tuple[str, str], dict] = {}
    for window in lessons:
        key = lesson_key(window)
        if window["sibling"] != sibling or not window.get("certified") or int(window.get("labels") or 0) <= 0 \
                or window["task"] in protected or repository_of(window["task"]) in repositories:
            refused += 1
        elif key in best:
            duplicates[window["source"]] += 1
            if int(window["labels"]) > int(best[key]["labels"]):
                best[key] = window
        else:
            best[key] = window
    kept = list(best.values())
    selected, unused = [], {}
    supply_of = {source: counts([window for window in kept if window["source"] == source], duplicates[source]) for source in SOURCES}
    remaining_by_source: dict[str, list[dict]] = {}
    for source, share in shares.items():
        supply = [window for window in kept if window["source"] == source]
        random.Random(f"{seed}|{sibling}|{source}").shuffle(supply)
        taken, labels = [], 0
        for window in supply:
            if labels >= budget * share:
                break
            taken.append(window)
            labels += int(window["labels"])
        selected += taken
        leftover = [window for window in supply if window not in taken]
        remaining_by_source[source] = leftover
        rest = counts(leftover)
        if rest["lessons"]:
            unused[source] = rest
    total = sum(int(window["labels"]) for window in selected)
    # In equal_budget mode, backfill any remaining label budget from collector (priority) then handoff without task duplication.
    if shares == MIXES["equal_budget"] and total < budget:
        seen_tasks = {window["task"] for window in selected}
        for source in ("collector", "handoff"):
            added: list[dict] = []
            for window in remaining_by_source.get(source, []):
                if total >= budget:
                    break
                if window["task"] in seen_tasks:
                    continue
                added.append(window)
                seen_tasks.add(window["task"])
                total += int(window["labels"])
            if added:
                selected.extend(added)
                still_left = [w for w in remaining_by_source[source] if w not in added]
                rest = counts(still_left)
                if rest["lessons"]:
                    unused[source] = rest
                else:
                    unused.pop(source, None)
    if not selected:
        raise ValueError(f"nothing to train on: no certified lesson belongs to the sibling {sibling!r}")
    labels_of = {source: sum(int(w["labels"]) for w in selected if w["source"] == source) for source in SOURCES}
    return {"schema": SCHEMA, "sibling": sibling, "budget": budget, "seed": seed, "target_shares": shares,
            "shares": {source: labels_of[source] / total for source in SOURCES},
            "shortfall": {source: int(budget * share - labels_of[source]) for source, share in shares.items()
                          if budget * share > labels_of[source]},                 # a source that gave less than its share
            "selected": selected, "supply": supply_of,
            "unique": {source: counts([w for w in selected if w["source"] == source], duplicates[source]) for source in SOURCES},
            "unused_supply": unused, "refused": refused, "duplicates": sum(duplicates.values())}


def fresh_tasks(selection: dict) -> int:
    """The distinct tasks the sibling's own collector solved: its own experience of the tasks."""
    return selection["supply"]["collector"]["tasks"]


def lesson_key(window: dict) -> tuple[str, str]:
    """A lesson's identity: its task and its content."""
    return window["task"], window["content_sha256"]


def compare(selections: dict[str, dict], *, mode: str = "matched") -> dict:
    """Two siblings on common support (`matched`) or full arm-specific collection under equal rollout budget (`equal_budget`).
    In `matched` mode, a sibling whose own collector solved fewer than `FRESH_MIN` tasks compares on continuations alone,
    inherited lessons are matched as lessons, and collector/handoff counts are down-matched. In `equal_budget` mode,
    all collector/handoff solves are preserved per arm without collapsing to continuation_only or down-matching."""
    if mode not in ("matched", "equal_budget"):
        raise ValueError(f"unsupported compare mode {mode!r}")
    names = list(selections)
    fresh = {name: fresh_tasks(selections[name]) for name in names}
    sources = SOURCES if (mode == "equal_budget" or min(fresh.values()) >= FRESH_MIN) else ("handoff", "inherited")
    kept = {name: [dict(window) for window in selections[name]["selected"] if window["source"] in sources] for name in names}
    unused: dict[str, list[str]] = {}

    def dropped(name: str, source: str, key, common: set) -> None:
        """Take from a sibling the lessons of a source whose key is not in `common`, and list them."""
        lose = [window for window in kept[name] if window["source"] == source and key(window) not in common]
        if lose:
            unused[f"{name}.{source}"] = [window["id"] for window in lose]
        kept[name] = [window for window in kept[name] if window not in lose]

    for name in names:
        for window in selections[name]["selected"]:
            if window["source"] not in sources:
                unused.setdefault(f"{name}.{window['source']}", []).append(window["id"])
    for source in sources:
        if source == "inherited":
            common = set.intersection(*[{lesson_key(window) for window in kept[name] if window["source"] == source} for name in names])
            for name in names:
                dropped(name, source, lesson_key, common)
            continue
        if mode == "equal_budget":
            continue
        least = min(len({window["task"] for window in kept[name] if window["source"] == source}) for name in names)
        for name in names:
            tasks = sorted({window["task"] for window in kept[name] if window["source"] == source})
            dropped(name, source, lambda window: window["task"], set(tasks[:least]))
    unique = {name: {source: counts([window for window in (kept[name] if source in sources else selections[name]["selected"])
                                                   if window["source"] == source],
                                     selections[name]["unique"][source]["duplicates"]) for source in SOURCES}
              for name in names}
    out_mode = "equal_budget" if mode == "equal_budget" else ("matched" if sources is SOURCES else "continuation_only")
    return {"schema": SCHEMA, "mode": out_mode, "fresh_tasks": fresh,
            "selected": kept, "unused_supply": {key: value for key, value in unused.items() if value}, "unique": unique}


def bootstrap(lessons: list[dict], protected: set[str], repositories: set[str], seed: int,
              target: int = BOOTSTRAP["target"]) -> dict:
    """The first training's lessons: distinct eligible teacher actions across passing teacher tasks (32 tasks where
    the supply allows, and at least 16 over 8 repositories)."""
    teacher = [window for window in lessons if window["sibling"] == "teacher_only" and window["source"] == "inherited"
               and window.get("certified") and int(window.get("labels") or 0) > 0
               and window["task"] not in protected and repository_of(window["task"]) not in repositories]
    qualified = {window["task"] for window in teacher if window.get("lesson") == "repair"}
    tasks = sorted(qualified)
    repos = {repository_of(task) for task in tasks}
    if len(tasks) < BOOTSTRAP["min_tasks"] or len(repos) < BOOTSTRAP["min_repos"]:
        raise ValueError(f"the bootstrap needs {BOOTSTRAP['min_tasks']} distinct teacher repairs over "
                         f"{BOOTSTRAP['min_repos']} repositories; the supply holds {len(tasks)} over {len(repos)}")
    random.Random(f"{seed}|bootstrap").shuffle(tasks)
    selected_tasks = set(tasks[:target])
    deduped: dict[tuple[str, str], dict] = {}
    for window in teacher:
        if window["task"] not in selected_tasks:
            continue
        key = lesson_key(window)
        if key not in deduped or int(window["labels"]) > int(deduped[key]["labels"]):
            deduped[key] = window
    chosen = sorted(deduped.values(), key=lambda w: (w["task"], int(w.get("target") or 0), str(w.get("id") or "")))
    return {"schema": SCHEMA, "sibling": "bootstrap", "selected": chosen, "ok": True,
            "target_met": len(tasks) >= BOOTSTRAP["target"], "unique": counts(chosen),
            "refused": len(lessons) - len(teacher)}


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=SUMMARY)
    sub = parser.add_subparsers(dest="subcommand", required=True)
    picking = sub.add_parser("select", help="one sibling's lessons for a round")
    picking.add_argument("--lessons", type=Path, required=True)
    picking.add_argument("--sibling", required=True)
    picking.add_argument("--mix", choices=sorted(MIXES), required=True)
    picking.add_argument("--budget", type=int, required=True, help="coding labels the round trains on")
    picking.add_argument("--seed", type=int, default=20261203)
    matching = sub.add_parser("compare", help="two siblings on common support")
    matching.add_argument("--active", type=Path, required=True)
    matching.add_argument("--frozen", type=Path, required=True)
    matching.add_argument("--mode", choices=("matched", "equal_budget"), default="matched")
    starting = sub.add_parser("bootstrap", help="the first training's teacher repairs")
    starting.add_argument("--lessons", type=Path, required=True)
    starting.add_argument("--seed", type=int, default=20261203)
    for subparser in (picking, matching, starting):
        subparser.add_argument("--out", type=Path, required=True)
    for subparser in (picking, starting):
        subparser.add_argument("--seal", type=Path, help="the audit's seal directory")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv if argv is not None else sys.argv[1:])
    try:
        protected, repositories = protection(getattr(args, "seal", None))
        if args.subcommand == "select":
            report = select(load(args.lessons), args.sibling, MIXES[args.mix], args.budget, protected, repositories, args.seed)
        elif args.subcommand == "compare":
            report = compare({"active": json.loads(args.active.read_text(encoding="utf-8")),
                              "frozen": json.loads(args.frozen.read_text(encoding="utf-8"))}, mode=args.mode)
        else:
            report = bootstrap(load(args.lessons), protected, repositories, args.seed)
    except (OSError, ValueError, KeyError, TypeError) as failure:
        print(f"ERROR: {failure}", file=sys.stderr)
        return 2
    args.out.write_text(json.dumps(report, indent=1) + "\n", encoding="utf-8")
    chosen = report["selected"]
    total = sum(len(rows) for rows in chosen.values()) if isinstance(chosen, dict) else len(chosen)
    print(f"{report.get('mode', report.get('sibling'))}: {total} lessons; "
          f"{'unused supply: ' + str(sorted(report['unused_supply'])) if report.get('unused_supply') else 'no unused supply'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
