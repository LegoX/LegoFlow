#!/usr/bin/env python3
"""Band every task Tracer has rolled out on by what the outcomes show.

Tracer is the only block that sees whether a task can be solved at all. That
is exactly what the curator needs to build a training pool with useful tasks in
it, so this reads the per-trial results of the tracer's Harbor jobs and bands
each task (legoflow.frontier_bands.v1):

  frontier    solved in some trials and not others — the learnable zone: best-of-n
              pays off here and every rollout is informative
  saturated   solved in every trial — cheap positives, little left to learn
  impossible  the agent ran to completion often enough and never solved it —
              costs rollouts and yields no positive trajectory
  unknown     not enough evidence yet (unexplored, or mostly trials that never
              got to the end)

Only a trial in which the agent ran to completion is evidence that a task
cannot be solved. A trial that hit the time limit, crashed or lost its
environment says nothing about the task — on a slow gateway most failures are
time limits — so such trials never push a task into `impossible`. Replaying the
3,000 s baseline: "two failures of any kind" would have skipped 35% of later
trials and lost 19% of later passes; "two failures to complete" skips 1% and
loses none. The counts behind each band travel with it so a consumer can apply
a different rule.

Usage:
  python3 scripts/build_pool_feedback.py --out artifacts/pool_feedback/frontier_bands.json \
      [--jobs NAME ...] [--min-trials 2]
With no --jobs every job directory under runtime_info.input.harbor_job.jobs_dir is read.
"""

from __future__ import annotations

import argparse
import collections
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = "legoflow.frontier_bands.v1"
BLOCK_DIR = Path(__file__).resolve().parents[1]


def jobs_dir(config: Path | None) -> Path:
    if config is None:
        return BLOCK_DIR / "artifacts" / "jobs"
    import yaml  # only needed when a config names the jobs directory

    data = yaml.safe_load(config.read_text(encoding="utf-8")) or {}
    raw = (((data.get("runtime_info") or {}).get("input") or {}).get("harbor_job") or {}).get("jobs_dir") or "artifacts/jobs"
    path = Path(raw)
    return path if path.is_absolute() else BLOCK_DIR / path


def read_trials(jobs: list[Path]) -> dict[str, dict]:
    """Per task: trial counts by outcome, over every trial of every job."""
    tasks: dict[str, dict] = collections.defaultdict(
        lambda: {"trials": 0, "solved": 0, "timeouts": 0, "environment_failures": 0, "agent_errors": 0})
    for job in jobs:
        for result_path in sorted(job.glob("*/result.json")):
            try:
                result = json.loads(result_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            task = str(result.get("task_name") or "")
            if not task:
                continue
            reward = (result.get("verifier_result") or {}).get("rewards", {}).get("reward")
            exception = (result.get("exception_info") or {}).get("exception_type")
            entry = tasks[task]
            if reward is None:  # the verifier never ran: nothing was learned about solvability
                entry["environment_failures"] += 1
                continue
            entry["trials"] += 1
            entry["solved"] += reward == 1.0
            if exception == "AgentTimeoutError":
                entry["timeouts"] += 1
            elif exception:
                entry["agent_errors"] += 1
    return dict(tasks)


def band(entry: dict, min_trials: int) -> str:
    """`impossible` needs min_trials completed, unsolved trials; the other bands min_trials scored trials."""
    finished = entry["trials"] - entry["timeouts"] - entry["agent_errors"]
    if entry["solved"] == 0:
        return "impossible" if finished >= min_trials else "unknown"
    if entry["trials"] < min_trials:
        return "unknown"
    return "saturated" if entry["solved"] == entry["trials"] else "frontier"


def build(jobs: list[Path], min_trials: int) -> dict:
    trials = read_trials(jobs)
    bands = {task: {"band": band(entry, min_trials), **entry} for task, entry in sorted(trials.items())}
    return {
        "schema": SCHEMA,
        "min_trials": min_trials,
        "jobs": [str(job) for job in jobs],
        "band_counts": dict(sorted(collections.Counter(entry["band"] for entry in bands.values()).items())),
        "bands": bands,
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--jobs", nargs="*", default=None, help="tracer job names (default: every job under jobs_dir)")
    parser.add_argument("--jobs-dir", default=None, type=Path, help="override runtime_info.input.harbor_job.jobs_dir")
    parser.add_argument("--config", default=None, type=Path, help="tracer config naming the jobs directory")
    parser.add_argument("--min-trials", type=int, default=2, help="scored trials a task needs before it leaves `unknown`")
    parser.add_argument("--out", required=True, type=Path, help="output JSON path")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if args.min_trials < 1:
        print("ERROR: --min-trials must be >= 1", file=sys.stderr)
        return 2
    root = args.jobs_dir or jobs_dir(args.config)
    jobs = [root / name for name in args.jobs] if args.jobs else sorted(path for path in root.glob("*") if path.is_dir())
    missing = [str(job) for job in jobs if not job.is_dir()]
    if missing:
        print(f"ERROR: job dir(s) not found: {', '.join(missing)}", file=sys.stderr)
        return 2
    report = build(jobs, args.min_trials)
    if not report["bands"]:
        print(f"ERROR: no trial results under {', '.join(str(job) for job in jobs) or root}", file=sys.stderr)
        return 2
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"banded {len(report['bands'])} task(s) from {len(jobs)} job(s): {json.dumps(report['band_counts'])} -> {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
