#!/usr/bin/env python3
"""How likely a task is to give a usable training record, known before a rollout slot is spent on it.

The supervisor's ask, in the loop's terms: a prior over tasks, built from earlier rollouts, that
steers the next round's generation. A task is worth a slot when it tends to produce a record the
Trainer can use, and that tendency depends on the language, the scaffold that rolls it out and
the platform it runs on. A cell with few repositories behind it says little, so its rate is
backed off to the wider cell it sits in.

  usable     a trial that solved the task and passes the integrity checks
             (scripts/sft_record_provenance.py: not a no-op, and its fix neither read from the task
             image nor fetched from the upstream repository), on a task image that settles whether the
             fix was within reach; a pass on an image that does not is not counted as usable
  assigned   a task rolled out once under one scaffold, however many trials Harbor needed for it;
             solved and measured when any of those trials was
  rate       (1 + usable) / (2 + assigned) in a cell, taken from the narrowest cell that at
             least --min-repos independent repositories support

    python3 scripts/task_yield.py --jobs blocks/tracer/artifacts/jobs/<job> [...] [--min-repos 5]

It also scores itself the only way this data allows: each repository is left out in turn and its
tasks are predicted from the rest (leave-one-repository-out Brier score), against the trivial
predictor that always gives the overall rate.
"""

from __future__ import annotations

import argparse
import collections
import importlib.util
import json
import sys
import tomllib
from pathlib import Path

LEVELS: tuple[tuple[str, ...], ...] = (("language", "scaffold", "platform"), ("scaffold", "platform"), ())


def repository_of(task: str) -> str:
    """owner__repo-123 -> owner__repo"""
    return task.rsplit("-", 1)[0]


def assignments(trials: list[dict]) -> list[dict]:
    """One row per task, scaffold and platform; solved, measured and usable when any of its trials was.

    Harbor retries a trial: the first attempt can die before the verifier runs and a later one solve."""
    rows: dict[tuple[str, str, str], dict] = {}
    for trial in trials:
        key = (str(trial.get("task")), str(trial.get("scaffold")), str(trial.get("platform")))
        row = rows.setdefault(key, {**trial, "repo": trial.get("repo") or repository_of(str(trial.get("task"))),
                                    "solved": False, "measured": False, "usable": False})
        for flag in ("solved", "measured", "usable"):
            row[flag] = row[flag] or bool(trial.get(flag))
    return list(rows.values())


def fit(rows: list[dict], min_repos: int = 5) -> dict:
    """Rates for every cell at every level, with the repositories behind each."""
    cells: dict[str, dict[tuple, dict]] = {",".join(level): {} for level in LEVELS}
    for row in rows:
        for level in LEVELS:
            key = tuple(row.get(name) for name in level)
            cell = cells[",".join(level)].setdefault(key, {"usable": 0, "assigned": 0, "repos": set()})
            cell["usable"] += bool(row.get("usable"))
            cell["assigned"] += 1
            cell["repos"].add(row.get("repo"))
    return {"min_repos": min_repos, "cells": cells}


def predict(row: dict, table: dict) -> tuple[float, tuple[str, ...]]:
    """(rate, level it came from): the narrowest cell that enough repositories support."""
    for index, level in enumerate(LEVELS):
        cell = table["cells"][",".join(level)].get(tuple(row.get(name) for name in level))
        if cell and (len(cell["repos"]) >= table["min_repos"] or index == len(LEVELS) - 1):
            return (1 + cell["usable"]) / (2 + cell["assigned"]), level
    raise AssertionError("the overall cell always exists")


def leave_one_repository_out(rows: list[dict], min_repos: int = 5) -> dict:
    """Each repository predicted from all the others: Brier score of the cells against the overall rate."""
    model, overall, levels = [], [], collections.Counter()
    for repo in sorted({row.get("repo") for row in rows}):
        held, rest = [row for row in rows if row.get("repo") == repo], [row for row in rows if row.get("repo") != repo]
        if not rest:
            continue
        table = fit(rest, min_repos)
        rate = (1 + sum(bool(row.get("usable")) for row in rest)) / (2 + len(rest))
        for row in held:
            guess, level = predict(row, table)
            model.append((guess - bool(row.get("usable"))) ** 2)
            overall.append((rate - bool(row.get("usable"))) ** 2)
            levels[",".join(level)] += 1
    mean = lambda values: sum(values) / len(values) if values else None  # noqa: E731
    return {"repositories": len({row.get("repo") for row in rows}), "predictions": len(model),
            "model_brier": mean(model), "overall_rate_brier": mean(overall), "levels": dict(levels)}


