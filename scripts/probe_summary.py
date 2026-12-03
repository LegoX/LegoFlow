#!/usr/bin/env python3
"""The day-one number that says whether a small model can collect its own experience.

Before anything is trained, the original model is asked to make a real edit on each of sixteen training-side
issues, within six calls, through the production proxy (`scripts/probe_agent.py`). This reads what the probes
wrote (`<job>/<trial>/agent/probe.json`) and says:

- how many tasks were probed, on how many the model made a legal edit, and what fraction that is, over the probes
  that reached the model (a trial whose container had no repository, or whose endpoint never answered, wrote a
  record with no call: it is unmeasured, not a failure to edit);
- how many calls were attempted and how many were accepted (parsed), which catches a failure the fraction alone
  hides: a model whose calls are refused has a parser or template problem, not a coding one;
- the mean number of calls before the first edit, and how many probes never reached the model.

And the decision Astra fixed before any result, made only when a record of every one of the issues is there (a job
that reached fewer leaves it undecided, and the command exits with 3):

- eight or more of sixteen: proceed with both student sources (own solves and handoffs);
- one to seven: prioritize the teacher's handoffs and repeat after the bootstrap;
- none: diagnose template, parser and endpoint with a known-good call before buying anything.
Each share is over the probes that reached the model: a trial whose container had no repository, or whose endpoint
never answered, wrote a record with no call and is left out of both counts.

Usage:
  python3 scripts/probe_summary.py --job <probe job dir> [--of 16] [--out summary.json]
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

SCHEMA = "legoflow.probe_summary.v1"
SUMMARY = "How many training-side issues a small model made a real edit on in its few calls, and what that decides."


def decision_of(edits: int, of: int, reached: int | None = None) -> str:
    """The decision fixed before any result. It is made on a probe job in which the model was reached on every
    issue: fewer probes may be a job that died or a container that never started, which says nothing about whether
    the model can edit."""
    if reached is not None and reached < of:
        return f"undecided: the model was reached on {reached} of {of} probes; finish the probe job first"
    if edits == 0:
        return "diagnose the template, the parser and the endpoint with a known-good call before buying anything"
    if edits * 2 >= of:
        return "both student sources"
    return "handoffs first, repeat after the bootstrap"


def summarize(job: Path, of: int = 16) -> dict:
    """What the probes under a job directory say, all together and task by task. A task Harbor ran more than once
    counts once, by its first record."""
    per_task: dict[str, dict] = {}
    for path in sorted(job.glob("*/agent/probe.json")):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(record, dict):
            continue
        task = str(record.get("task") or path.parent.parent.name.rsplit("__", 1)[0])
        if task in per_task:
            continue
        events = [event for event in record.get("events") or [] if isinstance(event, dict)]
        per_task[task] = {
            "task": task, "legal_edit": record.get("first_legal_edit") is not None,
            "first_legal_edit": record.get("first_legal_edit"), "calls": len(events),
            "accepted": sum(1 for event in events if event.get("parsed")),
            "unreached": not events and bool(record.get("error")),
            "error": record.get("error"),
        }
    rows = list(per_task.values())
    reached = [row for row in rows if row["calls"]]
    edits = sum(1 for row in rows if row["legal_edit"])
    attempts = sum(row["calls"] for row in rows)
    accepted = sum(row["accepted"] for row in rows)
    calls_to_edit = [row["first_legal_edit"] for row in rows if row["first_legal_edit"] is not None]
    decision = decision_of(edits, of, len(reached))
    return {"schema": SCHEMA, "job": str(job), "tasks": len(rows), "reached": len(reached), "legal_edits": edits,
            "fraction": edits / len(reached) if reached else 0.0, "of": of,
            "attempts": attempts, "parsed": accepted,
            "accepted_over_attempted": accepted / attempts if attempts else None,
            "mean_calls_to_edit": sum(calls_to_edit) / len(calls_to_edit) if calls_to_edit else None,
            "unreached": sum(1 for row in rows if row["unreached"]),
            "decided": not decision.startswith("undecided"), "decision": decision, "per_task": rows}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=SUMMARY)
    parser.add_argument("--job", type=Path, required=True)
    parser.add_argument("--of", type=int, default=16, help="how many issues were meant to be probed")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv if argv is not None else sys.argv[1:])
    if not args.job.is_dir():
        print(f"ERROR: no job at {args.job}", file=sys.stderr)
        return 2
    summary = summarize(args.job, args.of)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(summary, indent=1) + "\n", encoding="utf-8")
    print(f"{summary['legal_edits']} of {summary['reached']} reached probes edited in {summary['attempts']} calls "
          f"({summary['parsed']} accepted); decision: {summary['decision']}")
    return 0 if summary["decided"] else 3         # nothing is decided on a probe job that did not reach every issue


if __name__ == "__main__":
    raise SystemExit(main())
