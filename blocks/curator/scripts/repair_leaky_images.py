#!/usr/bin/env python3
"""Put the reference fix out of the agent's reach in task images that keep it in the repository's history.

Most task images clone the fixed commit, apply bug.patch to the working tree and delete .git. Some keep it
(69 of the 4,970 tasks attached from Lego-X/LegoFlow-SWE): there HEAD is still the fixed commit, or one
revision back, and `git diff` prints the fix reversed. import_legoflow_swe.py refuses such images; this
repairs the ones already in a pool, in steps that leave the pool alone until the repair is validated:

    python3 repair_leaky_images.py stage --pool <pool> --out <copies> [--task ID ...] [--recipe re-init]
    harbor run --path <copies> --agent oracle --jobs-dir <jobs>/oracle --job-name run1 --max-retries 0 --delete
    harbor run --path <copies> --agent nop     --jobs-dir <jobs>/nop     --job-name run1 --max-retries 0 --delete
    PYTHONPATH=<this directory> harbor run --path <copies> --agent-import-path image_inventory_agent:InventoryAgent \\
        --disable-verification --jobs-dir <jobs>/inventory --job-name run1
    python3 repair_leaky_images.py apply --stage <copies> --pool <pool> [--pool <merged pool> ...] \\
        --oracle-jobs <jobs>/oracle --nop-jobs <jobs>/nop --harbor <harbor> [--inventory-jobs <jobs>/inventory] \\
        --ledger <ledger.json>

`stage` appends what the other images already do, `RUN rm -rf <repository>/.git`, and removes any copy of
bug.patch left among the files. Where a task's tests need a repository, `--recipe re-init` deletes the
history and commits the buggy tree instead. `apply` copies a staged Dockerfile into each pool only for a
task whose repaired image gave the Oracle agent reward 1 and the NOP agent reward 0, and records every
decision, the refusals included, in the ledger.

Those two rewards show that the task is still valid, not that the fix can no longer be read. `--harbor`
binds the trials to the staged task by Harbor's own checksum of it. The inventory agent (image_inventory_agent.py
beside this file) lists what the built image holds; `--inventory-jobs` changes a pool only for a task whose
listing found no git store but the one Harbor makes at the start of a trial and no patch remnant, and records
what else it found.

What the image compiled from the fixed source before bug.patch was applied is not removed here; the
Tracer's record admission looks for an agent reading it.
"""
from __future__ import annotations

