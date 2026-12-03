#!/usr/bin/env python3
"""The lessons of a round, from the trials a certification certified: one line for each action that is to be taught.

    python3 scripts/make_lessons.py --job <certify job dir> --source handoff --sibling active \\
        --tokenizer <name or path> [--template <chat template>] [--cutoff 4096] [--out lessons.jsonl]

A certification (`certify_agent.py`) leaves `agent/lesson.json` in each trial: the lessons a rollout still teaches
and the history each keeps, every message of the history carrying the event it came from and who made it. This
writes, for each action that is to be taught, one line in the form `select_lessons.py` and `round_fork.py` read:

  {id, task, source, sibling, solver, target, target_event, target_actor, lesson, final,
   labels, content_sha256, certified, messages, tools}

`messages` is the task and the kept history up to and including that action, which is the last message; `target`
is its place among them. A continuation by a teacher teaches the teacher's actions only: what the student did
before is shown and supervises nothing. A solve by the student alone teaches the student's actions. `labels` is
how many tokens the action supervises once the window is cut, and `final` says whether the action is the last of
its lesson; the last action of the repair lesson is the one that reached the first passing state.

The source follows what happened, not the job: a trial the student solved by itself is the collector's whatever
the job was meant to collect; a handoff the teacher had to start itself, since its student kept no snapshot, is
the teacher's own repair and is inherited. A record with an error, nothing to teach, or a pass that did not come
again teaches nothing and is counted. Nothing is appended: the output is this job's lessons alone.

`--sibling` is the child whose collector made the lessons (`round_fork.py`): `active` for the student that is
being trained, `frozen` for the collector that never changed, `teacher_only` for the teacher's own repairs, which
every child inherits and which are therefore written once for each of the three.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import sys
from pathlib import Path

SCHEMA = "legoflow.lesson.v1"
SUMMARY = "The lessons of a round: one line for each action a certification says is to be taught."
ROOT = Path(__file__).resolve().parent
SYSTEM = ("You are fixing one issue in a repository. Use the shell tool to read files and to edit them. "
          "When the work is done, call finish.")
SHELL = {"type": "function", "function": {"name": "shell", "description": "Run one shell command in the repository and show its output.",
                                         "parameters": {"type": "object", "properties": {"command": {"type": "string"}},
                                                        "required": ["command"]}}}
FINISH = {"type": "function", "function": {"name": "finish", "description": "End the attempt.", "parameters": {"type": "object",
                                                                                                               "properties": {}}}}
TOOL_SCHEMA = [SHELL, FINISH]                     # the tools the student is given when it collects, and when it is scored


def _load(name: str, folder: Path):
    spec = importlib.util.spec_from_file_location(name, folder / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(name, module)
    spec.loader.exec_module(module)
    return module


windows = _load("decision_windows", ROOT.parent / "blocks" / "trainer" / "scripts")


def digest(messages: list[dict]) -> str:
    return hashlib.sha256(json.dumps(messages, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def source_of(record: dict, given: str) -> str:
    """A record's source by what happened in it."""
    if record.get("kind") == "probe":
        return "collector" if record.get("solver") == "student" else "inherited"   # whose work it was, as the record says
    if record.get("kind") == "handoff" and not record.get("continued"):
        return "inherited"                            # the teacher had to start the task itself
    return given


def taught_actor(record: dict) -> str:
    """Whose actions a record teaches: the teacher's when a teacher continued the student, else whoever the record
    says did the work."""
    return "teacher" if record.get("teacher_boundary") else str(record.get("solver") or "student")


def shown(messages: list[dict]) -> list[dict]:
    """The messages as the trainer reads them: without what only the cutting used."""
    return [{key: value for key, value in message.items() if key not in ("edited", "actor", "event", "overwrites")}
            for message in messages]


