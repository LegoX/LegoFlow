#!/usr/bin/env python3
"""Which tasks of a finished Harbor job should run again?

A trial that died of infrastructure measures nothing about the model: the
environment never built or started, the agent process crashed, or the agent
gave up after a single turn without acting. Counting such a trial as a failure
(or dropping the task) silently shrinks and biases the evaluation.

Per task, over all of its trials in the job directory:

  retry   every trial is an infrastructure failure — nothing was measured
  keep    at least one trial produced a verifier reward (pass, fail, or a
          timed-out agent that was still scored). Not re-run: the existing
          policy is that a timed-out trial would only time out again.
          Also kept: every trial ran out of the agent's turn budget. Claude
          Code then exits with an error code, which Harbor records as an
          agent error, but a re-run is handed the same budget and stops at
          the same place. REASONS counts these tasks as `turn_cap`.

  build    the environment could not be built or started (Harbor's "Docker
           command failed"). Counted as an infrastructure failure above.

With --build-failures-only the list narrows to the tasks whose every trial is
a build failure, and everything else is excluded. That is the pass to run
under another image platform (scripts/harbor_repair.sh --platform
linux/amd64 on an arm64 host): a task that failed for another reason gains
nothing from emulation.

Tasks of the dataset that have no trial directory at all (the job was cut
short) are in neither list and so are not excluded: a re-run picks them up.

Output (lines made for a shell to read):
  RETRY=<n>
  EXCLUDE_ARGS=<--exclude-task-name ... for every task to keep>
  REASONS=<json: reason -> task count>
  QUIT=<n>                   only with --quit-since: tasks with a trial finished
                             in the last 15 minutes whose agent quit within
                             minutes of starting (with --quit-only, QUIT alone)

Usage:
  python3 scripts/harbor_trial_status.py --job-dir <job> [--max-one-turn 1] [--build-failures-only]
"""

from __future__ import annotations

import argparse
import collections
import datetime
import json
import sys
import time
from pathlib import Path

# The agent was given its full budget and still produced nothing scorable:
# re-running spends the same budget for the same result.
NOT_REPAIRED = {"AgentTimeoutError", "VerifierTimeoutError", "RewardFileNotFoundError",
                "RewardFileEmptyError", "VerifierOutputParseError", "VerifierError"}

# Harbor's error when an environment cannot be built or started. On an arm64
# host this is what a task image that only builds for amd64 looks like.
BUILD_FAILURE = "Docker compose command failed"


def is_build_failure(result: dict) -> bool:
    info = result.get("exception_info") or {}
    reward = (result.get("verifier_result") or {}).get("rewards", {}).get("reward")
    return reward is None and str(info.get("exception_message") or "").lstrip().startswith(BUILD_FAILURE)


def agent_turns(trial: Path) -> int | None:
    """Turns the agent took, from whatever transcript the scaffold left."""
    claude = trial / "agent" / "claude-code.txt"
    if claude.is_file():
        turns = []
        for event in transcript_events(claude):
            if event.get("type") == "result":
                try:
                    turns.append(int(event.get("num_turns")))
                except (ValueError, TypeError):
                    continue
        return max(turns) if turns else None
    return transcript_steps(trial / "agent" / "opencode.txt")


def transcript_events(path: Path):
    """JSON objects, one per line, from a scaffold transcript; anything else is skipped."""
    if not path.is_file():
        return []
    events = []
    for line in path.read_text(errors="replace").splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict):
                events.append(event)
    return events


def job_max_turns(job_dir: Path) -> int | None:
    """The agent's turn budget, from the job's own config (None when the scaffold has none)."""
    try:
        agents = json.loads((job_dir / "config.json").read_text(encoding="utf-8")).get("agents") or []
        max_turns = (agents[0].get("kwargs") or {}).get("max_turns")
        return int(max_turns) if max_turns is not None else None
    except (OSError, ValueError, IndexError, AttributeError, TypeError):
        return None


def hit_turn_cap(trial: Path, max_turns: int | None) -> bool:
    """The agent stopped because it ran out of turns.

    Claude Code may lose its final `error_max_turns` event: it exits with a
    large line still being written, and the transcript ends mid-line. So the
    turns are also counted from the assistant messages that did arrive, each
    API turn having its own message id."""
    events = transcript_events(trial / "agent" / "claude-code.txt")
    if any(event.get("type") == "result" and event.get("subtype") == "error_max_turns" for event in events):
        return True
    if not max_turns:
        return False
    ids = {event.get("message").get("id") for event in events
           if event.get("type") == "assistant" and isinstance(event.get("message"), dict)}
    return len(ids - {None, ""}) >= max_turns


def transcript_steps(path: Path) -> int | None:
    events = transcript_events(path)
    return sum(1 for event in events if event.get("type") == "step_start") if events else None


