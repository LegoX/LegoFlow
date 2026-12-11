#!/usr/bin/env python3
"""Freeze the evaluation split: the tasks the loop scores on and never trains on.

Tracer and Evaluator draw from the same curator pool, so without a boundary a
model can be fine-tuned on the very tasks it is then scored on. This writes the
task ids of the benchmark the evaluator runs (the pool registry it evaluates)
to one file, which the curator's pool selector excludes from every training
pool it builds (`runtime_info.input.selection.eval_split_path`).

The split is frozen, not recomputed: once a round has been measured on it,
changing it would break every cross-round comparison. A second run that would
change the ids is refused unless --refreeze is given, and the refusal names
what moved.

Usage:
  python3 scripts/freeze_eval_split.py --registry artifacts/pool_registry/registry.json \
      --name legoflow-pool-antihack --out artifacts/eval_split

Writes <out>/eval_task_ids.txt (sorted, one per line) and <out>/eval_split.meta.json.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = "legoflow.eval_split.v1"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--registry", required=True, type=Path, help="Harbor registry.json the evaluator runs")
    parser.add_argument("--name", required=True, help="dataset name of the registry entry to freeze")
    parser.add_argument("--version", default=None, help="dataset version (default: any version of --name)")
    parser.add_argument("--out", required=True, type=Path, help="output directory for eval_task_ids.txt")
    parser.add_argument("--refreeze", action="store_true", help="allow replacing a frozen split with different ids")
    parser.add_argument("--model", default="", help="free-form note: the model the split was baselined with")
    return parser.parse_args()


def registry_tasks(registry: Path, name: str, version: str | None) -> tuple[list[str], str]:
    try:
        entries = json.loads(registry.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"ERROR: cannot read registry {registry}: {exc}", file=sys.stderr)
        sys.exit(2)
    matching = [entry for entry in entries if isinstance(entry, dict) and entry.get("name") == name
                and (version is None or str(entry.get("version")) == version)]
    if len(matching) != 1:
        print(f"ERROR: expected exactly one registry entry named {name!r}"
              f"{f' version {version!r}' if version else ''} in {registry}, found {len(matching)}", file=sys.stderr)
        sys.exit(2)
    ids = sorted({str(task["name"]) for task in matching[0].get("tasks") or [] if isinstance(task, dict) and task.get("name")})
    if not ids:
        print(f"ERROR: registry entry {name!r} lists no tasks", file=sys.stderr)
        sys.exit(2)
    return ids, str(matching[0].get("version"))


def main() -> int:
    args = parse_args()
    ids, version = registry_tasks(args.registry, args.name, args.version)
    ids_file = args.out / "eval_task_ids.txt"
    meta_file = args.out / "eval_split.meta.json"
    if ids_file.exists():
        frozen = sorted(line.strip() for line in ids_file.read_text(encoding="utf-8").splitlines() if line.strip())
        if frozen == ids:
            print(f"eval split already frozen: {len(ids)} tasks at {ids_file}")
            return 0
        added, removed = sorted(set(ids) - set(frozen)), sorted(set(frozen) - set(ids))
        if not args.refreeze:
            print(f"ERROR: {ids_file} is frozen with {len(frozen)} tasks and differs from the registry "
                  f"({len(ids)} tasks): +{len(added)} added, -{len(removed)} removed. Every round so far was "
                  f"measured on the frozen split; pass --refreeze to replace it deliberately.", file=sys.stderr)
            return 3
    args.out.mkdir(parents=True, exist_ok=True)
    ids_file.write_text("".join(f"{task_id}\n" for task_id in ids), encoding="utf-8")
    meta = {
        "schema": SCHEMA,
        "dataset": {"name": args.name, "version": version},
        "registry": str(args.registry.resolve()),
        "registry_sha256": hashlib.sha256(args.registry.read_bytes()).hexdigest(),
        "count": len(ids),
        "ids_sha256": hashlib.sha256(ids_file.read_bytes()).hexdigest(),
        "baselined_with": args.model or None,
        "frozen_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    meta_file.write_text(json.dumps(meta, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"froze eval split: {len(ids)} tasks ({args.name}@{version}) -> {ids_file}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
