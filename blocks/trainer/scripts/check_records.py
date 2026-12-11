#!/usr/bin/env python3
"""Check a one-card training's files with the trainer that will read them, before the card is spent.

    "$ENV_DIR/bin/python" blocks/trainer/scripts/check_records.py --yaml <run dir>/train.yaml [--show 1]

Run inside the environment `train_qlora.sh` builds, on the machine that holds the student's base model. It does
what the trainer does in its first steps and stops before any weight is loaded:

- the YAML is read by the pinned LLaMA-Factory's own parser, which refuses a setting it does not know;
- the dataset is registered and read as its reader reads it, with the tokenizer and the chat template the run
  will use;
- every record becomes one sequence, and what it supervises parses cleanly as its expected tool call(s)
  (including `finish({})`) and ends in `<|im_end|>`, with exact serving-prompt prefix parity when
  `mask_history` is enabled. A record that supervises nothing, or something else, is named and refused.

Exit status: 0 when every record passes, 2 otherwise.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import re
import sys
from pathlib import Path

import yaml

IGNORE = -100                                  # where the loss does not look, as the trainer marks it
SUMMARY = "Check a training's YAML and records with the trainer that will read them."
CALL_RE = re.compile(r"<tool_call>\s*<function=\s*([^\s<>]+)\s*(.*?)\s*</function>\s*</tool_call>", re.DOTALL)
PARAM_RE = re.compile(r"<parameter=([^>\n]+)>\n?(.*?)\n?</parameter>", re.DOTALL)


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(f"{name}.py"))
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(name, module)
    spec.loader.exec_module(module)
    return module


windows = _load("decision_windows")


def normalize_args(arguments: object) -> dict:
    """Normalize a tool call's arguments to a dict (`finish` -> `{}`)."""
    if isinstance(arguments, dict):
        return arguments
    if isinstance(arguments, str):
        try:
            loaded = json.loads(arguments or "{}")
            return loaded if isinstance(loaded, dict) else {}
        except ValueError:
            return {}
    return {}


def expected_calls_of(record: dict, last_only: bool = True, indices: list[int] | set[int] | None = None) -> list[tuple[str, dict]]:
    """The expected `(function_name, normalized_args)` tuples for a record's supervised assistant turn(s)."""
    messages = record.get("messages") or []
    if indices is not None:
        wanted = {int(i) for i in indices}
        turns = [messages[i] for i in sorted(wanted) if 0 <= i < len(messages) and isinstance(messages[i], dict)]
    elif last_only and messages:
        turns = [messages[-1]]
    else:
        turns = [m for m in messages if isinstance(m, dict) and m.get("role") == "assistant"]
    found: list[tuple[str, dict]] = []
    for msg in turns:
        for call in (msg.get("tool_calls") if isinstance(msg, dict) else None) or []:
            fn = call.get("function") or {}
            if fn.get("name"):
                found.append((str(fn["name"]), normalize_args(fn.get("arguments"))))
    return found


def parse_qwen3_coder_calls(text: str) -> list[tuple[str, dict]]:
    """Parse `<tool_call><function=...>...</function></tool_call>` XML as vLLM `qwen3_coder` parses it."""
    parsed: list[tuple[str, dict]] = []
    for name, body in CALL_RE.findall(text):
        args: dict[str, object] = {}
        for key, raw_value in PARAM_RE.findall(body):
            try:
                args[key] = json.loads(raw_value)
            except ValueError:
                args[key] = raw_value
        parsed.append((name.strip(), args))
    return parsed


