#!/usr/bin/env python3
"""What each assignment cost, beside whether it solved its task.

A fine-tuned model may solve more tasks by spending more, or the other way round, so a pass rate alone says nothing
about efficiency. This joins, for one assignment, the task's trials, their states and the proxy's trajectory (one line
a request to the model) into one row, and sums the rows three ways: in total, per solve and per assignment.

- An assignment is one task of one repeat: a job and its repair passes (`<job>-rpr<N>`) are one repeat, and a trial
  the repair pass re-ran stays under the assignment it belongs to, with its cost.
- A turn is one assistant decision delivered to the agent, the finish included: a request the model answered.
- Every request the proxy made is counted once (`attempts`), the ones that failed too (`retries`), with the full
  prompt, cached tokens included, and everything generated, reasoning and arguments.
- `tool_calls` are the calls the model made, `invalid_calls` the ones whose arguments are not JSON.
- A trial whose environment never came up, or whose agent process died, measured nothing of the model (`infra`,
  `build`); its cost is kept and its reward is not. A trial that gave up after one turn or ran out of its budget is
  a measured failure (`finished_early`, `budget_exhausted`), by `scripts/harbor_trial_status.py`'s rule.
- `model_seconds` is the sum of the time the model spent on this assignment's requests; requests overlap, so it
  can exceed the clock. `busy_seconds` is the time during which at least one was being answered, which is the least
  of the card the assignment occupied, and `card_hours` is that in hours. `wall_seconds` is the agent's running time.
- `missing_usage` marks an assignment where the model answered and the proxy recorded no usage: its tokens are
  then too low, and the report says how many rows are marked. The command exits with 3 when any is marked, since a
  report with tokens missing can make its model look cheaper; `--allow-missing-usage` takes the report all the same.
- `occupied_hours` is the clock from the first trial's start to the last trial's end over the jobs given, and
  `throughput` the assignments that measured the model per that hour: what a budget of card-hours buys.

Usage, from blocks/evaluator:
  python3 scripts/efficiency_metrics.py --job <job dir> [--job <its repair pass> ...] --out metrics.json

Writes `legoflow.efficiency.v1`: the rows, the totals, and `per_solve` (totals over the assignments that solved
their task; null when none did) and `per_assignment` (totals over the assignments that measured the model).
shortcut: a stream the proxy guard re-issued leaves two answered requests for one turn, so `turns` can exceed the
decisions by the number of re-issues; count them in the job's `proxy_guard.jsonl` when they matter.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from datetime import datetime
from pathlib import Path

SCHEMA = "legoflow.efficiency.v1"
SUMMARY = "What each assignment cost, beside whether it solved its task."
BLOCK = Path(__file__).resolve().parents[1]
STATUS = BLOCK.parent.parent / "scripts" / "harbor_trial_status.py"
UNMEASURED = ("infra", "build")
RATES = ("turns", "input_tokens", "output_tokens", "card_hours")
RESOURCES = ("turns", "input_tokens", "cached_tokens", "output_tokens", "reasoning_tokens", "attempts", "retries",
             "tool_calls", "invalid_calls", "model_seconds", "busy_seconds", "wall_seconds", "card_hours")
_spec = importlib.util.spec_from_file_location("harbor_trial_status", STATUS)
assert _spec is not None and _spec.loader is not None
status = importlib.util.module_from_spec(_spec)
sys.modules.setdefault(_spec.name, status)
_spec.loader.exec_module(status)                    # the loop's one rule for a trial that measured nothing


def integer(value: object) -> int | None:
    """A non-negative whole number as the file wrote it; None for anything else."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        return None
    return int(value)


def add(total: dict, key: str, value: int | float | None) -> None:
    if value:
        total[key] += value


def family_of(name: str) -> str:
    """A job's name without a repair pass's suffix (`<job>-rpr<N>`)."""
    position = name.find("-rpr")
    return name[:position] if position > 0 else name


def tool_calls_of(response: dict) -> tuple[int, int]:
    """The calls the model made in one reply, and the ones whose arguments are not JSON; OpenAI's and Anthropic's
    reply shapes."""
    choices = response.get("choices") if isinstance(response.get("choices"), list) else []
    message = (choices[0] or {}).get("message") if choices and isinstance(choices[0], dict) else {}
    calls = [call.get("function") or {} for call in (message or {}).get("tool_calls") or response.get("tool_calls") or []
             if isinstance(call, dict)]
    calls += [{"name": block.get("name"), "arguments": block.get("input")}
              for block in response.get("content") or [] if isinstance(block, dict) and block.get("type") == "tool_use"]
    invalid = 0
    for call in calls:
        if isinstance(call.get("arguments"), str):
            try:
                json.loads(call["arguments"])
            except ValueError:
                invalid += 1
    return len(calls), invalid