def scaffold_of(import_path: str) -> str:
    name = (import_path or "").lower()
    return "claude_code" if "claude" in name else "open_code" if "opencode" in name else import_path or "unknown"


def platform_of(environment: dict) -> str:
    """native when the agent runtime is a directory of this host, emulated when it is mounted from an image."""
    mounts = environment.get("mounts_json") or []
    return "emulated" if any(isinstance(mount, dict) and mount.get("type") == "image" for mount in mounts) else "native"


def trial_rows(job_dirs: list[Path], tasks_dir: Path | None) -> list[dict]:
    """Every finished trial of these jobs with what it yielded and what describes it."""
    view = load_view()
    references = {path.parent.parent.name: path for path in tasks_dir.glob("*/solution/fix.patch")} if tasks_dir else {}
    trials = []
    for job_dir in job_dirs:
        for result in sorted(job_dir.glob("*/result.json")):
            try:
                record = json.loads(result.read_text())
            except (OSError, ValueError):
                continue
            task = str(record.get("task_name") or "")
            config = record.get("config") or {}
            reference = references.get(task)
            integrity = view.trial_integrity(result.parent, reference.read_text(errors="replace") if reference else None)
            language = ""
            toml = tasks_dir / task / "task.toml" if tasks_dir else None
            if toml and toml.is_file():
                try:
                    language = (((tomllib.loads(toml.read_text()).get("metadata") or {}).get("tags") or [""])[0])
                except (OSError, ValueError, tomllib.TOMLDecodeError):
                    language = ""
            trials.append({"task": task, "scaffold": scaffold_of((config.get("agent") or {}).get("import_path")),
                           "platform": platform_of(config.get("environment") or {}), "language": language,
                           "usable": integrity["solved"] and not integrity["problems"] and integrity["layout"] != "unverified",
                           "solved": integrity["solved"], "layout": integrity["layout"],
                           "measured": ((record.get("verifier_result") or {}).get("rewards") or {}).get("reward") is not None,
                           "job": job_dir.name})
    return trials


def main() -> int:
    parser = argparse.ArgumentParser(description="How likely a task is to give a usable training record.")
    parser.add_argument("--jobs", required=True, nargs="+", type=Path, help="tracer job directories of one harness (same budget)")
    parser.add_argument("--tasks-dir", type=Path, help="the task pool, for languages and reference solutions")
    parser.add_argument("--min-repos", type=int, default=5)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    trials = trial_rows(args.jobs, args.tasks_dir)
    rows = assignments(trials)
    table = fit(rows, args.min_repos)
    usable = sum(1 for row in rows if row["usable"])
    print(f"{len(trials)} trials, {len(rows)} task-scaffold assignments, {usable} usable ({usable / len(rows):.1%})" if rows else "no trials")
    print(f"{'language':10s} {'scaffold':12s} {'platform':9s} {'usable':>7s} {'assigned':>8s} {'repos':>5s} {'rate':>6s}  {'predicted':>9s} from")
    for key, cell in sorted(table["cells"][",".join(LEVELS[0])].items()):
        rate, level = predict(dict(zip(LEVELS[0], key)), table)
        print(f"{key[0]:10s} {key[1]:12s} {key[2]:9s} {cell['usable']:7d} {cell['assigned']:8d} {len(cell['repos']):5d} {(1 + cell['usable']) / (2 + cell['assigned']):6.2f}  {rate:9.2f} {','.join(level) or 'overall'}")
    scored = leave_one_repository_out(rows, args.min_repos)
    print("leave one repository out:", json.dumps(scored))
    if args.out:
        cells = {name: [{"key": list(key), "usable": cell["usable"], "assigned": cell["assigned"], "repos": len(cell["repos"])}
                        for key, cell in grouped.items()] for name, grouped in table["cells"].items()}
        payload = {"jobs": [job.name for job in args.jobs], "min_repos": args.min_repos, "trials": trials, "rows": rows,
                   "cells": cells, "leave_one_repository_out": scored}
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(payload, indent=1) + "\n")
    return 0


def load_view():
    spec = importlib.util.spec_from_file_location("sft_task_yield_provenance", Path(__file__).resolve().parent / "sft_record_provenance.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


if __name__ == "__main__":
    sys.exit(main())