def trial_state(trial: Path, max_one_turn: int, max_turns: int | None = None) -> str:
    """'valid', 'infra', 'build', 'give_up' or 'turn_cap' for one trial directory."""
    try:
        result = json.loads((trial / "result.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return "infra"
    if not isinstance(result, dict) or not result.get("task_name"):
        return "infra"
    reward = (result.get("verifier_result") or {}).get("rewards", {}).get("reward")
    exception = (result.get("exception_info") or {}).get("exception_type")
    if is_build_failure(result):
        return "build"           # the environment never came up; nothing of the agent ran
    if reward == 1.0:
        return "valid"           # the tests pass on what the agent left; how its process ended does not
        # matter (a task that passes untouched is the task's defect, not this trial's)
    if exception in NOT_REPAIRED:
        return "keep"           # a full budget was spent and would only be spent again
    if exception and hit_turn_cap(trial, max_turns):
        return "turn_cap"       # the turn budget was spent; a re-run stops at the same place
    if exception:
        # The agent process died (crash, killed by the stall watchdog, lost its
        # environment). The verifier still scores the repository it left behind,
        # but that 0 is not a measurement of the model.
        return "infra"
    if reward is None:
        return "infra"
    turns = agent_turns(trial)
    if reward != 1.0 and turns is not None and turns <= max_one_turn:
        return "give_up"
    return "valid"


def classify(job_dir: Path, max_one_turn: int = 1, build_failures_only: bool = False) -> dict:
    states: dict[str, list[str]] = collections.defaultdict(list)
    max_turns = job_max_turns(job_dir)
    for result in sorted(job_dir.glob("*/result.json")):
        states[result.parent.name].append(trial_state(result.parent, max_one_turn, max_turns))
    by_task: dict[str, list[str]] = collections.defaultdict(list)
    for trial_name, trial_states in states.items():
        task = trial_name.rsplit("__", 1)[0]
        by_task[task].extend(trial_states)
    retry, keep = [], []
    reasons: collections.Counter = collections.Counter()
    for task in sorted(by_task):
        trial_states = by_task[task]
        if build_failures_only:
            # A pass under another platform re-runs only what never came up.
            if all(state == "build" for state in trial_states):
                retry.append(task)
                reasons["environment_build_failure"] += 1
            else:
                keep.append(task)
        elif "valid" in trial_states or "keep" in trial_states:
            keep.append(task)
        elif "turn_cap" in trial_states:
            keep.append(task)
            reasons["turn_cap"] += 1
        else:
            retry.append(task)
            reasons["give_up" if "give_up" in trial_states else "infrastructure_failure"] += 1
    return {"retry": retry, "keep": keep, "reasons": dict(sorted(reasons.items()))}


QUIT_MINUTES = 5     # an agent that exits with an error this fast never worked on the task


QUIT_WINDOW = 15 * 60     # an upstream that refuses every call shows up this fast


def agents_quit_since(job_dir: Path, since: float, now: float | None = None) -> list[str]:
    """Tasks with a trial finished in the last QUIT_WINDOW (and since `since`) whose agent
    exited with an error soon after starting. One task counts once.

    An agent whose every model call is rejected gives up seconds after its first
    one. Harbor retries it, then moves on to the next task, and each of those
    dies the same way: one quota that ran out consumed 99 trials in three hours.
    Such a trial still gets a verifier score, over a repository the agent never
    touched. Counted by task and over a window, because Harbor's own retries
    turn one task with a broken runtime into three such trials, and quits hours
    apart have nothing in common.
    """
    now = time.time() if now is None else now
    earliest = max(since, now - QUIT_WINDOW)
    quit_: set[str] = set()
    for result in sorted(job_dir.glob("*/result.json")):
        try:
            if result.stat().st_mtime < earliest:
                continue
            row = json.loads(result.read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(row, dict) or (row.get("exception_info") or {}).get("exception_type") != "NonZeroAgentExitCodeError":
            continue
        agent = row.get("agent_execution") or {}
        try:
            span = (datetime.datetime.fromisoformat(agent["finished_at"].replace("Z", "+00:00"))
                    - datetime.datetime.fromisoformat(agent["started_at"].replace("Z", "+00:00"))).total_seconds()
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
        if span < QUIT_MINUTES * 60:
            quit_.add(str(row.get("task_name") or result.parent.name.rsplit("__", 1)[0]))
    return sorted(quit_)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--job-dir", required=True, type=Path)
    parser.add_argument("--max-one-turn", type=int, default=1,
                        help="a scored-0 trial with at most this many agent turns counts as giving up (default 1)")
    parser.add_argument("--build-failures-only", action="store_true",
                        help="re-run only the tasks whose every trial failed to build or start its environment")
    parser.add_argument("--quit-since", type=float, default=None, metavar="EPOCH",
                        help="also print QUIT=<n>: tasks with a trial finished in the last 15 minutes whose agent quit soon after starting")
    parser.add_argument("--quit-only", action="store_true",
                        help="print QUIT=<n> alone, without reading every transcript for the repair lists")
    args = parser.parse_args()
    if not args.job_dir.is_dir():
        print(f"ERROR: job dir not found: {args.job_dir}", file=sys.stderr)
        return 2
    if args.quit_since is not None and args.quit_only:
        print(f"QUIT={len(agents_quit_since(args.job_dir, args.quit_since))}")
        return 0
    status = classify(args.job_dir, args.max_one_turn, args.build_failures_only)
    print(f"RETRY={len(status['retry'])}")
    print("EXCLUDE_ARGS=" + " ".join(f"--exclude-task-name {task}" for task in status["keep"]))
    print("REASONS=" + json.dumps(status["reasons"], sort_keys=True))
    if args.quit_since is not None:
        print(f"QUIT={len(agents_quit_since(args.job_dir, args.quit_since))}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