def usage_of(line: dict) -> tuple[int | None, int | None, int, int]:
    """Prompt tokens (cached included), generated tokens, cached and reasoning tokens of one answered request; the
    first two are None when the proxy recorded none."""
    usage = line.get("usage")
    if not isinstance(usage, dict):
        return None, None, 0, 0
    prompt_details, completion_details = usage.get("prompt_tokens_details"), usage.get("completion_tokens_details")
    if not isinstance(prompt_details, dict):
        prompt_details = {}
    if not isinstance(completion_details, dict):
        completion_details = {}
    if "prompt_tokens" in usage:
        prompt = integer(usage["prompt_tokens"])                   # the whole prompt, cached tokens included
    elif "input_tokens" in usage:
        prompt = integer(usage["input_tokens"])                    # Anthropic leaves the cached ones out: put them back
        prompt = None if prompt is None else prompt + (integer(usage.get("cache_read_input_tokens")) or 0) \
            + (integer(usage.get("cache_creation_input_tokens")) or 0)
    else:
        prompt = None
    generated = (integer(usage["completion_tokens"]) if "completion_tokens" in usage else integer(usage.get("output_tokens")))
    cached = integer(prompt_details.get("cached_tokens")) or integer(usage.get("cache_read_input_tokens")) or 0
    return prompt, generated, cached, integer(completion_details.get("reasoning_tokens")) or 0


def trajectory_of(trial: Path, total: dict) -> bool:
    """Add one trial's trajectory to `total`; say whether an answered request came without its usage."""
    path = trial / "agent" / "litellm-trajectory.jsonl"
    if not path.is_file():
        return False
    missing = False
    spans = total.setdefault("_spans", [])
    with path.open(encoding="utf-8", errors="replace") as handle:
        for text in handle:
            try:
                line = json.loads(text)
            except ValueError:
                continue
            if not isinstance(line, dict):
                continue
            add(total, "attempts", 1)
            add(total, "model_seconds", (line.get("duration_ms") or 0) / 1000)
            if isinstance(line.get("request_time"), (int, float)) and isinstance(line.get("duration_ms"), (int, float)):
                spans.append((line["request_time"], line["request_time"] + line["duration_ms"] / 1000))
            if not line.get("success"):
                add(total, "retries", 1)
                continue
            add(total, "turns", 1)
            prompt, generated, cached, reasoning = usage_of(line)
            missing = missing or prompt is None or generated is None
            for key, value in (("input_tokens", prompt), ("output_tokens", generated), ("cached_tokens", cached),
                               ("reasoning_tokens", reasoning)):
                add(total, key, value)
            response = line.get("response") if isinstance(line.get("response"), dict) else line.get("response_body")
            calls, invalid = tool_calls_of(response if isinstance(response, dict) else {})
            add(total, "tool_calls", calls)
            add(total, "invalid_calls", invalid)
    return missing


def moment(text: object) -> datetime | None:
    """A timestamp as Harbor writes it, or None."""
    try:
        return datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


def seconds_between(start: object, end: object) -> float:
    """Seconds from one timestamp to the next; 0 when either is missing."""
    try:
        return max(0.0, (datetime.fromisoformat(str(end).replace("Z", "+00:00"))
                         - datetime.fromisoformat(str(start).replace("Z", "+00:00"))).total_seconds())
    except (TypeError, ValueError):
        return 0.0


def busy_seconds(spans: list[tuple[float, float]]) -> float:
    """How long at least one request was being answered: the length of the union of the requests' intervals."""
    busy, end = 0.0, float("-inf")
    for start, stop in sorted(spans):
        busy += max(0.0, stop - max(start, end))
        end = max(end, stop)
    return busy


def pass_number(name: str) -> int:
    """A repair pass's number (`<job>-rpr3` gives 3); 0 for the job itself."""
    tail = name.split("-rpr", 1)[1] if "-rpr" in name else ""
    return int(tail) if tail.isdigit() else 0


def reward_of(result: dict) -> float | None:
    try:
        reward = ((result.get("verifier_result") or {}).get("rewards") or {}).get("reward")
        return None if reward is None else float(reward)
    except (AttributeError, TypeError, ValueError):
        return None


