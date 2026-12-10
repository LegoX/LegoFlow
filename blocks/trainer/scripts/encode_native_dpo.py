#!/usr/bin/env python3
"""Encode Round-5 paired preferences (`turn_zero`, `false_finish`) and `positive_only` episodes to Arrow."""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def _load(name: str, folder: Path = ROOT):
    spec = importlib.util.spec_from_file_location(name, folder / f"{name}.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(name, mod)
    spec.loader.exec_module(mod)
    return mod


windows = _load("decision_windows")
qlora = _load("qlora_config")
SUMMARY = "Encode paired preference (`turn_zero` / `false_finish`) and `positive_only` trajectories into Arrow."


def _truncate_messages_to_budget(rendered, messages: list[dict], tools: list[dict], cutoff_len: int) -> list[dict]:
    """Return longest prefix of `messages` ending at a complete turn boundary whose rendered length <= cutoff_len."""
    if len(rendered.encode(rendered.render(messages, tools, add_generation_prompt=False))) <= cutoff_len:
        return messages
    head = len(windows.opening(messages))
    valid_ends = [
        i + 1 for i in range(head, len(messages))
        if messages[i].get("role") in ("tool", "assistant")
        and not (i + 1 < len(messages) and messages[i].get("role") == "assistant" and messages[i + 1].get("role") == "tool")
    ]
    lo, hi = 0, len(valid_ends) - 1
    best = 0
    while lo <= hi:
        mid = (lo + hi) // 2
        end_i = valid_ends[mid]
        if len(rendered.encode(rendered.render(messages[:end_i], tools, add_generation_prompt=False))) <= cutoff_len:
            best = end_i
            lo = mid + 1
        else:
            hi = mid - 1
    return messages[:best] if best > head else []


def infer_shared_prefix(chosen: list[dict], rejected: list[dict]) -> int:
    """Count matching leading message dicts between chosen and rejected conversations."""
    shared = 0
    for c_msg, r_msg in zip(chosen, rejected, strict=False):
        if c_msg != r_msg:
            break
        shared += 1
    return shared


def encode_dpo_row(rendered, row: dict, *, cutoff_len: int = 16384, max_supervised_tokens: int = 12000) -> dict | None:
    """Tokenize one issue record into aligned chosen/rejected DPO + constructive-NLL token columns."""
    tools = row.get("tools") or []
    chosen_msgs = windows.mapping_arguments(row.get("chosen_messages") or [])
    if not chosen_msgs:
        return None
    rejected_msgs = windows.mapping_arguments(row.get("rejected_messages") or [])
    pair_type = str(row.get("pair_type") or ("positive_only" if not rejected_msgs else "turn_zero"))
    if pair_type not in ("turn_zero", "false_finish", "positive_only"):
        raise ValueError(f"unsupported pair_type {pair_type!r}")
    has_pair = pair_type != "positive_only" and bool(rejected_msgs)

    head = len(windows.opening(chosen_msgs))
    prefix_boundary = head
    if has_pair and pair_type == "false_finish":
        given = row.get("shared_prefix_len")
        prefix_boundary = int(given) if given is not None else infer_shared_prefix(chosen_msgs, rejected_msgs)
        if prefix_boundary < head:
            pair_type = "turn_zero"
            prefix_boundary = head

    sup_turns = {int(i) for i in (row.get("chosen_supervised_turns") or [])}
    if not sup_turns:
        sup_turns = {i for i in range(head, len(chosen_msgs)) if chosen_msgs[i].get("role") == "assistant"}

    try:
        enc_nll = windows.encode_dense_episode(
            rendered, chosen_msgs, tools, cutoff_len=cutoff_len,
            supervised_turns=sup_turns, max_supervised_tokens=max_supervised_tokens,
        )
    except ValueError:
        return None
    kept_chosen_len = len(enc_nll["spans"]) and max(s["index"] for s in enc_nll["spans"]) + 1 or len(chosen_msgs)
    chosen_trimmed = chosen_msgs[:kept_chosen_len]
    dpo_turns_c = {i for i in range(prefix_boundary, len(chosen_trimmed)) if chosen_trimmed[i].get("role") == "assistant"}
    enc_c_dpo = windows.build(rendered, chosen_trimmed, tools, mask_history=False, supervised_turns=dpo_turns_c)
    if sum(1 for v in enc_nll["labels"] if v != windows.IGNORE) == 0:
        return None
    if len(enc_c_dpo["input_ids"]) != len(enc_nll["input_ids"]):
        raise RuntimeError("chosen NLL and DPO encodings produced different input_id lengths")

    if has_pair:
        rej_trimmed = _truncate_messages_to_budget(rendered, rejected_msgs, tools, cutoff_len)
        if len(rej_trimmed) <= prefix_boundary:
            has_pair = False
            pair_type = "positive_only"
        else:
            dpo_turns_r = {i for i in range(prefix_boundary, len(rej_trimmed)) if rej_trimmed[i].get("role") == "assistant"}
            if not dpo_turns_r:
                has_pair = False
                pair_type = "positive_only"
            else:
                enc_r_dpo = windows.build(rendered, rej_trimmed, tools, mask_history=False, supervised_turns=dpo_turns_r)
                if sum(1 for v in enc_r_dpo["labels"] if v != windows.IGNORE) == 0 or \
                        sum(1 for v in enc_c_dpo["labels"] if v != windows.IGNORE) == 0:
                    has_pair = False
                    pair_type = "positive_only"

    if not has_pair:
        pad = int(getattr(rendered, "pad_id", 0) or 0)
        rej_ids = [pad]
        rej_mask = [0]
        rej_labels = [windows.IGNORE]
        length_norm = "sum"
    else:
        rej_ids = enc_r_dpo["input_ids"]
        rej_mask = [1] * len(rej_ids)
        rej_labels = enc_r_dpo["labels"]
        length_norm = "mean" if pair_type == "false_finish" else "sum"

    return {
        "task": str(row.get("task") or ""),
        "source": str(row.get("source") or "collector"),
        "sibling": str(row.get("sibling") or "active"),
        "pair_type": pair_type,
        "has_pair": bool(has_pair),
        "length_norm": length_norm,
        "chosen_input_ids": enc_nll["input_ids"],
        "chosen_attention_mask": [1] * len(enc_nll["input_ids"]),
        "chosen_labels": enc_nll["labels"],
        "chosen_dpo_labels": enc_c_dpo["labels"],
        "rejected_input_ids": rej_ids,
        "rejected_attention_mask": rej_mask,
        "rejected_dpo_labels": rej_labels,
    }


def encode_dpo_dataset(input_path: Path, out_dir: Path, tokenizer_spec: str, *, cutoff_len: int = 16384,
                       max_supervised_tokens: int = 12000, overwrite: bool = False,
                       rendered_tokenizer=None) -> dict:
    """Encode an issue-level JSONL dataset into an Arrow dataset on disk (`out_dir`) with stats."""
    from datasets import Dataset, DatasetDict

    out_dir = out_dir.resolve()
    if out_dir.exists():
        if not overwrite:
            stats_path = out_dir / "dpo_encoding_stats.json"
            if stats_path.is_file():
                return json.loads(stats_path.read_text(encoding="utf-8"))
            raise FileExistsError(f"{out_dir} already exists (pass --overwrite)")
        shutil.rmtree(out_dir)

    raw_rows = [json.loads(line) for line in input_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    seen_tasks: set[str] = set()
    for row in raw_rows:
        t = str(row.get("task") or "").strip()
        if not t:
            raise ValueError("DPO input row missing task id")
        if t in seen_tasks:
            raise ValueError(f"duplicate task {t!r} in DPO input (max 1 winner + 1 pair per issue)")
        seen_tasks.add(t)

    if rendered_tokenizer is None:
        from transformers import AutoTokenizer

        model_id, rev = qlora.split_model_spec(tokenizer_spec)
        hf_tok = AutoTokenizer.from_pretrained(model_id, revision=rev, trust_remote_code=True)
        rendered = windows.from_transformers(hf_tok, enable_thinking=False)
    else:
        rendered = rendered_tokenizer

    encoded = []
    skipped = 0
    for row in raw_rows:
        item = encode_dpo_row(rendered, row, cutoff_len=cutoff_len, max_supervised_tokens=max_supervised_tokens)
        if item is None:
            skipped += 1
        else:
            encoded.append(item)
    if not encoded:
        raise ValueError(f"no DPO/positive_only episodes fit cutoff_len={cutoff_len}")

    cols = {key: [item[key] for item in encoded] for key in encoded[0]}
    out_dir.mkdir(parents=True, exist_ok=True)
    DatasetDict({"train": Dataset.from_dict(cols)}).save_to_disk(str(out_dir))
    stats = {
        "schema": "legoflow.native_dpo_encoding.v1",
        "tokenizer": tokenizer_spec,
        "cutoff_len": cutoff_len,
        "max_supervised_tokens": max_supervised_tokens,
        "input_file": str(input_path.resolve()),
        "input_sha256": hashlib.sha256(input_path.read_bytes()).hexdigest(),
        "records": len(encoded),
        "skipped": skipped,
        "turn_zero_pairs": sum(1 for x in encoded if x["has_pair"] and x["pair_type"] == "turn_zero"),
        "false_finish_pairs": sum(1 for x in encoded if x["has_pair"] and x["pair_type"] == "false_finish"),
        "positive_only": sum(1 for x in encoded if not x["has_pair"]),
        "chosen_nll_labels": sum(sum(1 for v in x["chosen_labels"] if v != windows.IGNORE) for x in encoded),
        "chosen_dpo_labels": sum(sum(1 for v in x["chosen_dpo_labels"] if v != windows.IGNORE) for x in encoded),
        "rejected_dpo_labels": sum(sum(1 for v in x["rejected_dpo_labels"] if v != windows.IGNORE) for x in encoded if x["has_pair"]),
        "max_chosen_len": max(len(x["chosen_input_ids"]) for x in encoded),
        "max_rejected_len": max((len(x["rejected_input_ids"]) for x in encoded if x["has_pair"]), default=0),
    }
    (out_dir / "dpo_encoding_stats.json").write_text(json.dumps(stats, indent=2) + "\n", encoding="utf-8")
    return stats


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=SUMMARY)
    p.add_argument("--input", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--tokenizer", required=True)
    p.add_argument("--cutoff", type=int, default=16384)
    p.add_argument("--max-nll-labels", type=int, default=12000)
    p.add_argument("--overwrite", action="store_true")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    stats = encode_dpo_dataset(
        args.input, args.out, args.tokenizer,
        cutoff_len=args.cutoff, max_supervised_tokens=args.max_nll_labels, overwrite=args.overwrite,
    )
    print(f"encoded {stats['records']} DPO episodes (turn_zero={stats['turn_zero_pairs']}, "
          f"false_finish={stats['false_finish_pairs']}, positive_only={stats['positive_only']}) -> {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
