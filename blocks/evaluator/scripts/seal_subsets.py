#!/usr/bin/env python3
"""Seal the audit's tasks before anything is trained on, or scored by, the loop.

A model is scored on tasks it must never have trained on, and the list of those tasks has to be fixed before anyone has
seen a result. This draws nested audit sets (320, 32 and 24 tasks by default) from the tasks `qualify_tasks.py` found
sound on the evaluating host, splits every size evenly over the benchmarks given and stratifies each draw by repository.
It keeps an ordered reserve for every audited repository, and refuses a training task that is an audit task, a reserve
or a withdrawn one under this or another name, or that comes from a repository with one.

Usage, from blocks/evaluator:
  python3 scripts/seal_subsets.py seal --source REGISTRY:DATASET[@VERSION]:QUALIFICATION [--source ...] \
      [--sizes 320,32,24] [--seed 20261203] [--reserve-ratio 0.25] [--aliases aliases.txt] [--exclude panel.txt] \
      --out artifacts/sealed/<name> [--refreeze]
  python3 scripts/seal_subsets.py check-training --seal artifacts/sealed/<name> --candidates training_ids.txt
  python3 scripts/seal_subsets.py substitute --seal artifacts/sealed/<name> --task <id> --qualification <manifest.json>

A source is a Harbor registry with the dataset entry to draw from and that entry's qualification manifest. A task enters
the draw only when the registry lists it and the manifest calls it sound. `--exclude` names tasks already looked at (a
panel, a diagnosis); `--aliases` holds `alias = canonical` lines for issues known under more than one name. The directory
written holds `seal.json` (the sets, the reserves, each task's environment, the hashes of everything read and of the
files beside it), `audit_<size>.txt` and `registry_<size>.json` for each size, `audit_slice.txt` (the largest set, for
the weakness report's `--audit-slice`) and `protected_ids.txt`. A file changed by hand makes the seal refused.

A second run on the same inputs writes nothing; one whose inputs, or draw, differ is refused, since once a model has been
scored on a seal, moving its tasks breaks every comparison. A reserve takes an audit task's place only when a
qualification manifest says that task no longer passes on the host; every substitution is on record.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
import tomllib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from seal_draw import canonical_of, draw, population_of, repository_of, sizes_of, weights_of  # noqa: I001  (beside this script)

SCHEMA = "legoflow.sealed_subsets.v1"
SUMMARY = "Seal the audit's tasks: nested sets drawn from the tasks a qualification found sound."
FAILING = ("unpassable", "unsound", "unresolved")       # what a manifest must say to let a reserve step in


class Refused(ValueError):
    """A rule of the seal, not a broken input, stands in the way."""


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def read_json(path: Path) -> object:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as failure:
        raise ValueError(f"cannot read {path}: {failure}") from failure


def read_names(path: Path | None) -> set[str]:
    """The names in a text file, one a line; `#` starts a comment."""
    if path is None:
        return set()
    return {line.split("#", 1)[0].strip() for line in path.read_text(encoding="utf-8").splitlines()} - {""}


def read_aliases(path: Path | None) -> dict[str, str]:
    """`alias = canonical` a line for issues known under more than one name; `#` starts a comment."""
    aliases: dict[str, str] = {}
    for name in sorted(read_names(path)):
        if "=" not in name:
            raise ValueError(f"{path}: a line is not `alias = canonical`: {name!r}")
        alias, canonical = (part.strip() for part in name.split("=", 1))
        aliases[alias] = canonical
    return aliases






def source_of(spec: str) -> dict:
    """One `REGISTRY:DATASET[@VERSION]:QUALIFICATION`: the registry entry's tasks, the qualification's verdicts and
    the hash of each file. A version absent from the spec is the qualification manifest's."""
    parts = spec.split(":")
    if len(parts) != 3:
        raise ValueError(f"a source is REGISTRY:DATASET[@VERSION]:QUALIFICATION, not {spec!r}")
    registry_path, qualification_path = Path(parts[0]), Path(parts[2])
    dataset, _, version = parts[1].partition("@")
    entries, manifest = read_json(registry_path), read_json(qualification_path)
    if not isinstance(entries, list) or not isinstance(manifest, dict) or not isinstance(manifest.get("tasks"), dict):
        raise ValueError(f"{spec}: the registry must be a Harbor registry and the qualification a manifest")
    version = version or manifest.get("version") or None
    matching = [entry for entry in entries if isinstance(entry, dict) and entry.get("name") == dataset
                and (version is None or str(entry.get("version")) == version)]
    if len(matching) != 1:
        raise ValueError(f"expected exactly one registry entry named {dataset!r}"
                         f"{f' version {version!r}' if version else ''} in {registry_path}, found {len(matching)}")
    tasks: dict[str, dict] = {str(task["name"]): task for task in matching[0].get("tasks") or []
                             if isinstance(task, dict) and task.get("name")}
    return {"dataset": dataset, "version": str(matching[0].get("version")), "registry_sha256": sha256_file(registry_path),
            "qualification_sha256": sha256_file(qualification_path),
            "verdicts": {str(name): str(state) for name, state in manifest["tasks"].items()}, "tasks": tasks,
            "paths": {"registry": str(registry_path), "qualification": str(qualification_path)}}



