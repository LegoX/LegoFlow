#!/usr/bin/env python3
"""Pre-encode an SFT dataset with the model's pinned native Hugging Face chat template.

Stock LLaMA-Factory's `qwen3_5` template renders system-before-tools, unwraps tool definitions,
drops `<think>\n\n</think>\n\n` on historical turns under `mask_history`, and includes the trailing
formatting newline in supervised labels. Encoding via `decision_windows.encode_record` into
`tokenized_path` guarantees token-for-token prefix parity with vLLM/HF serving and lets LLaMA-Factory
load the pretokenized Arrow dataset cleanly.

Usage:
  python3 blocks/trainer/scripts/encode_native_sft.py --yaml <run_dir>/train.yaml [--overwrite]
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import shutil
import sys
from pathlib import Path

import yaml

SUMMARY = "Pre-encode SFT records with the model's native chat template for tokenized_path."


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(f"{name}.py"))
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(name, module)
    spec.loader.exec_module(module)
    return module


windows = _load("decision_windows")


def load_records(path: Path) -> list[dict]:
    """Read either JSONL or a JSON array of records."""
    text = path.read_text(encoding="utf-8").strip()
    if not text:
        return []
    if text.startswith("["):
        loaded = json.loads(text)
        if not isinstance(loaded, list):
            raise ValueError(f"{path} is not a list of records")
        return loaded
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def encode_dataset(yaml_path: Path, overwrite: bool = False) -> dict:
    """Encode records named in `train.yaml` into `config['tokenized_path']` and return stats."""
    from datasets import Dataset, DatasetDict
    from transformers import AutoTokenizer

    config = yaml.safe_load(yaml_path.read_text(encoding="utf-8")) or {}
    tokenized_raw = config.get("tokenized_path")
    if not tokenized_raw:
        raise ValueError(f"{yaml_path} has no tokenized_path configured")
    tokenized_path = Path(str(tokenized_raw)).resolve()
    if tokenized_path.exists():
        if not overwrite:
            stats_path = tokenized_path / "native_encoding_stats.json"
            if stats_path.is_file():
                return json.loads(stats_path.read_text(encoding="utf-8"))
            raise FileExistsError(f"{tokenized_path} already exists (pass --overwrite to rebuild)")
        shutil.rmtree(tokenized_path)

    dataset_dir = Path(str(config["dataset_dir"]))
    info = json.loads((dataset_dir / "dataset_info.json").read_text(encoding="utf-8"))
    data_path = Path(info[config["dataset"]]["file_name"])
    records = load_records(data_path)
    if not records:
        raise ValueError(f"{data_path} holds no training records")

    model_id = str(config["model_name_or_path"])
    revision = str(config.get("model_revision") or "") or None
    hf_tok = AutoTokenizer.from_pretrained(model_id, revision=revision, trust_remote_code=bool(config.get("trust_remote_code", True)))
    enable_thinking = bool(config.get("enable_thinking", False))
    rendered = windows.from_transformers(hf_tok, enable_thinking=enable_thinking)
    cutoff_len = int(config.get("cutoff_len") or 4096)
    mask_history = bool(config.get("mask_history", True))

    input_ids_col: list[list[int]] = []
    attention_mask_col: list[list[int]] = []
    labels_col: list[list[int]] = []
    per_record_labels: list[int] = []
    truncated = 0

    for idx, record in enumerate(records):
        if "input_ids" in record and "labels" in record:
            ids = list(record["input_ids"])
            labs = list(record["labels"])
            if len(ids) != len(labs) or len(ids) > cutoff_len:
                raise ValueError(f"pre-tokenized record {idx} invalid length {len(ids)}/{len(labs)} vs cutoff {cutoff_len}")
            enc = {"input_ids": ids, "labels": labs}
        elif "supervised_turns" in record:
            enc = windows.encode_dense_episode(
                rendered,
                record.get("messages") or [],
                record.get("tools") or [],
                cutoff_len=cutoff_len,
                supervised_turns={int(i) for i in record["supervised_turns"]},
                max_supervised_tokens=int(record.get("max_supervised_tokens") or 12000),
            )
            if enc.get("truncated"):
                truncated += 1
        else:
            enc = windows.encode_record(
                rendered,
                record.get("messages") or [],
                record.get("tools") or [],
                cutoff_len=cutoff_len,
                mask_history=mask_history,
            )
            if enc.get("truncated"):
                truncated += 1
        lab_count = sum(1 for val in enc["labels"] if val != windows.IGNORE)
        if lab_count == 0:
            raise ValueError(f"record {idx} supervises 0 tokens after native template encoding")
        input_ids_col.append(enc["input_ids"])
        attention_mask_col.append([1] * len(enc["input_ids"]))
        labels_col.append(enc["labels"])
        per_record_labels.append(lab_count)

    tokenized_path.mkdir(parents=True, exist_ok=True)
    DatasetDict({"train": Dataset.from_dict({
        "input_ids": input_ids_col,
        "attention_mask": attention_mask_col,
        "labels": labels_col,
    })}).save_to_disk(str(tokenized_path))

    template_src = getattr(hf_tok, "chat_template", None) or ""
    if not isinstance(template_src, str):
        template_src = json.dumps(template_src, sort_keys=True)
    stats = {
        "schema": "legoflow.native_encoding.v1",
        "model_name_or_path": model_id,
        "model_revision": revision,
        "chat_template_sha256": hashlib.sha256(template_src.encode("utf-8")).hexdigest(),
        "enable_thinking": enable_thinking,
        "mask_history": mask_history,
        "cutoff_len": cutoff_len,
        "source_file": str(data_path),
        "source_sha256": hashlib.sha256(data_path.read_bytes()).hexdigest(),
        "records": len(records),
        "truncated_records": truncated,
        "total_tokens": sum(len(row) for row in input_ids_col),
        "total_labels": sum(per_record_labels),
        "max_length": max((len(row) for row in input_ids_col), default=0),
        "per_record_labels": per_record_labels,
    }
    (tokenized_path / "native_encoding_stats.json").write_text(json.dumps(stats, indent=1) + "\n", encoding="utf-8")
    return stats


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=SUMMARY)
    parser.add_argument("--yaml", type=Path, required=True, help="the run's train.yaml, written by qlora_config.py")
    parser.add_argument("--overwrite", action="store_true", help="rebuild tokenized_path even if it exists")
    args = parser.parse_args(argv if argv is not None else sys.argv[1:])
    try:
        stats = encode_dataset(args.yaml, overwrite=args.overwrite)
    except (OSError, ValueError, KeyError, TypeError, FileExistsError) as failure:
        print(f"ERROR: {type(failure).__name__}: {failure}", file=sys.stderr)
        return 2
    print(f"encoded {stats['records']} records into {stats['total_labels']} supervised tokens "
          f"(max {stats['max_length']} of {stats['cutoff_len']}; {stats['truncated_records']} truncated)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
