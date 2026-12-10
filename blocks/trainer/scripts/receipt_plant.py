#!/usr/bin/env python3
"""Everything a training run was made of, each part pinned by its bytes, and the check that none moved.

A round's receipt says which checkpoint came out of which data. A child that is an adapter on a base, trained by a
collector, on lessons rendered one way, needs more than that to be reproducible or comparable with its siblings:
the parent's receipt, the base, the parent adapter, the collector's serving profile, the tokenizer and template, the
lesson mix, the anchors, the renderer and the quantization. A plant file names them:

  {"parent_receipt": "<round_receipt.json>", "base": "<serving profile.json>", "adapter": "<adapter directory>",
   "collector": "<serving profile.json>", "tokenizer_template": "<file or directory>", "mix": "<lessons.jsonl>",
   "anchors": "<anchors.json>", "records": "<lf.json>", "config": "<train.yaml>",
   "renderer": "<version>", "quantization": "<name>",
   "labels": {"student": 12000, "teacher": 34000}, "steps": 310}

Paths are relative to the plant file, and a path inside the repository is written as the repository names it,
so that a receipt written on the machine that trains is verified on the machine that plans the next round. `round_receipt.py --plant <file>` hashes every input into the receipt
(`plant` and `plant_sha256`); a file by its content, a directory by a manifest that hashes each of its files. Before
an evaluation trusts a receipt, `verify` hashes them again and refuses the receipt when any moved:

  python3 scripts/receipt_plant.py verify --receipt <round_receipt.json> [--skip-checkpoint]

The receipt's `checkpoint_sha256` counts a file of 4 MiB or more by name and size only, and an adapter is one file far
above that: two children of one parent have the same `checkpoint_sha256` and different weights. A receipt written
with a plant therefore also carries `weights`, the checkpoint's weight files hashed by their bytes, and `verify`
refuses a checkpoint whose weights changed under the same names. An identity checkpoint (the base model, unchanged)
carries none, since every identity child is the base by design.

What no check here can see: a plant rewritten together with its hash describes another run consistently, and the
receipt then holds. The plant's hashes are compared with the files, never with another record of the run.

Exit status: 0 when nothing moved, 3 when something did (each named), 2 when an input cannot be read.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import sys
from pathlib import Path

SCHEMA = "legoflow.training_plant.v1"
SUMMARY = "Everything a training run was made of, each part pinned by its bytes, and the check that none moved."
INPUTS = (
    "parent_receipt", "s1_receipt", "base", "merged_base", "adapter",
    "collector", "tokenizer_template", "mix", "anchors", "records", "dpo_dataset", "config",
)
STRINGS = ("renderer", "quantization", "objective")
ROOT = Path(__file__).resolve().parents[3]          # the repository this script is in: blocks/trainer/scripts -> its root
_RECEIPT = importlib.util.spec_from_file_location("round_receipt", Path(__file__).with_name("round_receipt.py"))
assert _RECEIPT is not None and _RECEIPT.loader is not None
receipt_tools = importlib.util.module_from_spec(_RECEIPT)
_RECEIPT.loader.exec_module(receipt_tools)       # the checkpoint's manifest hash, as the receipt computes it


def sha256_file(path: Path) -> str:
    hashed = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            hashed.update(chunk)
    return hashed.hexdigest()


def digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def identity(path: Path) -> dict:
    """What a file or a directory is: a file by its content, a directory by a manifest that hashes each file in it."""
    if path.is_file():
        return {"sha256": sha256_file(path), "files": 1}
    if path.is_dir():
        files = sorted(file for file in path.rglob("*") if file.is_file())
        manifest = "".join(f"{file.relative_to(path).as_posix()}\t{sha256_file(file)}\n" for file in files)
        return {"sha256": hashlib.sha256(manifest.encode()).hexdigest(), "files": len(files)}
    raise FileNotFoundError(f"nothing at {path}")


def is_weight(path: Path) -> bool:
    """Whether a file holds weights: a tensor file, or a model's or an adapter's own binary. What a trainer leaves
    beside them (its arguments, its state) is not a weight, and two adapters with the same weights are the same
    adapter however their runs were configured."""
    return path.is_file() and (path.suffix == ".safetensors" or (
        path.name.startswith(("pytorch_model", "adapter_model")) and path.suffix in (".bin", ".pt", ".pth", ".gguf")))


def weights_of(checkpoint: Path) -> dict:
    """A checkpoint's weight files by their bytes, whatever their size (see the module docstring)."""
    files = sorted(path for path in checkpoint.rglob("*") if is_weight(path))
    manifest = "".join(f"{path.relative_to(checkpoint).as_posix()}\t{sha256_file(path)}\n" for path in files)
    return {"sha256": hashlib.sha256(manifest.encode()).hexdigest(), "files": len(files)}