def image_identity(task: dict, registry_dir: Path) -> str:
    """What a task's environment is: the image it names, the hash of its build inputs, or its pinned source."""
    if task.get("git_url"):
        return f"git:{task['git_url']}@{task.get('git_commit_id')}:{task.get('path')}"
    folder = Path(str(task.get("path") or ""))
    if not folder.is_absolute():
        folder = registry_dir / folder
    try:
        config = tomllib.loads((folder / "task.toml").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        config = {}
    environment = config.get("environment")
    if not isinstance(environment, dict):
        environment = {}
    if environment.get("docker_image"):
        return f"image:{environment['docker_image']}"
    files = sorted(path for path in (folder / "environment").rglob("*") if path.is_file() and not path.is_symlink())
    hashed = hashlib.sha256()
    for path in files:
        hashed.update(path.relative_to(folder).as_posix().encode() + b"\0" + path.read_bytes() + b"\0")
    return f"build:{hashed.hexdigest()[:16]}" if files else "unknown"




def finish(sealed: dict) -> dict:
    """What follows from a seal: the identities training may never touch, the hash of the draw with its inputs
    (which a reserve substitution leaves alone) and the hash of everything (which it changes)."""
    aliases = sealed["aliases"]
    tasks = set(sealed["tasks"])
    canonical = {canonical_of(task, aliases) for task in tasks} | tasks
    aliased = {alias for alias in aliases if canonical_of(alias, aliases) in canonical}
    sealed["protected"] = {"ids": sorted(tasks | aliased),
                           "repositories": sorted({repository_of(issue) for issue in canonical})}
    draw_keys = ["inputs", "seed", "sizes", "reserve_ratio", "draw"]
    if sealed.get("weights") is not None:
        draw_keys.append("weights")
    sealed["draw_sha256"] = digest({key: sealed[key] for key in draw_keys})
    sealed["seal_sha256"] = digest({key: value for key, value in sealed.items() if key != "seal_sha256"})
    return sealed


def check_training(sealed: dict, candidates: list[str]) -> list[tuple[str, str]]:
    """The candidates a training pool may not take, each with the reason."""
    aliases, protected = sealed["aliases"], set(sealed["protected"]["ids"])
    repositories = set(sealed["protected"]["repositories"])
    refused: list[tuple[str, str]] = []
    for name in candidates:
        canonical = canonical_of(name, aliases)
        if name in protected or canonical in protected:
            refused.append((name, f"{'an alias of ' if canonical != name else ''}{canonical}, an audit task or a reserve"))
        elif repository_of(canonical) in repositories:
            refused.append((name, f"its repository {repository_of(canonical)} has an audit task or a reserve"))
    return refused


def substitute(sealed: dict, task: str, state: str | None) -> dict:
    """Take an audit task out of every set it is in and move the first reserve of its repository into its place.
    Only a qualification failure allows it: `state` is what the manifest of the evaluating host says."""
    if state == "sound":
        raise Refused(f"{task} is still sound on the evaluating host: a reserve replaces an audit task only "
                      f"when its qualification fails")
    if task not in sealed["tasks"] or not any(task in members for members in sealed["subsets"].values()):
        raise Refused(f"{task} is not an audit task of this seal")
    repo = repository_of(canonical_of(task, sealed["aliases"]))
    if not sealed["reserves"].get(repo):
        raise Refused(f"no reserve is left in {repo}: the audit would shrink")
    reserve = sealed["reserves"][repo].pop(0)
    for members in sealed["subsets"].values():
        if task in members:
            members[members.index(task)] = reserve
    sealed["withdrawn"].append({"task": task, "replaced_by": reserve, "state": state or "unresolved"})
    return finish(sealed)


def SIDE_FILES(sealed: dict) -> set[str]:
    """The files a seal writes beside `seal.json`: what Harbor runs, what the weakness report excludes, what training keeps away from."""
    return {f"{kind}_{size}.{ext}" for size in sealed["subsets"] for kind, ext in (("audit", "txt"), ("registry", "json"))} | {
        "audit_slice.txt", "protected_ids.txt"}


def write(out: Path, sealed: dict) -> None:
    """Write a seal; `seal.json`, which names the rest, goes last."""
    out.mkdir(parents=True, exist_ok=True)
    largest = str(max(int(size) for size in sealed["subsets"]))
    for size, members in sealed["subsets"].items():
        (out / f"audit_{size}.txt").write_text("".join(f"{task}\n" for task in members), encoding="utf-8")
        (out / f"registry_{size}.json").write_text(json.dumps([{
            "name": f"{sealed['name']}-{size}", "version": "1.0",
            "description": f"Sealed audit set of {size} tasks (draw {sealed['draw_sha256'][:12]}).",
            "tasks": [sealed["tasks"][task] for task in members]}], indent=1) + "\n", encoding="utf-8")
    (out / "audit_slice.txt").write_bytes((out / f"audit_{largest}.txt").read_bytes())
    (out / "protected_ids.txt").write_text("".join(f"{task}\n" for task in sealed["protected"]["ids"]), encoding="utf-8")
    sealed["files"] = {name: sha256_file(out / name) for name in sorted(SIDE_FILES(sealed)) if (out / name).is_file()}
    sealed["seal_sha256"] = digest({key: value for key, value in sealed.items() if key != "seal_sha256"})
    (out / "seal.json").write_text(json.dumps(sealed, indent=1, sort_keys=True) + "\n", encoding="utf-8")


def intact(sealed: dict, folder: Path | None = None) -> dict:
    """A seal read back is the one that was written, and its side files are the ones it wrote; one changed by
    hand is refused."""
    if sealed.get("seal_sha256") != digest({key: value for key, value in sealed.items() if key != "seal_sha256"}):
        raise ValueError("the seal was changed after it was written")
    for name, pinned in (sealed.get("files") or {}).items():
        if folder is not None and (folder / name).is_file() and sha256_file(folder / name) != pinned:
            raise ValueError(f"{folder / name} is not the file the seal wrote")
    return sealed


def build(args: argparse.Namespace) -> dict:
    if not math.isfinite(args.reserve_ratio) or args.reserve_ratio < 0:
        raise ValueError("the reserve ratio is a share, so not negative and a number")
    sizes, aliases, excluded = sizes_of(args.sizes), read_aliases(args.aliases), read_names(args.exclude)
    sources = [source_of(spec) for spec in args.source]
    weights = weights_of(getattr(args, "weights", None), len(sources))
    names = [f"{source['dataset']}@{source['version']}" for source in sources]
    if len(set(names)) != len(names):
        raise ValueError(f"the sources repeat a dataset: {names}")
    populations = [population_of(source, aliases, excluded) for source in sources]
    subsets, reserves = draw(populations, sizes, args.seed, args.reserve_ratio, names, weights=weights)
    drawn = ({task for members in subsets.values() for task in members}
             | {task for rest in reserves.values() for task in rest})
    picked = [(index, task) for index, source in enumerate(sources) for task in sorted(source["tasks"]) if task in drawn]
    sealed = {
        "schema": SCHEMA, "name": args.name, "seed": args.seed, "sizes": sizes, "reserve_ratio": args.reserve_ratio,
        **({"weights": weights} if weights is not None else {}),
        "inputs": {"sources": [{key: source[key] for key in ("dataset", "version", "registry_sha256", "qualification_sha256")}
                               | {"eligible": len(population)} for source, population in zip(sources, populations, strict=True)],
                   "aliases_sha256": digest(aliases), "exclude_sha256": digest(sorted(excluded))},
        "paths": {"sources": [source["paths"] for source in sources],
                  "aliases": str(args.aliases) if args.aliases else None, "exclude": str(args.exclude) if args.exclude else None},
        "draw": {"subsets": subsets, "reserves": reserves},
        "subsets": {size: list(members) for size, members in subsets.items()},
        "reserves": {repo: list(rest) for repo, rest in reserves.items()}, "aliases": aliases, "withdrawn": [],
        "images": {task: image_identity(sources[index]["tasks"][task], Path(sources[index]["paths"]["registry"]).parent)
                   for index, task in picked},
        "tasks": {task: sources[index]["tasks"][task] for index, task in picked},
    }
    return finish(sealed)


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=SUMMARY)
    sub = parser.add_subparsers(dest="subcommand", required=True)
    sealing = sub.add_parser("seal", help="draw the nested audit sets")
    sealing.add_argument("--source", action="append", required=True, metavar="REGISTRY:DATASET[@VERSION]:QUALIFICATION")
    sealing.add_argument("--sizes", default="320,32,24", help="nested audit sizes, largest first (default: 320,32,24)")
    sealing.add_argument("--weights", default=None, help="optional comma-separated source weights (default: even split)")
    sealing.add_argument("--seed", type=int, default=20261203)
    sealing.add_argument("--reserve-ratio", type=float, default=0.25,
                         help="reserves kept for a repository, as a share of its audit seats, at least one")
    sealing.add_argument("--aliases", type=Path, help="issue aliases, one a line as `alias = canonical`")
    sealing.add_argument("--exclude", type=Path, help="tasks already looked at, one a line: never drawn")
    sealing.add_argument("--name", default="legoflow-audit", help="dataset name of the sealed registries")
    sealing.add_argument("--out", type=Path, required=True)
    sealing.add_argument("--refreeze", action="store_true", help="replace a seal whose inputs changed")
    check = sub.add_parser("check-training", help="refuse training tasks that touch the audit")
    check.add_argument("--seal", type=Path, required=True)
    check.add_argument("--candidates", type=Path, required=True, help="task names, one a line")
    swap = sub.add_parser("substitute", help="move the first reserve of a repository into a failed audit task's place")
    swap.add_argument("--seal", type=Path, required=True)
    swap.add_argument("--task", required=True)
    swap.add_argument("--qualification", type=Path, required=True, help="the manifest that shows the failure")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv if argv is not None else sys.argv[1:])
    folder = args.out if args.subcommand == "seal" else args.seal
    stored = folder / "seal.json"
    try:
        if args.subcommand == "seal":
            fresh = build(args)
            if stored.is_file() and not args.refreeze:
                old = read_json(stored)
                if not isinstance(old, dict):
                    raise ValueError(f"{stored} is not a seal")
                intact(old)
                if old.get("draw_sha256") == fresh["draw_sha256"]:
                    print(f"already sealed: {len(fresh['subsets'][str(fresh['sizes'][0])])} audit tasks at {args.out}")
                    return 0
                moved = sorted(key for key in ("sources", "aliases_sha256", "exclude_sha256")
                               if old.get("inputs", {}).get(key) != fresh["inputs"][key])
                if old.get("weights") != fresh.get("weights"):
                    moved.append("weights")
                print(f"ERROR: {stored} was sealed from other inputs ({', '.join(moved) or 'the seed, the sizes or the reserves'});"
                      " refusing to redraw the audit without --refreeze.", file=sys.stderr)
                return 3
            write(args.out, fresh)
            print(f"sealed {len(fresh['subsets'][str(fresh['sizes'][0])])} audit tasks, nested {', '.join(map(str, fresh['sizes']))}, "
                  f"with {sum(map(len, fresh['reserves'].values()))} reserves at {args.out}")
            return 0
        sealed = read_json(stored)
        if not isinstance(sealed, dict) or sealed.get("schema") != SCHEMA:
            raise ValueError(f"{stored} is not a seal of this kind")
        intact(sealed, args.seal)
        if args.subcommand == "check-training":
            refused = check_training(sealed, sorted(read_names(args.candidates)))
            for name, reason in refused:
                print(f"{name}\t{reason}")
            if refused:
                print(f"ERROR: {len(refused)} of the candidates touch the audit; they cannot be trained on", file=sys.stderr)
                return 3
            print("every candidate is clear of the audit")
            return 0
        manifest = read_json(args.qualification)
        verdicts = manifest.get("tasks") if isinstance(manifest, dict) else None
        state = str(verdicts.get(args.task)) if isinstance(verdicts, dict) and args.task in verdicts else None
        if state not in FAILING:
            raise Refused(f"{args.task} is not recorded as failing on the evaluating host in {args.qualification}")
        substitute(sealed, args.task, state)
        write(args.seal, sealed)
        print(f"substituted {sealed['withdrawn'][-1]['replaced_by']} for {args.task} at {args.seal}")
        return 0
    except Refused as failure:
        print(f"ERROR: {failure}", file=sys.stderr)
        return 3
    except (KeyError, TypeError, ValueError, OSError) as failure:
        print(f"ERROR: {failure}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
