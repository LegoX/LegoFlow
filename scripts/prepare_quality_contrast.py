#!/usr/bin/env python3
"""One executable, paired contrast: the record as the Trainer keeps it against the record the admission let through.

Both arms come from the same solved trials. Whole repositories are held out before either arm is built, and
their records become the development rows on which both trained models are scored. The two representations of
one trial supervise a different number of tokens, so each arm keeps, at a seeded draw, as many supervised
positions as the smaller of the two: the text of an arm is not changed, only its labels are masked.

    python3 scripts/prepare_quality_contrast.py --lf blocks/tracer/artifacts/sft_data/<job>/lf.json [...] \\
        --admitted blocks/tracer/artifacts/sft_data/<job>/lf.admitted.json [...] --holdout owner__repo-1 \\
        --out blocks/trainer/artifacts/contrast/round_001

Writes, in --out: head.jsonl and tail.jsonl (one row per paired trial: its task, input_ids and labels, in the
form LLaMA-Factory reads through `tokenized_path` once loaded with `datasets.load_dataset("json", ...)` and
saved with `save_to_disk`), dev.jsonl (the frozen development rows, the original records of the held-out
repositories as the Trainer encodes them) and contrast.json (the hash of each file, the budget of every pair,
the repositories held out). A GPU team trains one run per arm from the same base; the runs' receipts carry the
arm files' hashes, and scripts/training_signal.py --manifest scores the two on dev.jsonl.

An admitted record is paired with its original only when it derives from it: one repaired by the tail window
carries the hash of its parent's messages (for one converted again, of the record converted again), one used
as it is has the same messages.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import random
import sys
from pathlib import Path

SCHEMA = "legoflow.quality_contrast.v1"
ARMS = ("head", "tail")                  # head: what the Trainer keeps of the original; tail: what the admission let through


def load_signal():
    """scripts/training_signal.py beside this file: the Trainer's view, the repository of a task, the parent hash."""
    spec = importlib.util.spec_from_file_location("quality_contrast_signal", Path(__file__).resolve().parent / "training_signal.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def derives_from(admitted: dict, original: dict | None, digest) -> bool:
    """Does an admitted record come from this original record?"""
    if original is None:
        return False
    repair = admitted.get("_admission") or {}
    parent = digest(json.dumps(original.get("messages"), sort_keys=True))
    if repair:
        return repair.get("parent_sha256") == parent or bool(repair.get("reconverted") and repair.get("original_sha256") == parent)
    return admitted.get("messages") == original.get("messages")


def file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def mask_to_budget(labels: list[int], budget: int, seed_key: str) -> list[int]:
    """The same labels with at most `budget` supervised positions, drawn at a seed: the rest are masked."""
    positions = [index for index, label in enumerate(labels) if label != -100]
    if len(positions) <= budget:
        return list(labels)
    kept = set(random.Random(seed_key).sample(positions, budget))
    return [label if index in kept else -100 for index, label in enumerate(labels)]


def prepare(originals_path: Path, admitted_path: Path, *, holdout: list[str], seed: int, tokenizer, cutoff_len: int,
            out: Path, signal=None) -> dict:
    """Build both arms and the development rows; return the manifest."""
    signal = signal or load_signal()
    view, repository_of = signal.load_view(), signal.repository_of
    originals = {(str(r.get("_instance_id")), str(r.get("_agent_type"))): r for r in json.loads(originals_path.read_text())}
    holdout = sorted(set(holdout))
    missing = sorted(set(holdout) - {repository_of(key[0]) for key in originals})
    if missing:
        raise ValueError(f"--holdout names repositories that are in no record: {', '.join(missing)}")
    development = [{"task": key[0], **{name: seen[name] for name in ("input_ids", "labels")}}
                   for key, original in sorted(originals.items()) if repository_of(key[0]) in holdout
                   for seen in [view.supervised_view(tokenizer, original.get("messages") or [], cutoff_len)] if seen["valid"]]
    rows, pairs, refused, unsupervised = {arm: [] for arm in ARMS}, [], [], []
    for admitted in json.loads(admitted_path.read_text()):
        key = (str(admitted.get("_instance_id")), str(admitted.get("_agent_type")))
        original = originals.get(key)
        if not derives_from(admitted, original, signal.digest):
            refused.append({"instance": key[0], "reason": "the admitted record does not derive from the original"})
            continue
        encoded = {arm: view.supervised_view(tokenizer, (record or {}).get("messages") or [], cutoff_len)
                   for arm, record in (("head", original), ("tail", admitted))}
        if repository_of(key[0]) in holdout:                  # held out of both arms, whatever became of its admitted record
            continue
        counts = {arm: sum(label != -100 for label in encoded[arm]["labels"]) for arm in ARMS}
        if not all(encoded[arm]["valid"] and counts[arm] for arm in ARMS):
            unsupervised.append(key[0])
            continue
        budget = min(counts.values())
        for arm in ARMS:
            labels = mask_to_budget(encoded[arm]["labels"], budget, f"{seed}:{key[0]}:{key[1]}:{arm}")
            rows[arm].append({"task": key[0], "input_ids": encoded[arm]["input_ids"], "labels": labels})
        pairs.append({"instance": key[0], "agent_type": key[1], "supervised": counts, "budget": budget,
                      "parent_sha256": signal.digest(json.dumps(original.get("messages"), sort_keys=True))})
    out.mkdir(parents=True, exist_ok=True)
    files = {"development": "dev.jsonl", **{arm: f"{arm}.jsonl" for arm in ARMS}}
    (out / files["development"]).write_text("".join(json.dumps(row) + "\n" for row in sorted(development, key=lambda row: row["task"])))
    for arm in ARMS:
        (out / files[arm]).write_text("".join(json.dumps(row) + "\n" for row in rows[arm]))
    manifest = {
        "schema": SCHEMA, "seed": seed, "cutoff_len": cutoff_len,
        "inputs": {"originals": {"path": str(originals_path), "sha256": file_sha256(originals_path)},
                   "admitted": {"path": str(admitted_path), "sha256": file_sha256(admitted_path)}},
        "sources": {pair["instance"]: {"parent_sha256": pair["parent_sha256"]} for pair in pairs},
        "development": {"file": files["development"], "sha256": file_sha256(out / files["development"]), "rows": len(development),
                        "repositories": holdout},
        "training_repositories": sorted({repository_of(pair["instance"]) for pair in pairs}),
        "arms": {arm: {"file": files[arm], "sha256": file_sha256(out / files[arm]), "rows": len(rows[arm]),
                       "supervised_positions": sum(sum(label != -100 for label in row["labels"]) for row in rows[arm])} for arm in ARMS},
        "pairs": pairs, "refused": refused, "without_supervision": unsupervised,
    }
    (out / "contrast.json").write_text(json.dumps(manifest, indent=1) + "\n")
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser(description="Prepare the paired head-versus-tail contrast from a round's admitted records.")
    parser.add_argument("--lf", type=Path, help="the job's lf.json: the original records")
    parser.add_argument("--admitted", type=Path, help="the job's lf.admitted.json: what the admission let through")
    parser.add_argument("--holdout", help="comma-separated repositories to hold out of both arms: whole ones")
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--tokenizer", default="Qwen/Qwen3.5-35B-A3B-Base")
    parser.add_argument("--train-yaml", type=Path, help="the Trainer's generated YAML: template and cutoff_len come from it")
    parser.add_argument("--cutoff-len", type=int, default=131072)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    if not (args.lf and args.admitted and args.holdout and args.out):
        parser.error("--lf, --admitted, --holdout and --out are required")
    signal = load_signal()
    view = signal.load_view()
    if args.train_yaml:
        contract = view.contract_from_train_yaml(args.train_yaml)
        problem = view.unsupported_settings(contract)
        if problem:
            print(f"ERROR: {problem}", file=sys.stderr)
            return 2
        args.cutoff_len = contract["cutoff_len"] or args.cutoff_len
    tokenizer = view.load_tokenizer(args.tokenizer)
    manifest = prepare(args.lf, args.admitted, holdout=args.holdout.split(","), seed=args.seed, tokenizer=tokenizer, cutoff_len=args.cutoff_len,
                       out=args.out, signal=signal)
    print(json.dumps({key: manifest[key] for key in ("development", "training_repositories", "refused", "without_supervision")}, indent=1))
    print("arms:", json.dumps({arm: {k: v for k, v in info.items() if k != "file"} for arm, info in manifest["arms"].items()}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
