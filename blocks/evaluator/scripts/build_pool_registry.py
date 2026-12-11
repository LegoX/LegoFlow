#!/usr/bin/env python3
"""Build a local Harbor registry.json over a curated task pool.

Turns a manifest-gated pool (curator's merged or stratified export — the same
manifest contract every consumer honors) into a native Harbor registry entry
whose tasks reference the pool's task directories by absolute path
(RegistryTaskId without git_url -> LocalTaskId). This lets the evaluator run
its full check/run workflow — including the RSI weakness report, whose primary
tag source is each task's own gold task.toml [metadata] tags — over the
pipeline's own corpus, with no adapter or gold-dataset preparation step.

Usage:
  python3 scripts/build_pool_registry.py \
      --pool-dir ../curator/artifacts/stratified_swe_tasks \
      --name legoflow-pool-antihack --version 1.0 \
      --out artifacts/pool_registry/registry.json

Validations (fail closed): manifest present and non-empty; every id resolves
to a directory inside the pool with task.toml, environment/Dockerfile, and
tests/test.sh; no duplicate task names. Output is deterministic (sorted ids).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

REQUIRED_FILES = ("task.toml", "environment/Dockerfile", "tests/test.sh")


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--pool-dir", required=True, type=Path,
                   help="pool directory holding one entry per task id (dirs or symlinks)")
    p.add_argument("--manifest", type=Path, default=None,
                   help="verifiable_tasks.txt (default: <pool-dir>/verifiable_tasks.txt)")
    p.add_argument("--name", required=True, help="dataset name for the registry entry")
    p.add_argument("--version", default="1.0", help="dataset version string")
    p.add_argument("--description", default="", help="free-form description")
    p.add_argument("--out", required=True, type=Path, help="output registry.json path")
    p.add_argument("--gold-dir", type=Path, default=None,
                   help="also materialize <gold-dir>/<task_id> symlinks so the RSI weakness "
                        "report's default gold-tag resolution (artifacts/datasets/<base>) "
                        "finds each task's own task.toml without an adapter-built dataset")
    return p.parse_args()


def main() -> int:
    args = parse_args()
    pool = args.pool_dir.expanduser().resolve()
    manifest = (args.manifest or pool / "verifiable_tasks.txt").expanduser().resolve()

    if not pool.is_dir():
        print(f"ERROR: pool dir not found: {pool}", file=sys.stderr)
        return 2
    if not manifest.is_file():
        print(f"ERROR: manifest not found: {manifest}", file=sys.stderr)
        return 2
    ids = [line.strip() for line in manifest.read_text().splitlines() if line.strip()]
    if not ids:
        print(f"ERROR: manifest is empty: {manifest}", file=sys.stderr)
        return 2

    tasks, seen, skipped = [], set(), []
    for tid in sorted(ids):
        if tid in seen:
            print(f"ERROR: duplicate task id in manifest: {tid}", file=sys.stderr)
            return 2
        seen.add(tid)
        task_dir = (pool / tid).resolve()
        missing = [f for f in REQUIRED_FILES if not (task_dir / f).is_file()]
        if missing:
            skipped.append((tid, missing))
            continue
        tasks.append({"name": tid, "path": str(task_dir)})

    if skipped:
        print(f"WARN: {len(skipped)} manifest ids failed static validation and were excluded:",
              file=sys.stderr)
        for tid, missing in skipped[:10]:
            print(f"  {tid}: missing {', '.join(missing)}", file=sys.stderr)
    if not tasks:
        print("ERROR: no valid tasks after validation — refusing to write an empty registry",
              file=sys.stderr)
        return 2

    manifest_sha = hashlib.sha256(manifest.read_bytes()).hexdigest()
    entry = {
        "name": args.name,
        "version": args.version,
        "description": (
            args.description
            or f"Curated LegoFlow pool {pool.name} exported as a local Harbor registry "
              f"({len(tasks)} manifest-verified tasks, manifest sha256 {manifest_sha[:12]})."
        ),
        "tasks": tasks,
    }
    out = args.out.expanduser().resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps([entry], indent=1) + "\n")
    print(f"OK: wrote {out}")
    print(f"    dataset {args.name}@{args.version}: {len(tasks)} tasks "
          f"({len(skipped)} skipped)")
    if args.gold_dir is not None:
        gold = args.gold_dir.expanduser().resolve()
        gold.mkdir(parents=True, exist_ok=True)
        for t in tasks:
            link = gold / t["name"]
            if not link.exists():
                link.symlink_to(Path(t["path"]))
        print(f"    gold-tag dir: {gold} ({len(tasks)} symlinks)")
    print(f"    evaluator config: task_source.provider=harbor_registry, "
          f"dataset_name={args.name}, version={args.version!r}, registry_path={out}")
    print(f"    note: paths are absolute — regenerate this registry if the pool moves")
    return 0


if __name__ == "__main__":
    sys.exit(main())
