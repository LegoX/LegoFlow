#!/usr/bin/env python3
"""Put the reference fix out of the agent's reach in task images that keep it in the repository's history.

Most task images clone the fixed commit, apply bug.patch to the working tree and delete .git. Some keep it
(69 of the 4,970 tasks attached from Lego-X/LegoFlow-SWE): there HEAD is still the fixed commit, or one
revision back, and `git diff` prints the fix reversed. import_legoflow_swe.py refuses such images; this
repairs the ones already in a pool, in steps that leave the pool alone until the repair is validated:

    python3 repair_leaky_images.py stage --pool <pool> --out <copies> [--task ID ...] [--recipe re-init]
    harbor run --path <copies> --agent oracle --jobs-dir <jobs> --job-name oracle --max-retries 0 --delete
    harbor run --path <copies> --agent nop     --jobs-dir <jobs> --job-name nop     --max-retries 0 --delete
    python3 repair_leaky_images.py apply --stage <copies> --pool <pool> [--pool <merged pool> ...] \\
        --oracle-jobs <jobs>/oracle --nop-jobs <jobs>/nop --ledger <ledger.json>

`stage` appends what the other images already do, `RUN rm -rf <repository>/.git`, and removes any copy of
bug.patch left among the files. Where a task's tests need a repository, `--recipe re-init` deletes the
history and commits the buggy tree instead. `apply` copies a staged Dockerfile into each pool only for a
task whose repaired image gave the Oracle agent reward 1 and the NOP agent reward 0, and records every
decision, the refusals included, in the ledger.

What the image compiled from the fixed source before bug.patch was applied is not removed here; the
Tracer's record admission looks for an agent reading it.
"""
from __future__ import annotations

import argparse
import functools
import hashlib
import importlib.util
import json
import shutil
import sys
from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType

BLOCK_DIR = Path(__file__).resolve().parents[1]
LEAKY = ("fix-at-head", "fix-in-history", "patch-in-image")
SETTLED = ("harbor-base", "re-init")
RECIPES = ("delete", "re-init")
REMOVES = {
    "delete": "RUN rm -rf {repository}/.git\n",
    "re-init": "RUN cd {repository} && rm -rf .git && git init -q && git add -A && git -c user.name=legoflow "
               "-c user.email=legoflow@localhost commit -q -m baseline\n",
}
SCHEMA = "legoflow.image_repairs.v1"


