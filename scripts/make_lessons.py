#!/usr/bin/env python3
"""The lessons of a round, from the trials a certification certified, each as the student would be shown it.

    python3 scripts/make_lessons.py --job <certify job dir> --source handoff --sibling student-S1 \\
        --tokenizer <name or path> [--cutoff 4096] [--out lessons.jsonl]

A certification (`certify_agent.py`) leaves `agent/lesson.json` in each trial: the lessons a rollout still teaches
and the history each keeps. This renders each of them with the student's own chat template and tokenizer
(`decision_windows.py`, in the Trainer) and writes one line a window, in the form `select_lessons.py` and
`round_fork.py` read:

  {id, task, source, sibling, labels, content_sha256, certified, messages, tools}

A window is the task, the longest run of messages that leads to one action and fits `cutoff` tokens, and that
action; `labels` is how many tokens it supervises. In a continuation only the teacher's actions are taught: what
the student did before is shown and supervises nothing. A lesson whose every action is the student's own is a
solve of the collector's, whatever `--source` says; so is a handoff trial the teacher had to start itself, since
its student kept no snapshot: that is the teacher's own repair, inherited. A record with an error, nothing to
teach, or a pass that did not come again teaches nothing and is counted. Nothing is appended: the output is this
job's lessons alone, to be concatenated with the others'.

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
SUMMARY = "The lessons of a round, from the trials a certification certified, each as the student would be shown it."
ROOT = Path(__file__).resolve().parent
SYSTEM = ("You are fixing one issue in a repository. Use the shell tool to read files and to edit them. "
          "When the work is done, call finish.")
TOOL_SCHEMA = [{"type": "function", "function": {"name": "shell", "description": "Run one shell command in the repository and show its output.",
                                                  "parameters": {"type": "object", "properties": {"command": {"type": "string"}},
                                                                 "required": ["command"]}}}]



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


def shown_of(window: dict, messages: list[dict]) -> list[dict]:
    """The messages one window was rendered from, the task first: the run it keeps, without what only the cutting used."""
    indexes = [span["index"] for span in window["spans"] if span["role"] != "task"]
    first = min(indexes, default=len(messages))
    return [{key: value for key, value in message.items() if key not in ("edited", "actor")}
            for message in messages[:2] + messages[first:max(indexes, default=first - 1) + 1]]


def windows_of(record: dict, tokenizer, cutoff: int, source: str, sibling: str) -> list[dict]:
    """One line a window of a certification's lessons; empty when the record teaches nothing."""
    certificate = record.get("certificate") or {}
    if record.get("error") or not record.get("lessons") or certificate.get("confirmed") is not True:
        return []
    history, lines = record.get("history") or [], []
    source = "inherited" if record.get("continued") is False else source     # the teacher started it itself
    opening = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": str(record.get("instruction") or "")}]
    for taught in record["lessons"]:
        wanted = set(taught["events"])
        kept = [message for index, message in enumerate(history) if f"call-{index // 2 + 1}" in wanted]
        if not kept:
            continue
        student = record.get("teacher_boundary") or 0
        prefix = sum(1 for event in taught["events"] if int(event.rsplit("-", 1)[1]) <= student)
        kind = "collector" if prefix == len(taught["events"]) else source     # the student's own solve, all of it
        messages = opening + kept
        boundary = 2 + 2 * prefix if 0 < prefix < len(taught["events"]) else None
        for window in windows.decide(tokenizer, messages, TOOL_SCHEMA, cutoff, boundary)["windows"]:
            labels = sum(1 for label in window["labels"] if label != windows.IGNORE)
            if not labels:
                continue
            shown = shown_of(window, messages)
            lines.append({"schema": SCHEMA, "id": f"{record['task']}:{kind}:{taught['kind']}:{len(lines)}",
                          "task": record["task"], "source": kind, "sibling": sibling, "labels": labels,
                          "content_sha256": digest(shown), "certified": True, "messages": shown, "tools": TOOL_SCHEMA})
    return lines


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=SUMMARY)
    parser.add_argument("--job", type=Path, required=True, help="the certification job's directory")
    parser.add_argument("--source", choices=("collector", "handoff", "inherited"), required=True)
    parser.add_argument("--sibling", required=True, choices=("active", "frozen", "teacher_only"),
                        help="the child whose collector made these lessons")
    parser.add_argument("--tokenizer", required=True, help="the student's tokenizer, by name or path")
    parser.add_argument("--cutoff", type=int, default=4096)
    parser.add_argument("--out", type=Path, help="where the lines are written (the default prints them)")
    args = parser.parse_args(argv if argv is not None else sys.argv[1:])
    try:
        from transformers import AutoTokenizer  # the student's own tokenizer
        tokenizer = windows.from_transformers(AutoTokenizer.from_pretrained(args.tokenizer))
        records = [json.loads(path.read_text(encoding="utf-8")) for path in sorted(args.job.glob("*/agent/lesson.json"))]
        made = [(record, windows_of(record, tokenizer, args.cutoff, args.source, args.sibling)) for record in records]
    except ImportError as failure:
        print(f"ERROR: no tokenizer here ({failure}); run where transformers is installed", file=sys.stderr)
        return 2
    except (OSError, ValueError, KeyError, TypeError) as failure:
        print(f"ERROR: {failure}", file=sys.stderr)
        return 2
    lines = [line for _, lines_of in made for line in lines_of]
    if args.out:
        args.out.write_text("".join(json.dumps(line, ensure_ascii=False) + "\n" for line in lines), encoding="utf-8")
    with_lessons = sum(1 for _, lines_of in made if lines_of)
    print(f"{len(lines)} windows from {with_lessons} of {len(records)} certified trials "
          f"({sum(1 for record, _ in made if record.get('error'))} with an error, "
          f"{sum(1 for record, _ in made if not record.get('lessons'))} with nothing to teach, "
          f"{sum(1 for record, _ in made if (record.get('certificate') or {}).get('confirmed') is False)} whose pass did not come again)")
    return 0 if records else 2


if __name__ == "__main__":
    raise SystemExit(main())