def lines_of(record: dict, tokenizer, cutoff: int, source: str, sibling: str) -> list[dict]:
    """One line for each action of a certification's records that is to be taught; empty when it teaches nothing."""
    certificate = record.get("certificate") or {}
    if record.get("error") or not record.get("lessons") or certificate.get("confirmed") is not True:
        return []
    history, actor, lines = record.get("history") or [], taught_actor(record), []
    opening = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": str(record.get("instruction") or "")}]
    for taught in record["lessons"]:
        wanted = set(taught["events"])
        kept = [message for message in history if message.get("event") in wanted]      # by the event's own id, never its place
        for position, message in enumerate(kept):
            if message.get("role") != "assistant" or message.get("actor") != actor:
                continue                              # shown, not taught: another actor's action, or a tool's answer
            messages = opening + kept[:position + 1]
            decision = windows.decide(tokenizer, messages, TOOL_SCHEMA, cutoff, boundary=len(messages) - 1)
            if decision["rejected"] or len(decision["windows"]) != 1:
                continue
            labels = sum(1 for label in decision["windows"][0]["labels"] if label != windows.IGNORE)
            if not labels:
                continue
            kind = source_of(record, source)
            lines.append({"schema": SCHEMA, "id": f"{record['task']}:{kind}:{message['event']}", "task": record["task"],
                          "source": kind, "sibling": sibling, "solver": record.get("solver"), "labels": labels,
                          "target": len(messages) - 1, "target_event": message["event"], "target_actor": actor,
                          "lesson": taught["kind"], "final": message["event"] == taught["events"][-1],
                          "content_sha256": digest(messages), "certified": True, "messages": shown(messages), "tools": TOOL_SCHEMA})
    return lines


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=SUMMARY)
    parser.add_argument("--job", type=Path, required=True, help="the certification job's directory")
    parser.add_argument("--source", choices=("collector", "handoff", "inherited"), required=True)
    parser.add_argument("--sibling", required=True, choices=("active", "frozen", "teacher_only"),
                        help="the child whose collector made these lessons")
    parser.add_argument("--tokenizer", required=True, help="the student's tokenizer, by name or path")
    parser.add_argument("--template", type=Path, help="the chat template the student is trained and served with, when it is not the tokenizer's own")
    parser.add_argument("--cutoff", type=int, default=4096)
    parser.add_argument("--out", type=Path, help="where the lines are written (the default prints them)")
    args = parser.parse_args(argv if argv is not None else sys.argv[1:])
    try:
        from transformers import AutoTokenizer  # the student's own tokenizer
        tokenizer = AutoTokenizer.from_pretrained(args.tokenizer)
        if args.template is not None:
            tokenizer.chat_template = args.template.read_text(encoding="utf-8")
        rendering = windows.from_transformers(tokenizer)
        records = [json.loads(path.read_text(encoding="utf-8")) for path in sorted(args.job.glob("*/agent/lesson.json"))]
        made = [(record, lines_of(record, rendering, args.cutoff, args.source, args.sibling)) for record in records]
    except ImportError as failure:
        print(f"ERROR: no tokenizer here ({failure}); run where transformers is installed", file=sys.stderr)
        return 2
    except (OSError, ValueError, KeyError, TypeError) as failure:
        print(f"ERROR: {failure}", file=sys.stderr)
        return 2
    lines = [line for _, lines_of_one in made for line in lines_of_one]
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text("".join(json.dumps(line, ensure_ascii=False) + "\n" for line in lines), encoding="utf-8")
    with_errors = [record for record, _ in made if record.get("error")]
    print(f"{len(lines)} actions from {sum(1 for _, one in made if one)} of {len(records)} certified trials "
          f"({len(with_errors)} with an error, {sum(1 for record, _ in made if not record.get('lessons'))} with nothing to teach, "
          f"{sum(1 for record, _ in made if (record.get('certificate') or {}).get('confirmed') is False)} whose pass did not come again)")
    if not records:
        return 2
    return 3 if len(with_errors) == len(records) else 0   # a certification in which every trial failed is a failed stage


if __name__ == "__main__":
    raise SystemExit(main())