@functools.cache
def provenance() -> ModuleType:
    """scripts/sft_record_provenance.py at the repository root: the one reading of what an image leaves in reach."""
    spec = importlib.util.spec_from_file_location("repair_provenance", BLOCK_DIR.parent.parent / "scripts" / "sft_record_provenance.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def repaired(dockerfile: str, task: str, *, recipe: str = "delete") -> tuple[str | None, str]:
    """The Dockerfile with the reference fix out of the agent's reach, and the layout it then has.

    Args:
        dockerfile: the task image's Dockerfile.
        task: the task's id, which tells a second clone of somebody else's repository from one that may hold
            this task's history.
        recipe: `delete` removes the repository's history; `re-init` replaces it with one commit of the buggy tree.

    Returns:
        The repaired Dockerfile and its layout, or `(None, layout)` when the image keeps nothing, or when
        lines cannot settle it (a layout the reader does not trust).

    Raises:
        ValueError: when the recipe does not exist.
    """
    if recipe not in RECIPES:
        raise ValueError(f"unknown recipe {recipe!r}: one of {', '.join(RECIPES)}")
    text, added = dockerfile.rstrip("\n") + "\n", False
    for _ in range(8):                                   # a repository above the bug may keep its history too
        details = provenance().image_details(text, task)
        if details["layout"] in SETTLED:
            return (text if added else None), details["layout"]
        if details["layout"] not in LEAKY:
            return None, details["layout"]
        if details["layout"] == "patch-in-image":
            text, added = text + "".join(f"RUN rm -f {path}\n" for path in details["patch_left"]), True
        else:
            text, added = text + REMOVES[recipe].format(repository=details["repository"]), True
    return None, provenance().image_details(text, task)["layout"]


def stage(pool: Path, out: Path, tasks: Iterable[str] | None = None, *, recipe: str = "delete") -> list[dict]:
    """Write repaired copies of the pool's tasks under `out`, with a report; the pool itself is not touched.

    Args:
        pool: a directory of task directories.
        out: where the copies go; a task's copy is never written over an existing directory.
        tasks: the ids to look at; every task directory of the pool when None.
        recipe: see `repaired`.

    Returns:
        The report's entries, one per task looked at.

    Raises:
        FileExistsError: when `out` already holds a copy of one of the tasks or an earlier report; nothing is
            written then.
    """
    names = list(tasks) if tasks is not None else sorted(path.name for path in pool.iterdir() if path.is_dir())
    if (out / "repairs.json").exists():
        raise FileExistsError(f"{out / 'repairs.json'} already exists: it describes the copies beside it, so another set goes to another --out")
    taken = [name for name in names if (out / name).exists()]
    if taken:
        raise FileExistsError(f"{out / taken[0]} already exists: give an empty --out, or move the earlier copies away")
    entries = []
    for name in names:
        dockerfile = pool / name / "environment" / "Dockerfile"
        if not dockerfile.is_file():
            entries.append({"task": name, "repaired": False, "reason": "not in the pool"})
            continue
        if not dockerfile.resolve().is_relative_to((pool / name).resolve()):
            # the copy keeps its links: the repair would be written through this one, into whatever it points at
            entries.append({"task": name, "repaired": False, "reason": "Dockerfile is reached through a symbolic link"})
            continue
        raw = dockerfile.read_bytes()
        before = raw.decode("utf-8", errors="replace")
        after, layout = repaired(before, name, recipe=recipe)
        if after is None:
            entries.append({"task": name, "repaired": False, "reason": f"layout {layout}"})
            continue
        added = after[len(before.rstrip("\n")) + 1:]                    # the lines the repair put at the end
        repaired_bytes = raw.rstrip(b"\n") + b"\n" + added.encode("utf-8")   # the file's own bytes are kept
        shutil.copytree(pool / name, out / name, symlinks=True)
        (out / name / "environment" / "Dockerfile").write_bytes(repaired_bytes)
        entries.append({"task": name, "repaired": True, "layout": provenance().image_details(before, name)["layout"],
                        "layout_after": layout, "added": added.splitlines(),
                        "sha256_before": hashlib.sha256(raw).hexdigest(), "sha256_after": hashlib.sha256(repaired_bytes).hexdigest()})
    out.mkdir(parents=True, exist_ok=True)
    (out / "repairs.json").write_text(json.dumps({"schema": SCHEMA, "recipe": recipe, "pool": str(pool.resolve()),
                                                  "staged_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "entries": entries}, indent=2) + "\n",
                                      encoding="utf-8")
    return entries


def trial(jobs: Path, task: str) -> dict:
    """What Harbor's trials under `jobs` say about one task: its reward, and why that cannot be trusted when it cannot.

    Every `result.json` below `jobs` is read, so a directory may hold several runs of one agent: Harbor refuses
    to reuse a job directory with another configuration, and a pass that was stopped and resumed has more than one.
    """
    rewards = []
    for path in sorted(jobs.rglob("result.json")):
        try:
            row = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue                                   # a result that could not be read establishes nothing
        if not isinstance(row, dict) or row.get("task_name") != task:
            continue
        verifier = row.get("verifier_result")
        verifier = verifier if isinstance(verifier, dict) else {}
        verifier = verifier.get("rewards")
        reward = verifier.get("reward") if isinstance(verifier, dict) else None
        rewards.append((row.get("exception_info"), None if isinstance(reward, bool) or not isinstance(reward, (int, float)) else reward))
    if not rewards:
        return {"reward": None, "problem": ""}
    if len(rewards) > 1:
        return {"reward": None, "problem": "duplicate trial results"}
    exception, reward = rewards[0]
    return {"reward": reward, "problem": "Harbor trial exception" if exception else ""}


def verdict(result: dict, agent: str, expected: float) -> str:
    """Why a trial does not show `expected`; empty when it does."""
    if result["problem"]:
        return result["problem"]
    if result["reward"] is None:
        return f"{agent} trial missing"
    return "" if result["reward"] == expected else f"{agent} reward {result['reward']}"


def apply(stage_dir: Path, pools: list[Path], oracle_jobs: Path, nop_jobs: Path, ledger: Path | None = None, *,
          dry_run: bool = False) -> dict[str, dict]:
    """Copy each staged Dockerfile into every pool where the task's repaired image passed both checks.

    Args:
        stage_dir: what `stage` wrote.
        pools: the pools holding the tasks; a pool is changed only where its Dockerfile is still the one that
            was staged.
        oracle_jobs: Harbor's job directory of the Oracle trials of the staged copies.
        nop_jobs: the same for the NOP trials.
        ledger: a JSON list that this run's decisions are appended to.
        dry_run: decide and return without writing anything, the ledger included; a task that would be
            changed is then `to apply`.

    Returns:
        Task id -> decision (`applied`, `already applied` or `refused`; `to apply` under `dry_run`), the
        reason of a refusal, and the rewards.

    Raises:
        ValueError: when no pool is given.
        OSError: when a pool cannot be written; the ledger then records what was written and what was not.
    """
    if not pools:
        raise ValueError("no pool given: a repair would be recorded that nobody holds")
    entries = [entry for entry in json.loads((stage_dir / "repairs.json").read_text(encoding="utf-8"))["entries"] if entry.get("repaired")]
    decided: dict[str, dict] = {}
    for entry in entries:                              # everything is read and decided before anything is written
        task = entry["task"]
        oracle, nop = trial(oracle_jobs, task), trial(nop_jobs, task)
        staged = stage_dir / task / "environment" / "Dockerfile"
        staged_now = hashlib.sha256(staged.read_bytes()).hexdigest() if staged.is_file() else None
        if staged_now != entry["sha256_after"]:        # the trials ran on other bytes than these
            reason = "staged copy differs from what was validated"
        else:
            reason = verdict(oracle, "Oracle", 1.0) or verdict(nop, "NOP", 0.0)
        states = {}
        for pool in pools:
            current = pool / task / "environment" / "Dockerfile"
            now = hashlib.sha256(current.read_bytes()).hexdigest() if current.is_file() else None
            if now == entry["sha256_after"]:
                states[str(pool)] = "already applied"
            elif now is None:
                states[str(pool)] = "not in the pool"
            elif now != entry["sha256_before"]:
                states[str(pool)] = "pool differs from what was staged"
            else:
                states[str(pool)] = "left alone" if reason else "to apply"
        refused = [state for state in states.values() if state in ("not in the pool", "pool differs from what was staged")]
        reason = reason or (refused[0] if refused else "")
        decided[task] = {"decision": "refused" if reason else "to apply", "reason": reason, "oracle_reward": oracle["reward"], "nop_reward": nop["reward"],
                         "layout": entry["layout"], "layout_after": entry["layout_after"], "added": entry["added"],
                         "sha256_before": entry["sha256_before"], "sha256_after": entry["sha256_after"], "pools": states}
    if dry_run:
        return decided
    try:
        for task, row in decided.items():
            if row["decision"] == "refused":
                continue
            for pool, state in list(row["pools"].items()):
                if state != "to apply":
                    continue
                try:
                    shutil.copyfile(stage_dir / task / "environment" / "Dockerfile", Path(pool) / task / "environment" / "Dockerfile")
                except OSError as error:
                    row["pools"][pool] = "could not be written"
                    row["decision"], row["reason"] = "refused", "could not be written"
                    raise error
                row["pools"][pool] = "applied"
            if row["decision"] != "refused":
                row["decision"] = "applied" if "applied" in row["pools"].values() else "already applied"
    finally:
        if ledger is not None:
            runs = json.loads(ledger.read_text(encoding="utf-8")) if ledger.is_file() else []
            runs.append({"schema": SCHEMA, "applied_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "stage": str(stage_dir.resolve()),
                         "oracle_jobs": str(oracle_jobs.resolve()), "nop_jobs": str(nop_jobs.resolve()),
                         "entries": [{"task": task, **row} for task, row in decided.items()]})
            ledger.parent.mkdir(parents=True, exist_ok=True)
            ledger.write_text(json.dumps(runs, indent=2) + "\n", encoding="utf-8")
    return decided


def main(argv: list[str] | None = None) -> int:
    """Run a command; 0 when it ran, 2 when it refused."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    stager = commands.add_parser("stage", help="write repaired copies of a pool's tasks to another directory")
    stager.add_argument("--pool", type=Path, required=True)
    stager.add_argument("--out", type=Path, required=True, help="where the copies go; a directory that does not hold them yet")
    stager.add_argument("--task", action="append", help="look at this task only (repeatable); default: every task in the pool")
    stager.add_argument("--recipe", choices=RECIPES, default="delete")
    applier = commands.add_parser("apply", help="copy the staged Dockerfiles that passed Oracle and NOP into the pools")
    applier.add_argument("--stage", type=Path, required=True)
    applier.add_argument("--pool", type=Path, action="append", required=True)
    applier.add_argument("--oracle-jobs", type=Path, required=True)
    applier.add_argument("--nop-jobs", type=Path, required=True)
    applier.add_argument("--ledger", type=Path, help="a JSON list this run's decisions are appended to")
    applier.add_argument("--dry-run", action="store_true", help="show the decisions without writing anything")
    args = parser.parse_args(argv)
    try:
        if args.command == "stage":
            entries = stage(args.pool, args.out, args.task, recipe=args.recipe)
            repaired_count = sum(1 for entry in entries if entry["repaired"])
            print(f"{repaired_count} repaired, {len(entries) - repaired_count} left alone -> {args.out / 'repairs.json'}")
            for entry in entries:
                if not entry["repaired"] and entry["reason"] not in [f"layout {layout}" for layout in SETTLED + ("other",)]:
                    print(f"  {entry['task']}: {entry['reason']}")
        else:
            decided = apply(args.stage, args.pool, args.oracle_jobs, args.nop_jobs, args.ledger, dry_run=args.dry_run)
            for task, row in decided.items():
                print(f"  {task}: {row['decision']}" + (f" ({row['reason']})" if row["reason"] else ""))
            print(f"{sum(1 for row in decided.values() if row['decision'] == 'applied')} applied, "
                  f"{sum(1 for row in decided.values() if row['decision'] == 'already applied')} already applied, "
                  f"{sum(1 for row in decided.values() if row['decision'] == 'refused')} refused")
    except (OSError, ValueError, KeyError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