def measure(jobs: list[Path]) -> dict:
    """One row an assignment over the jobs given, and the totals and rates over the rows."""
    rows: dict[tuple[str, str], dict] = {}
    moments: list[datetime] = []
    repeats = {family: number for number, family in enumerate(sorted({family_of(job.name) for job in jobs}), start=1)}
    for job in jobs:
        family = family_of(job.name)
        max_turns = status.job_max_turns(job)
        for path in sorted(job.glob("*/result.json")):
            try:
                result = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(result, dict) or not result.get("task_name"):
                continue
            key = (f"{repeats[family]}:{family}", str(result["task_name"]))
            row = rows.setdefault(key, {"assignment": ":".join(key), "task": key[1], "job": family, "trials": [],
                                        "state": "infra", "solved": False, **dict.fromkeys(RESOURCES, 0),
                                        "missing_usage": False, "max_turns": max_turns})
            row["trials"].append(path.parent.name)
            row["_state"] = row.get("_state", (-1, -1, status.trial_state(path.parent, 1, max_turns)))
            row["missing_usage"] = trajectory_of(path.parent, row) or row["missing_usage"]
            execution = result.get("agent_execution") or result
            add(row, "wall_seconds", seconds_between(execution.get("started_at"), execution.get("finished_at")))
            moments += [found for found in (moment(execution.get("started_at")), moment(execution.get("finished_at"))) if found]
            state = status.trial_state(path.parent, 1, max_turns)
            if state not in UNMEASURED:                      # the last pass's trial that measured the model decides
                row["_state"] = max(row["_state"], (pass_number(job.name), len(row["trials"]), state))
                row["solved"] = row["solved"] or reward_of(result) == 1.0
    for row in rows.values():
        row["trials"].sort()
        row["state"] = row.pop("_state")[2]
        spans = row.pop("_spans", [])
        row["busy_seconds"] = round(busy_seconds(spans), 3) if spans else row["model_seconds"]
        row["card_hours"] = row["busy_seconds"] / 3600
        row["finished_early"] = row["state"] == "give_up"
        row["budget_exhausted"] = row["state"] in ("keep", "turn_cap")
    ordered = [rows[key] for key in sorted(rows)]
    totals: dict = dict.fromkeys(RESOURCES, 0)
    for row in ordered:
        for key in RESOURCES:
            add(totals, key, row[key])
    measured = sum(1 for row in ordered if row["state"] not in UNMEASURED)
    hours = (max(moments) - min(moments)).total_seconds() / 3600 if len(moments) > 1 else 0.0
    return {"schema": SCHEMA, "jobs": [job.name for job in jobs], "rows": ordered, "totals": totals,
            "per_solve": rate(totals, sum(1 for row in ordered if row["solved"])),
            "per_assignment": rate(totals, measured), "measured": measured,
            "occupied_hours": round(hours, 4), "throughput": measured / hours if hours > 0 else None,
            "rows_with_missing_usage": sum(1 for row in ordered if row["missing_usage"])}


def rate(totals: dict, count: int) -> dict | None:
    """The totals over `count` assignments; None when there are none, since a cost over nothing is undefined."""
    if not count:
        return None
    return {"assignments": count, **{key: totals[key] / count for key in RATES}}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=SUMMARY)
    parser.add_argument("--job", type=Path, action="append", required=True, help="a job directory; repeat for its repair passes")
    parser.add_argument("--out", type=Path, help="where the report is written as JSON")
    parser.add_argument("--allow-missing-usage", action="store_true",
                        help="take the report although the proxy recorded no usage for some assignment")
    args = parser.parse_args(argv if argv is not None else sys.argv[1:])
    for job in args.job:
        if not job.is_dir():
            print(f"ERROR: no job at {job}", file=sys.stderr)
            return 2
    if len({job.resolve() for job in args.job}) != len(args.job):
        print("ERROR: a job is given twice, and its cost would be counted twice", file=sys.stderr)
        return 2
    report = measure(args.job)
    if args.out:
        args.out.write_text(json.dumps(report, indent=1) + "\n", encoding="utf-8")
    solved = sum(1 for row in report["rows"] if row["solved"])
    measured = report["per_assignment"]["assignments"] if report["per_assignment"] else 0
    rate_hour = f"{report['throughput']:.2f} measured assignments an hour" if report["throughput"] else "no clock to read"
    print(f"{len(report['rows'])} assignments over {len(report['jobs'])} job(s): {solved} solved of {measured} measured, "
          f"{report['totals']['turns']} turns, {report['rows_with_missing_usage']} with usage missing; "
          f"{report['occupied_hours']} hours occupied, {rate_hour}")
    if report["rows_with_missing_usage"] and not args.allow_missing_usage:
        print("ERROR: the proxy recorded no usage for some assignment, so its tokens are too low to compare; "
              "pass --allow-missing-usage to take the report all the same", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
