#!/usr/bin/env python3
"""Sample a paired evaluation arm from prior job outcomes.

An ablation is only readable when the new arm re-runs the *same* tasks as its
baseline. This builds such a task list from one or more finished Harbor job
dirs, stratified by how each task ended there, so a change can be attributed to
the tasks it was meant to move:

  solved     passed at least once in the baseline
  finished   never passed, but the agent completed at least once with reward 0
             (a patch that did not pass the tests)
  timed_out  never passed and never completed: every scored trial hit the agent
             time limit
  env_failed (only with --rescue) no trial ever produced a verifier reward:
             the environment failed to build or start every time

Without --rescue, tasks whose environment never produced a verifier reward are
left out. Within a stratum the pick round-robins over languages so no single
language dominates.

Usage:
  python3 scripts/make_eval_arm.py --baseline-jobs <job_dir> [<job_dir> ...] \
      --out artifacts/eval_arms/<arm> --name <arm> [--per-stratum 20] [--seed 20261125] [--rescue]

Writes <out>/task_ids.txt (one task id per line) and <out>/arm.meta.json.
Deterministic for the same jobs, sizes and seed.
"""

from __future__ import annotations

import argparse
import collections
import json
import random
import sys
import tomllib
from pathlib import Path

STRATA = ("solved", "finished", "timed_out")
RESCUE_STRATA = ("env_failed",)
TIMED_OUT = "AgentTimeoutError"
# A task counts as never-runnable only once it has actually been tried.
RESCUE_MIN_TRIALS = 2


def task_language(task_dir: Path) -> str:
    try:
        with (task_dir / "task.toml").open("rb") as fh:
            tags = (tomllib.load(fh).get("metadata") or {}).get("tags") or []
    except (OSError, tomllib.TOMLDecodeError):
        return "unknown"
    return str(tags[0]) if tags else "unknown"


def strata_of_interest(rescue: bool) -> tuple[str, ...]:
    return RESCUE_STRATA if rescue else STRATA


def classify(trials: list[dict]) -> str | None:
    """Baseline stratum of one task from its trials (None: never tried enough)."""
    scored = [t for t in trials if t.get("reward") is not None]
    if not scored:
        return "env_failed" if len(trials) >= RESCUE_MIN_TRIALS else None
    if any(t["reward"] == 1.0 for t in scored):
        return "solved"
    if any(t.get("exception") is None for t in scored):
        return "finished"
    return "timed_out"


def read_baseline(job_dirs: list[Path]) -> dict[str, list[dict]]:
    trials: dict[str, list[dict]] = collections.defaultdict(list)
    for job_dir in job_dirs:
        for result in sorted(job_dir.glob("*/result.json")):
            try:
                data = json.loads(result.read_text())
            except (OSError, ValueError):
                continue
            exception = (data.get("exception_info") or {}).get("exception_type")
            trials[data["task_name"]].append({
                "reward": (data.get("verifier_result") or {}).get("rewards", {}).get("reward"),
                "exception": exception,
                "trial": result.parent.name,
            })
    return trials


def pick(candidates: list[str], languages: dict[str, str], per_stratum: int, rng: random.Random) -> list[str]:
    by_language: dict[str, list[str]] = collections.defaultdict(list)
    for task in sorted(candidates):
        by_language[languages.get(task, "unknown")].append(task)
    for group in by_language.values():
        rng.shuffle(group)
    picked: list[str] = []
    order = sorted(by_language)
    while len(picked) < min(per_stratum, len(candidates)):
        for language in order:
            if by_language[language] and len(picked) < per_stratum:
                picked.append(by_language[language].pop())
    return sorted(picked)


def build(job_dirs: list[Path], pool_dir: Path, per_stratum: int, seed: int,
          rescue: bool = False) -> tuple[list[str], dict]:
    trials = read_baseline(job_dirs)
    strata: dict[str, list[str]] = collections.defaultdict(list)
    for task, task_trials in trials.items():
        stratum = classify(task_trials)
        if stratum and (rescue or stratum != "env_failed"):
            strata[stratum].append(task)
    rng = random.Random(seed)
    languages = {task: task_language(pool_dir / task) for group in strata.values() for task in group}
    chosen: list[str] = []
    stratum_of: dict[str, str] = {}
    for stratum in strata_of_interest(rescue):
        for task in pick(strata[stratum], languages, per_stratum, rng):
            stratum_of[task] = stratum
            chosen.append(task)
    meta = {
        "schema": "legoflow.eval_arm.v1",
        "seed": seed,
        "per_stratum": per_stratum,
        "baseline_jobs": [str(job) for job in job_dirs],
        "pool": {
            "scored": sum(len(group) for group in strata.values()),
            **{stratum: len(strata[stratum]) for stratum in strata_of_interest(rescue)},
        },
        "selected": {stratum: sum(1 for value in stratum_of.values() if value == stratum)
                     for stratum in strata_of_interest(rescue)},
        "languages": dict(sorted(collections.Counter(languages[task] for task in chosen).items())),
        "stratum_of": dict(sorted(stratum_of.items())),
        "baseline_trials": {task: trials[task] for task in sorted(stratum_of)},
    }
    return sorted(chosen), meta


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--baseline-jobs", required=True, nargs="+", type=Path,
                        help="finished Harbor job dirs whose per-trial outcomes define the baseline")
    parser.add_argument("--pool-dir", required=True, type=Path, help="pool holding the baseline tasks (for language tags)")
    parser.add_argument("--out", required=True, type=Path, help="output directory for task_ids.txt and arm.meta.json")
    parser.add_argument("--name", required=True, help="arm name recorded in the metadata")
    parser.add_argument("--per-stratum", type=int, default=20, help="tasks to take from each outcome stratum")
    parser.add_argument("--seed", type=int, default=20261125)
    parser.add_argument("--rescue", action="store_true",
                        help="pick only tasks no baseline trial ever scored (their environment failed every time)")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    missing = [str(job) for job in args.baseline_jobs if not job.is_dir()]
    if missing:
        print(f"ERROR: baseline job dir(s) not found: {', '.join(missing)}", file=sys.stderr)
        return 2
    task_ids, meta = build(args.baseline_jobs, args.pool_dir, args.per_stratum, args.seed, rescue=args.rescue)
    if not task_ids:
        print("ERROR: the baseline jobs contain no eligible trial", file=sys.stderr)
        return 2
    meta["name"] = args.name
    meta["rescue"] = args.rescue
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "task_ids.txt").write_text("".join(f"{task}\n" for task in task_ids))
    (args.out / "arm.meta.json").write_text(json.dumps(meta, indent=2, sort_keys=True) + "\n")
    print(f"arm {args.name}: {len(task_ids)} tasks {json.dumps(meta['selected'])} -> {args.out / 'task_ids.txt'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
