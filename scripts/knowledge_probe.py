#!/usr/bin/env python3
"""General knowledge, asked of a served model: fixed items, one letter each, every answer written down.

Training on coding lessons alone can push other knowledge out. Before a trained model is trusted, it and the model
it came from are asked the same fixed multiple-choice items through the same endpoint an evaluation uses: no
reasoning, one item a request, the first option's letter read from each reply. The items are a public
benchmark's, drawn once with a fixed seed (`items.jsonl`, one item a line: id, subject, question, choices, answer).

    python3 scripts/knowledge_probe.py --items items.jsonl --base-url http://127.0.0.1:8100/v1 --model student \\
        [--key-env SERVING_API_KEY] [--thinking] [--out student.json]

The output (`--out`) is a JSON list with one value an item, in the items' order: 1 when the reply names the
answer, 0 when it names another option or none, and null when the request failed after its retries, which says
nothing about what the model knows. Beside it (`<out>.answers.json`) is every reply's letter and whether the item
could be asked, for looking into a difference. `scripts/paired_audit.py --knowledge` compares two such files item
by item. The key is read from the environment and never written.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

SCHEMA = "legoflow.knowledge_answers.v1"
SUMMARY = "General knowledge, asked of a served model: fixed items, one letter each, every answer written down."
SYSTEM = "Answer with the letter of the correct option and nothing else."
LETTER = re.compile(r"(?<![A-Za-z])[A-Da-d](?![A-Za-z])")     # a letter on its own: not the a of "answer" or the d of "idea"
THINKING = re.compile(r"<think>.*?(</think>|$)", re.S)
RETRIES, WAIT = 4, 5.0                  # a request is tried this many times, waiting longer between each


def question_of(item: dict) -> str:
    """An item as the model is asked it."""
    options = "\n".join(f"{'ABCD'[index]}. {choice}" for index, choice in enumerate(item["choices"]))
    return f"{item['question']}\n\n{options}\n\nAnswer:"


def letter_of(text: str) -> str | None:
    """The option a reply names: the first letter A to D that stands on its own after the reasoning is left out, or
    None when there is none."""
    found = LETTER.search(THINKING.sub("", str(text or "")))
    return found.group(0).upper() if found else None


def load(path: Path) -> list[dict]:
    """The items of a file, each with four options and an answer among them."""
    items = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            item = json.loads(line)
            valid = isinstance(item, dict) and item.get("id") and item.get("question") \
                and isinstance(item.get("choices"), list) and len(item["choices"]) == 4 \
                and item.get("answer") in "ABCD" and len(item["answer"]) == 1
        except ValueError:
            valid = False
        if not valid:
            raise ValueError(f"{path}, line {number}: an item is {{id, subject, question, choices: four, answer: A to D}}")
        items.append(item)
    if not items:
        raise ValueError(f"{path} holds no item")
    names = [item["id"] for item in items]
    if len(set(names)) != len(names):
        raise ValueError(f"{path} holds an item twice")
    return items


def ask(base_url: str, model: str, item: dict, key: str | None, thinking: bool) -> str:
    """What the model answered to one item; None when the endpoint failed after its retries."""
    body = {"model": model, "temperature": 0.0, "max_tokens": 8, "messages": [
        {"role": "system", "content": SYSTEM}, {"role": "user", "content": question_of(item)}],
        **({} if thinking else {"chat_template_kwargs": {"enable_thinking": False}})}
    for attempt in range(1, RETRIES + 1):
        request = urllib.request.Request(f"{base_url.rstrip('/')}/chat/completions", data=json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json",
                                                  **({"Authorization": f"Bearer {key}"} if key else {})})
        try:
            with urllib.request.urlopen(request, timeout=600) as response:
                reply = json.loads(response.read())
            return str(reply["choices"][0]["message"].get("content") or "")
        except (urllib.error.URLError, TimeoutError, KeyError, IndexError, TypeError, ValueError) as failure:
            if attempt == RETRIES:
                print(f"WARNING: {item['id']} could not be asked after {RETRIES} tries ({type(failure).__name__}: {failure}); "
                      "marked unavailable", file=sys.stderr)
                return None
            time.sleep(WAIT * attempt)
    return None


def probe(items: list[dict], asker) -> dict:
    """Every item's letter and whether it is the answer, in the items' order."""
    rows = []
    for item in items:
        reply = asker(item)
        rows.append({"id": item["id"], "subject": item.get("subject"), "answer": item["answer"],
                     "said": None if reply is None else letter_of(reply), "unavailable": reply is None})
    for row in rows:
        row["correct"] = not row["unavailable"] and row["said"] == row["answer"]
    asked = [row for row in rows if not row["unavailable"]]
    right = sum(row["correct"] for row in rows)
    return {"schema": SCHEMA, "items": len(rows), "asked": len(asked), "correct": right, "unanswered": len(rows) - len(asked),
            "accuracy": right / len(asked) if asked else None, "answers": rows}     # over what could be asked


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=SUMMARY)
    parser.add_argument("--items", type=Path, required=True)
    parser.add_argument("--base-url", required=True, help="the endpoint, up to and including /v1")
    parser.add_argument("--model", required=True, help="the served name")
    parser.add_argument("--key-env", default="SERVING_API_KEY", help="the environment variable that holds the key")
    parser.add_argument("--thinking", action="store_true", help="let the model reason before it answers")
    parser.add_argument("--out", type=Path, help="where the list of 1 and 0 is written; its answers beside it")
    args = parser.parse_args(argv if argv is not None else sys.argv[1:])
    try:
        import os
        items = load(args.items)
        report = probe(items, lambda item: ask(args.base_url, args.model, item, os.environ.get(args.key_env), args.thinking))
    except (OSError, ValueError, KeyError, TypeError) as failure:
        print(f"ERROR: {failure}", file=sys.stderr)
        return 2
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps([None if row["unavailable"] else int(row["correct"]) for row in report["answers"]]) + "\n",
                             encoding="utf-8")
        args.out.with_name(f"{args.out.stem}.answers{args.out.suffix}").write_text(
            json.dumps({key: value for key, value in report.items() if key != "answers"} | {"answers": report["answers"]},
                       indent=1) + "\n", encoding="utf-8")
    acc = "n/a" if report["accuracy"] is None else f"{report['accuracy']:.3f}"
    print(f"{report['correct']} of {report['items']} items right ({acc} of the {report['asked']} asked; "
          f"{report['unanswered']} could not be asked)")
    return 3 if report["asked"] == 0 else 0


if __name__ == "__main__":
    raise SystemExit(main())