def load_records(path: Path) -> list[dict]:
    text = path.read_text(encoding="utf-8").strip()
    if not text:
        return []
    if text.startswith("["):
        loaded = json.loads(text)
        return loaded if isinstance(loaded, list) else []
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def check_row(index: int, row: dict, record: dict, tokenizer, cutoff_len: int, mask_history: bool,
              enable_thinking: bool) -> tuple[bool, int, str]:
    """Validate one preprocessed dataset row against its source record. Returns `(ok, label_count, taught_text)`."""
    ids, labels = list(row["input_ids"]), list(row["labels"])
    if len(ids) > cutoff_len or len(ids) != len(labels):
        return False, 0, f"invalid length {len(ids)}/{len(labels)} vs cutoff {cutoff_len}"
    if any(label != IGNORE and label != token_id for token_id, label in zip(ids, labels, strict=True)):
        return False, 0, "supervised label token id does not match input_ids"
    taught = [ids[pos] for pos, label in enumerate(labels) if label != IGNORE]
    text = tokenizer.decode(taught, skip_special_tokens=False)
    if not taught:
        return False, 0, text
    sup_indices = record.get("supervised_turns")
    expected = expected_calls_of(record, last_only=mask_history, indices=sup_indices)

    if mask_history or sup_indices is not None:
        if taught[-1] != tokenizer.eos_token_id or not expected:
            return False, len(taught), text
        parsed = parse_qwen3_coder_calls(text)
        if mask_history and parsed != expected:
            return False, len(taught), text
        if not mask_history and not all(call in expected for call in parsed):
            return False, len(taught), text
        if sup_indices is not None and not parsed:
            return False, len(taught), text
        messages = record.get("messages") or []
        tools = record.get("tools") or []
        if mask_history and messages and not record.get("input_ids"):
            prepared = windows.mapping_arguments(messages[:-1])
            try:
                prompt_text = tokenizer.apply_chat_template(
                    prepared, tools=tools, tokenize=False,
                    add_generation_prompt=True, enable_thinking=enable_thinking,
                )
            except TypeError:
                prompt_text = tokenizer.apply_chat_template(
                    prepared, tools=tools, tokenize=False,
                    add_generation_prompt=True,
                )
            prompt_ids = list(tokenizer.encode(prompt_text, add_special_tokens=False))
            if ids[:len(prompt_ids)] != prompt_ids or any(lab != IGNORE for lab in labels[:len(prompt_ids)]):
                return False, len(taught), text
    else:
        if expected:
            first_pos = next(pos for pos, lab in enumerate(labels) if lab != IGNORE)
            region = tokenizer.decode(ids[first_pos:], skip_special_tokens=False)
            parsed = parse_qwen3_coder_calls(region)
            if parsed:
                if not all(call in expected for call in parsed):
                    return False, len(taught), region
            else:
                context = tokenizer.decode(ids[max(0, first_pos - 32):], skip_special_tokens=False)
                if not any(f"<function={name}" in context for name, _ in expected):
                    return False, len(taught), region
    return True, len(taught), text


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
        model_args, data_args, training_args, *_ = get_train_args(config)
        info = json.loads((Path(config["dataset_dir"]) / "dataset_info.json").read_text(encoding="utf-8"))
        records = load_records(Path(info[config["dataset"]]["file_name"]))
        tok_mod = load_tokenizer(model_args)
        tokenizer = tok_mod["tokenizer"]
        template = get_template_and_fix_tokenizer(tokenizer, data_args)
        train = get_dataset(template, model_args, data_args, training_args, "sft", **tok_mod)["train_dataset"]
    except (OSError, ValueError, KeyError, TypeError) as failure:
        print(f"ERROR: {type(failure).__name__}: {failure}", file=sys.stderr)
        return 2
    if len(train) != len(records):
        print(f"ERROR: the trainer kept {len(train)} of {len(records)} records: it drops a record whose turns it cannot "
              "order", file=sys.stderr)
        return 2
    cutoff_len = int(config.get("cutoff_len") or 4096)
    mask_history = bool(config.get("mask_history", True))
    enable_thinking = bool(config.get("enable_thinking", False))
    wrong, longest, total_labels = [], 0, 0
    for index in range(len(train)):
        row = train[index]
        longest = max(longest, len(row["input_ids"]))
        ok, n_lab, text = check_row(index, row, records[index], tokenizer, cutoff_len, mask_history, enable_thinking)
        total_labels += n_lab
        if not ok:
            wrong.append((index, expected_calls_of(records[index], last_only=mask_history), text))
        elif index < args.show:
            print(f"record {index} supervises ({n_lab} tokens):\n{text}")
    for index, expected, text in wrong[:5]:
        print(f"RECORD {index}: expected {expected[:2]} but it supervises {len(text)} characters:\n{text[:400]}",
              file=sys.stderr)
    print(f"{len(train)} records ({total_labels} supervised tokens), {len(train) - len(wrong)} teaching their own action "
          f"and ending in the end-of-turn marker, {len(wrong)} not; the longest sequence {longest} tokens of {cutoff_len}")
    return 2 if wrong else 0


if __name__ == "__main__":
    raise SystemExit(main())