def portable(path: Path) -> str:
    """A path as the repository names it when it is inside the repository; any other path as it is."""
    resolved = path.resolve()
    return resolved.relative_to(ROOT).as_posix() if resolved.is_relative_to(ROOT) else str(resolved)


def located(name: str) -> Path:
    """A path as `portable` wrote it, where this repository stands."""
    path = Path(name)
    return path if path.is_absolute() else ROOT / path


def plant_of(spec: Path) -> dict:
    """The plant a spec describes, every input resolved beside the spec and hashed."""
    described = json.loads(spec.read_text(encoding="utf-8"))
    if not isinstance(described, dict):
        raise ValueError(f"{spec} is not a plant")
    folder = spec.resolve().parent
    inputs = {}
    for name in INPUTS:
        if described.get(name):
            path = Path(str(described[name]))
            found = (path if path.is_absolute() else folder / path).resolve()
            inputs[name] = {"path": portable(found), **identity(found)}
    return {"schema": SCHEMA, "inputs": inputs,
            "strings": {name: str(described[name]) for name in STRINGS if described.get(name) is not None},
            "labels": {str(key): int(value) for key, value in (described.get("labels") or {}).items()},
            "steps": int(described["steps"]) if described.get("steps") is not None else None}


def moved(plant: dict) -> list[str]:
    """The inputs whose bytes changed or that are gone, each named."""
    problems = []
    for name, pinned in plant.get("inputs", {}).items():
        try:
            now = identity(located(pinned["path"]))
        except OSError:
            problems.append(f"{name}: {pinned['path']} is gone")
            continue
        if now["sha256"] != pinned["sha256"] or now["files"] != pinned["files"]:
            problems.append(f"{name}: {pinned['path']} changed since the receipt was written")
    return problems


def verify(receipt: dict, receipt_path: Path, skip_checkpoint: bool = False) -> list[str]:
    """What moved since the receipt was written: the plant's inputs, and the checkpoint's manifest."""
    plant = receipt.get("plant")
    if not isinstance(plant, dict):
        raise ValueError("the receipt holds no plant")
    if digest({key: value for key, value in plant.items()}) != receipt.get("plant_sha256"):
        return ["plant: the receipt's plant was changed by hand"]
    problems = moved(plant)
    if not skip_checkpoint:
        checkpoint = located(str(receipt.get("checkpoint_path")))
        if not checkpoint.is_dir():
            problems.append(f"checkpoint: {checkpoint} is gone")
        elif receipt_tools.checkpoint_manifest_sha256(checkpoint, exclude=receipt_path)[0] != receipt.get("checkpoint_sha256"):
            problems.append(f"checkpoint: {checkpoint} changed since the receipt was written")
        elif receipt.get("weights") and weights_of(checkpoint) != receipt["weights"]:
            problems.append(f"weights: the weights of {checkpoint} changed since the receipt was written")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=SUMMARY)
    sub = parser.add_subparsers(dest="subcommand", required=True)
    showing = sub.add_parser("show", help="hash a plant's inputs and print the plant")
    showing.add_argument("--plant", type=Path, required=True)
    checking = sub.add_parser("verify", help="refuse a receipt whose inputs moved")
    checking.add_argument("--receipt", type=Path, required=True)
    checking.add_argument("--skip-checkpoint", action="store_true", help="check the plant's inputs only")
    args = parser.parse_args(argv if argv is not None else sys.argv[1:])
    try:
        if args.subcommand == "show":
            print(json.dumps(plant_of(args.plant), indent=1, sort_keys=True))
            return 0
        receipt = json.loads(args.receipt.read_text(encoding="utf-8"))
        if not isinstance(receipt, dict) or not receipt.get("checkpoint_sha256"):
            raise ValueError(f"{args.receipt} is not a round receipt")
        problems = verify(receipt, args.receipt.resolve(), args.skip_checkpoint)
    except (OSError, ValueError, KeyError, TypeError) as failure:
        print(f"ERROR: {failure}", file=sys.stderr)
        return 2
    for problem in problems:
        print(f"REFUSED: {problem}")
    print("the receipt holds" if not problems else "the receipt does not hold")
    return 3 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
