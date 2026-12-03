#!/usr/bin/env python3
"""Check a one-card training's files with the trainer that will read them, before the card is spent.

    "$ENV_DIR/bin/python" blocks/trainer/scripts/check_records.py --yaml <run dir>/train.yaml [--show 1]

Run inside the environment `train_qlora.sh` builds, on the machine that holds the student's base model. It does
what the trainer does in its first steps and stops before any weight is loaded:

- the YAML is read by the pinned LLaMA-Factory's own parser, which refuses a setting it does not know;
- the dataset is registered and read as its reader reads it, with the tokenizer and the chat template the run
  will use;
- every record becomes one sequence, and what it supervises is the record's own last action, ending in the
  template's end-of-turn marker. A record that supervises nothing, or something else, is named and refused.

Exit status: 0 when every record passes, 2 otherwise.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import yaml

IGNORE = -100                                  # where the loss does not look, as the trainer marks it
SUMMARY = "Check a training's YAML and records with the trainer that will read them."


def commands_of(record: dict) -> list[str]:
    """The commands of a record's last action, as its last assistant message gives them."""
    last = (record.get("messages") or [{}])[-1]
    found = []
    for call in (last.get("tool_calls") if isinstance(last, dict) else None) or []:
        arguments = (call.get("function") or {}).get("arguments")
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments)
            except ValueError:
                arguments = {}
        if isinstance(arguments, dict) and arguments.get("command") is not None:
            found.append(str(arguments["command"]))
    return found


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=SUMMARY)
    parser.add_argument("--yaml", type=Path, required=True, help="the run's train.yaml, written by qlora_config.py")
    parser.add_argument("--show", type=int, default=0, help="print what this many records supervise, first ones first")
    args = parser.parse_args(argv if argv is not None else sys.argv[1:])
    try:
        from llamafactory.data import get_dataset, get_template_and_fix_tokenizer
        from llamafactory.hparams import get_train_args
        from llamafactory.model.loader import load_tokenizer
    except ImportError as failure:
        print(f"ERROR: run this inside the trainer's own environment ({failure})", file=sys.stderr)
        return 2
    try:
        config = yaml.safe_load(args.yaml.read_text(encoding="utf-8"))
        model_args, data_args, training_args, *_ = get_train_args(config)           # the pin refuses a setting it does not know
        info = json.loads((Path(config["dataset_dir"]) / "dataset_info.json").read_text(encoding="utf-8"))
        records = [json.loads(line) for line in Path(info[config["dataset"]]["file_name"]).read_text(encoding="utf-8").splitlines()
                   if line.strip()]
        tokenizer = load_tokenizer(model_args)["tokenizer"]
        template = get_template_and_fix_tokenizer(tokenizer, data_args)
        train = get_dataset(template, model_args, data_args, training_args, "sft", tokenizer)["train_dataset"]
    except (OSError, ValueError, KeyError, TypeError) as failure:
        print(f"ERROR: {type(failure).__name__}: {failure}", file=sys.stderr)
        return 2
    if len(train) != len(records):
        print(f"ERROR: the trainer kept {len(train)} of {len(records)} records: it drops a record whose turns it cannot "
              "order", file=sys.stderr)
        return 2
    wrong, longest = [], 0
    for index in range(len(train)):
        row = train[index]
        ids, labels = list(row["input_ids"]), list(row["labels"])
        longest = max(longest, len(ids))
        taught = [ids[position] for position, label in enumerate(labels) if label != IGNORE]
        text = tokenizer.decode(taught, skip_special_tokens=False)
        expected = commands_of(records[index])
        if not taught or not expected or not all(command in text for command in expected) or taught[-1] != tokenizer.eos_token_id:
            wrong.append((index, expected, text))
        elif index < args.show:
            print(f"record {index} supervises ({len(taught)} tokens):\n{text}")
    for index, expected, text in wrong[:5]:
        print(f"RECORD {index}: its last action is {expected[:1]} but it supervises {len(text)} characters:\n{text[:400]}",
              file=sys.stderr)
    print(f"{len(train)} records, {len(train) - len(wrong)} teaching their own action and ending in the end-of-turn marker, "
          f"{len(wrong)} not; the longest sequence {longest} tokens of {config.get('cutoff_len')}")
    return 2 if wrong else 0


if __name__ == "__main__":
    raise SystemExit(main())
