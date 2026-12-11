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
  invalid     every pass of it was without a repair to learn from: the task passed
              with no file changed (scripts/sft_record_provenance.py at the repository root judges
              each solved trial from its final patch and its tool calls). Such a task teaches
              nothing and its passes do not count; the curator leaves it out of every pool.
              The reasons travel with the band. One such pass beside a clean solve does not
              make a task invalid: it has given a record to learn from.

A pass whose fix was taken from somewhere - the reference solution left in the task image's git
history, or the task's own repository fetched from the internet - is counted as a `tainted_pass`
with its reason and left out of everything else: the task is sound, but that pass says neither
that the agent can solve it nor that there is a record to train on. A pass on a task image
whose Dockerfile does not settle whether the fix was within reach (`unverified`) is likewise kept
apart, as an `unresolved_pass`, until that image has been looked at.

A band describes the harness that produced the trials. --add-jobs pools a round's jobs with
those already recorded only when they ran under the same harness (scaffold, model and agent time
budget); a job that ran under another is left out with a warning unless --mix-harnesses is given.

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
--add-jobs NAME ... bands over those jobs and those already recorded in the output file, so
that the bands accumulate from one round to the next (a band describes the harness that
produced the trials: add jobs of a comparable harness).
"""

from __future__ import annotations

import argparse
import collections
import importlib.util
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


def load_view():
    spec = importlib.util.spec_from_file_location("pool_feedback_provenance", BLOCK_DIR.parent.parent / "scripts" / "sft_record_provenance.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def read_trials(jobs: list[Path], tasks_dir: Path | None = None) -> dict[str, dict]:
    """Per task: trial counts by outcome over every trial of every job, passes that were no repair, passes that took the fix."""
    view = load_view()
    references = {path.parent.parent.name: path for path in tasks_dir.glob("*/solution/fix.patch")} if tasks_dir else {}
    tasks: dict[str, dict] = collections.defaultdict(
        lambda: {"trials": 0, "solved": 0, "timeouts": 0, "environment_failures": 0, "agent_errors": 0,
                 "bad_passes": 0, "bad_pass_reasons": {}, "tainted_passes": 0, "tainted_pass_reasons": {}, "unresolved_passes": 0})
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
            if reward == 1.0:
                reference = references.get(task)
                judged = view.trial_integrity(result_path.parent, reference.read_text(errors="replace") if reference else None)
                problems = judged["problems"]
                if "leaked_solution" in problems:      # the task is sound; this trial is no evidence about it, whatever else is wrong
                    entry["trials"] -= 1
                    entry["solved"] -= 1
                    entry["tainted_passes"] += 1
                    entry["tainted_pass_reasons"]["leaked_solution"] = entry["tainted_pass_reasons"].get("leaked_solution", 0) + 1
                    continue
                if judged["layout"] == "unverified":  # was the fix within the agent's reach? the image does not say
                    entry["trials"] -= 1
                    entry["solved"] -= 1
                    entry["unresolved_passes"] += 1
                    continue
                if problems:
                    entry["bad_passes"] += 1
                    for problem in problems:
                        entry["bad_pass_reasons"][problem] = entry["bad_pass_reasons"].get(problem, 0) + 1
            if exception == "AgentTimeoutError":
                entry["timeouts"] += 1
            elif exception:
                entry["agent_errors"] += 1
    return dict(tasks)


def harness_of(job: Path) -> tuple | None:
    """What a job ran under: scaffold, model and the agent's time budget, read from its first trial."""
    for result_path in sorted(job.glob("*/result.json")):
        try:
            config = (json.loads(result_path.read_text(encoding="utf-8")).get("config") or {})
        except (OSError, json.JSONDecodeError, AttributeError):
            return None
        agent = config.get("agent") or {}
        return (agent.get("import_path"), agent.get("model_name"), config.get("agent_timeout_multiplier") or config.get("timeout_multiplier"))
    return None


def band(entry: dict, min_trials: int) -> str:
    """`impossible` needs min_trials completed, unsolved trials; the other bands min_trials scored trials.

    A task is `invalid` when every pass of it was no repair. One such pass beside a clean solve
    does not make it so: the task has given a record to learn from.
    """
    if entry["solved"] and entry["bad_passes"] == entry["solved"]:
        return "invalid"
    finished = entry["trials"] - entry["timeouts"] - entry["agent_errors"]
    if entry["solved"] == 0:
        return "impossible" if finished >= min_trials else "unknown"
    if entry["trials"] < min_trials:
        return "unknown"
    return "saturated" if entry["solved"] == entry["trials"] else "frontier"


def build(jobs: list[Path], min_trials: int, tasks_dir: Path | None = None) -> dict:
    trials = read_trials(jobs, tasks_dir)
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
    parser.add_argument("--add-jobs", nargs="*", metavar="NAME",
                        help="band over these jobs and those already recorded in --out: a task not rolled out in this round keeps what earlier ones showed")
    parser.add_argument("--jobs-dir", default=None, type=Path, help="override runtime_info.input.harbor_job.jobs_dir")
    parser.add_argument("--config", default=None, type=Path, help="tracer config naming the jobs directory")
    parser.add_argument("--min-trials", type=int, default=2, help="scored trials a task needs before it leaves `unknown`")
    parser.add_argument("--mix-harnesses", action="store_true", help="with --add-jobs: pool jobs that ran under another scaffold, model or time budget")
    parser.add_argument("--tasks-dir", type=Path, help="the task pool, for each task's reference solution (the leaked-solution check)")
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
    if args.add_jobs is not None:
        earlier = []
        if args.out.is_file():
            try:
                earlier = [Path(job).name for job in (json.loads(args.out.read_text(encoding="utf-8")).get("jobs") or [])]
            except (OSError, ValueError, AttributeError) as exc:
                print(f"WARNING: cannot read the jobs already recorded in {args.out} ({exc})", file=sys.stderr)
        names = sorted(set(earlier) | set(args.add_jobs))
        jobs = [root / name for name in names if (root / name).is_dir()]      # a job directory that is gone is dropped
        if not args.mix_harnesses:
            reference = harness_of(root / args.add_jobs[0])
            other = [job for job in jobs if job.name not in args.add_jobs and harness_of(job) not in (None, reference)]
            for job in other:
                print(f"WARNING: {job.name} ran under another harness {harness_of(job)} than {args.add_jobs[0]} {reference}; "
                      "not pooled (pass --mix-harnesses to pool it)", file=sys.stderr)
            jobs = [job for job in jobs if job not in other]
    report = build(jobs, args.min_trials, args.tasks_dir)
    if not report["bands"]:
        print(f"ERROR: no trial results under {', '.join(str(job) for job in jobs) or root}", file=sys.stderr)
        return 2
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"banded {len(report['bands'])} task(s) from {len(jobs)} job(s): {json.dumps(report['band_counts'])} -> {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