import argparse
import fcntl
import functools
import hashlib
import importlib.util
import json
import os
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
    # the repository made again belongs to whoever owns its directory, as the clone did: it is made while the
    # directory is root's, because git refuses a repository in a directory owned by another user, and both are
    # then given back (pgbackrest-1735's harness lists the tree with `git ls-files`, as `testuser`)
    "re-init": "RUN cd {repository} && owner=$(stat -c %u:%g .) && chown 0:0 . && rm -rf .git && git init -q && git add -A "
               "&& git -c user.name=legoflow -c user.email=legoflow@localhost commit -q -m baseline && chown \"$owner\" . "
               "&& chown -R \"$owner\" .git\n",
}
SCHEMA = "legoflow.image_repairs.v1"
# what a listing may still hold after the repair, and why each stops the pool from being changed
REFUSED_BY_LISTING = (("unchecked", "a listing that does not say what its stores hold"),
                      ("holds_fixed_commit", "the repaired image still holds the fixed commit"),
                      ("own_history", "the repaired image still holds its repository's history"),
                      ("remnants", "the repaired image still holds a patch remnant"),
                      ("no_repository", "the repaired image holds no repository: Harbor made none in it, so a trial in it could not capture an agent's patch"))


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
        if dockerfile.is_symlink() or not dockerfile.resolve().is_relative_to((pool / name).resolve()):
            # the copy keeps its links: the repair would be written through this one, wherever it points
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
        staged = out / name / "environment" / "Dockerfile"
        if not staged.resolve().is_relative_to(out.resolve() / name):  # a directory on the way is a link out of the copy
            shutil.rmtree(out / name)
            entries.append({"task": name, "repaired": False, "reason": "Dockerfile is reached through a symbolic link"})
            continue
        staged.unlink(missing_ok=True)                                   # the copy's Dockerfile is a file of its own
        staged.write_bytes(repaired_bytes)
        entries.append({"task": name, "repaired": True, "layout": provenance().image_details(before, name)["layout"],
                        "layout_after": layout, "added": added.splitlines(),
                        "sha256_before": hashlib.sha256(raw).hexdigest(), "sha256_after": hashlib.sha256(repaired_bytes).hexdigest()})
    out.mkdir(parents=True, exist_ok=True)
    (out / "repairs.json").write_text(json.dumps({"schema": SCHEMA, "recipe": recipe, "pool": str(pool.resolve()),
                                                  "staged_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "entries": entries}, indent=2) + "\n",
                                      encoding="utf-8")
    return entries


@functools.cache
def trials() -> ModuleType:
    """harbor_trials.py beside this file: what Harbor's trial records establish, and Harbor's own checksum of a task."""
    spec = importlib.util.spec_from_file_location("curator_harbor_trials", Path(__file__).with_name("harbor_trials.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


trial, trial_checksum, verdict, harbor_checksum, inventory = (getattr(trials(), name) for name in (
    "trial", "trial_checksum", "verdict", "harbor_checksum", "inventory"))


def apply(stage_dir: Path, pools: list[Path], oracle_jobs: Path, nop_jobs: Path, ledger: Path | None = None, *,
          dry_run: bool = False, harbor: Path | None = None, inventory_jobs: Path | None = None,
          tasks: Iterable[str] | None = None) -> dict[str, dict]:
    """Copy each staged Dockerfile into every pool where the task's repaired image passed both checks.

    Args:
        stage_dir: what `stage` wrote.
        pools: the pools holding the tasks; a pool is changed only where its Dockerfile is still the one that
            was staged.
        oracle_jobs: Harbor's job directory of the Oracle trials of the staged copies.
        nop_jobs: the same for the NOP trials.
        ledger: a JSON list that this run's decisions are appended to.
        dry_run: decide and return without writing anything, the ledger included; a task that would be
            changed is then `to apply`, and one whose pools already hold the repair `already applied`.
        harbor: Harbor's executable. Given it, the trials of a task must have recorded, as Harbor's checksum,
            the very task directory that is about to be applied, every file of it; without it only the
            Dockerfile's own hash is compared with the report.
        inventory_jobs: Harbor's job directory of the inventory agent's trials (image_inventory_agent.py beside
            this file), which lists what an image holds. Given it, a task is changed only when a listing of
            the repaired image finished, found the baseline (the one-commit repository Harbor makes at the
            start of a trial, against which it captures an agent's patch), and found no git store holding the
            fixed commit, no store of the task's own repository besides that baseline, and no patch remnant.
            A listing that finds no repository at all is refused: Harbor could not make its baseline in the
            image, and a task like that takes `--recipe re-init`. What else a listing found is
            recorded under `inventory`. It needs `harbor`.
        tasks: the tasks to look at; every task of the report when None. A pool holds one language beside the
            merged pool, so one run names the tasks of one language and the ledger says nothing of the others.

    Returns:
        Task id -> decision (`applied`, `already applied` or `refused`; `to apply` under `dry_run`), the
        reason of a refusal, the rewards, and what the listing found besides Harbor's own repository.

    Raises:
        ValueError: when no pool is given, when the report names a task twice, when Harbor's checksum cannot
            be computed, or when an inventory is asked for without Harbor.
        OSError: when a pool cannot be written; the ledger then records what was written and what was not.
    """
    if not pools:
        raise ValueError("no pool given: a repair would be recorded that nobody holds")
    if inventory_jobs is not None and harbor is None:
        raise ValueError("a listing is bound to the staged task by Harbor's checksum: give --harbor with --inventory-jobs")
    wanted = None if tasks is None else set(tasks)
    entries = [entry for entry in json.loads((stage_dir / "repairs.json").read_text(encoding="utf-8"))["entries"]
               if entry.get("repaired") and (wanted is None or entry["task"] in wanted)]
    named = [entry["task"] for entry in entries]
    if len(set(named)) != len(named):
        raise ValueError(f"repairs.json names task {next(task for task in named if named.count(task) > 1)} twice")
    decided: dict[str, dict] = {}
    payload: dict[str, bytes] = {}
    for entry in entries:                              # everything is read and decided before anything is written
        task = entry["task"]
        oracle, nop = trial(oracle_jobs, task, "oracle"), trial(nop_jobs, task, "nop")
        staged = stage_dir / task / "environment" / "Dockerfile"
        payload[task] = staged.read_bytes() if staged.is_file() else b""
        listed = None
        if hashlib.sha256(payload[task]).hexdigest() != entry["sha256_after"]:   # the trials ran on other bytes than these
            reason = "staged copy differs from what was validated"
        else:
            reason = verdict(oracle, "Oracle", 1.0) or verdict(nop, "NOP", 0.0)
            checksum = harbor_checksum(harbor, stage_dir / task) if harbor is not None else None
            if not reason and harbor is not None and {trial_checksum(oracle_jobs, task, "oracle"), trial_checksum(nop_jobs, task, "nop")} != {checksum}:
                reason = "staged task differs from the one the trials ran on"
            elif not reason and inventory_jobs is not None:
                listed = inventory(inventory_jobs, task, checksum)
                reason = "no listing of the repaired image"
                if listed is not None:
                    reason = next((text for key, text in REFUSED_BY_LISTING if listed.get(key)), "")
        states = {}
        for pool in pools:
            current = pool / task / "environment" / "Dockerfile"
            now = hashlib.sha256(current.read_bytes()).hexdigest() if current.is_file() else None
            states[str(pool)] = ("already applied" if now == entry["sha256_after"] else
                                 "not in the pool" if now is None else
                                 "pool's Dockerfile is a symbolic link" if current.is_symlink() else
                                 "pool differs from what was staged" if now != entry["sha256_before"] else
                                 "left alone" if reason else "to apply")
        refused = [state for state in states.values() if state in ("not in the pool", "pool differs from what was staged", "pool's Dockerfile is a symbolic link")]
        reason = reason or (refused[0] if refused else "")
        settled = all(state == "already applied" for state in states.values())     # every pool already holds the repair
        decided[task] = {"decision": "refused" if reason else "already applied" if settled else "to apply", "reason": reason,
                         "oracle_reward": oracle["reward"], "nop_reward": nop["reward"],
                         "inventory": listed,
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
                current = Path(pool) / task / "environment" / "Dockerfile"
                temporary = current.with_name(current.name + ".repair-tmp")
                try:
                    if hashlib.sha256(current.read_bytes()).hexdigest() != row["sha256_before"]:
                        raise OSError("the pool's Dockerfile changed while it was being applied")
                    temporary.write_bytes(payload[task])              # the bytes that were checked, and no others
                    os.replace(temporary, current)                    # the pool never holds a half-written Dockerfile
                except OSError as error:
                    temporary.unlink(missing_ok=True)
                    row["pools"][pool] = "could not be written"
                    row["decision"], row["reason"] = "refused", "could not be written"
                    raise error
                row["pools"][pool] = "applied"
            if row["decision"] != "refused":
                row["decision"] = "applied" if "applied" in row["pools"].values() else "already applied"
    finally:
        if ledger is not None:
            ledger.parent.mkdir(parents=True, exist_ok=True)
            with open(ledger, "a+", encoding="utf-8") as handle:
                fcntl.flock(handle, fcntl.LOCK_EX)                    # two runs at once would lose one's record
                try:
                    handle.seek(0)
                    runs = json.loads(handle.read() or "[]")
                    handle.seek(0)
                    handle.truncate()
                    handle.write(json.dumps(runs + [{"schema": SCHEMA, "applied_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                                                     "stage": str(stage_dir.resolve()), "oracle_jobs": str(oracle_jobs.resolve()),
                                                     "nop_jobs": str(nop_jobs.resolve()), "entries": [{"task": task, **row} for task, row in decided.items()]}],
                                            indent=2) + "\n")
                finally:
                    fcntl.flock(handle, fcntl.LOCK_UN)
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
    applier.add_argument("--task", action="append", help="look at this task only (repeatable); default: every task of the report")
    applier.add_argument("--harbor", type=Path, help="Harbor's executable: with it, every trial must have recorded, as the task's checksum, "
                                                    "Harbor's checksum of the staged task that is about to be applied")
    applier.add_argument("--inventory-jobs", type=Path, help="the job directory of the inventory agent's trials: with it, a task is changed only "
                                                           "when a listing of its repaired image found no store holding the fixed commit, "
                                                           "none of the task's own repository, and no patch remnant")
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
            decided = apply(args.stage, args.pool, args.oracle_jobs, args.nop_jobs, args.ledger, dry_run=args.dry_run,
                            harbor=args.harbor, inventory_jobs=args.inventory_jobs, tasks=args.task)
            for task, row in decided.items():
                print(f"  {task}: {row['decision']}" + (f" ({row['reason']})" if row["reason"] else ""))
            print(f"{sum(1 for row in decided.values() if row['decision'] == 'applied')} applied, "
                  f"{sum(1 for row in decided.values() if row['decision'] == 'already applied')} already applied, "
                  f"{sum(1 for row in decided.values() if row['decision'] == 'to apply')} to apply, "
                  f"{sum(1 for row in decided.values() if row['decision'] == 'refused')} refused")
    except (OSError, ValueError, KeyError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
