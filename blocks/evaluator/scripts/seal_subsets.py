#!/usr/bin/env python3
"""Seal the audit's tasks before anything is trained on, or scored by, the loop.

A model is scored on tasks it must never have trained on, and the list of those tasks has to be fixed before anyone
has seen a result. This draws nested audit sets (320, 32 and 24 tasks by default) from the tasks that
`qualify_tasks.py` found sound on the evaluating host, splits every size evenly over the benchmarks given, and
stratifies each draw by repository. It keeps an ordered reserve for every audited repository, and it refuses a
training task that is an audit task, a reserve or a withdrawn one under this or another name, or that comes from a
repository with one.

Usage, from blocks/evaluator:
  python3 scripts/seal_subsets.py seal --source REGISTRY:DATASET[@VERSION]:QUALIFICATION [--source ...] \
      [--sizes 320,32,24] [--seed 20261203] [--reserve-ratio 0.25] [--aliases aliases.txt] [--exclude panel.txt] \
      --out artifacts/sealed/<name> [--refreeze]
  python3 scripts/seal_subsets.py check-training --seal artifacts/sealed/<name> --candidates training_ids.txt
  python3 scripts/seal_subsets.py substitute --seal artifacts/sealed/<name> --task <id> --qualification <manifest.json>

A source is a Harbor registry with the dataset entry to draw from and the qualification manifest of that entry. A
task enters the draw only when the registry lists it and the manifest calls it sound. `--exclude` names tasks that
were already looked at (a panel, a diagnosis). `--aliases` holds `alias = canonical` lines for issues known under
more than one name. The directory written holds `seal.json` (the sets, the reserves, each task's environment, and
the hashes of everything read), `audit_<size>.txt` and `registry_<size>.json` for each size, `audit_slice.txt` (the
largest set, for the weakness report's `--audit-slice`) and `protected_ids.txt`.

A second run on the same inputs writes nothing. A run whose inputs, or draw, differ is refused: once a model has
been scored on a seal, moving its tasks breaks every comparison. A reserve takes an audit task's place only when a
qualification manifest says that task no longer passes on the host; every substitution is on record.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import itertools
import json
import math
import random
import sys
import tomllib
from pathlib import Path

SCHEMA = "legoflow.sealed_subsets.v1"
SUMMARY = "Seal the audit's tasks: nested sets drawn from the tasks a qualification found sound."
_SLICE = importlib.util.spec_from_file_location("make_audit_slice", Path(__file__).with_name("make_audit_slice.py"))
assert _SLICE is not None and _SLICE.loader is not None
slice_tools = importlib.util.module_from_spec(_SLICE)
sys.modules.setdefault(_SLICE.name, slice_tools)
_SLICE.loader.exec_module(slice_tools)
stratified_sample = slice_tools.stratified_sample        # the loop's own stratified draw, beside this script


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


def repository_of(name: str) -> str:
    """The repository an issue belongs to: its name without the issue number (`owner__repo-12` → `owner__repo`)."""
    head, _, tail = name.rpartition("-")
    return head if tail.isdigit() else name


def share(total: int, count: int) -> list[int]:
    """One audit size split as evenly as possible over the sources, an odd task going to the earlier ones."""
    base, extra = divmod(total, count)
    return [base + (1 if index < extra else 0) for index in range(count)]


def sizes_of(text: str) -> list[int]:
    try:
        sizes = [int(part) for part in text.split(",")]
    except ValueError:
        raise ValueError(f"sizes are integers, largest first, not {text!r}") from None
    if not sizes or sizes[0] < 1 or any(later >= earlier for earlier, later in itertools.pairwise(sizes)):
        raise ValueError("sizes are positive integers in decreasing order, largest first")
    return sizes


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


def population_of(source: dict, aliases: dict[str, str], excluded: set[str]) -> dict[str, str]:
    """The tasks a source offers the audit, each with its repository: listed in its registry and sound on the host,
    not one already looked at under this or its canonical name, and once only when two names are one issue."""
    population: dict[str, str] = {}
    seen: set[str] = set()
    for task in sorted(source["tasks"]):
        name = str(task)
        canonical = aliases.get(name, name)
        if source["verdicts"].get(name) != "sound" or canonical in excluded or name in excluded or canonical in seen:
            continue
        seen.add(canonical)
        population[name] = repository_of(canonical)
    return population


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
    files = sorted(path for path in (folder / "environment").rglob("*") if path.is_file())
    hashed = hashlib.sha256()
    for path in files:
        hashed.update(path.relative_to(folder).as_posix().encode() + b"\0" + path.read_bytes() + b"\0")
    return f"build:{hashed.hexdigest()[:16]}" if files else "unknown"


def reserves_of(population: dict[str, str], audited: set[str], ratio: float, seed: int) -> dict[str, list[str]]:
    """For each audited repository, the tasks that could take an audit task's place, in the order they would be
    used: a share `ratio` of its seats, at least one."""
    reserves: dict[str, list[str]] = {}
    for repo in sorted({repo for task, repo in population.items() if task in audited}):
        seats = sum(1 for task in audited if population[task] == repo)
        rest = sorted(task for task, home in population.items() if home == repo and task not in audited)
        reserves[repo] = random.Random(f"{seed}|reserve|{repo}").sample(rest, min(max(1, math.ceil(seats * ratio)), len(rest)))
    return reserves


def draw(populations: list[dict[str, str]], sizes: list[int], seed: int, ratio: float,
         names: list[str]) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """The nested audit sets and the reserves. Each size is shared evenly over the sources; a smaller set is drawn
    from the largest, so every set holds the next smaller one."""
    for size in sizes:
        for name, population, seats in zip(names, populations, share(size, len(populations)), strict=True):
            if seats > len(population):
                raise ValueError(f"source {name} can fill {len(population)} of its {seats} tasks of an audit of "
                                 f"{size}: a smaller audit is weaker than planned, so nothing is sealed")
    members = [stratified_sample(population, seats, seed)[0]
               for population, seats in zip(populations, share(sizes[0], len(populations)), strict=True)]
    subsets = {str(sizes[0]): sorted(task for inner in members for task in inner)}
    level = members
    for size in sizes[1:]:
        level = [stratified_sample({task: population[task] for task in inner}, seats, seed * 1000 + size)[0] if seats else []
                 for inner, population, seats in zip(level, populations, share(size, len(populations)), strict=True)]
        subsets[str(size)] = sorted(task for inner in level for task in inner)
    reserves: dict[str, list[str]] = {}
    for population, inner in zip(populations, members, strict=True):
        reserves.update(reserves_of(population, set(inner), ratio, seed))
    return subsets, reserves


def finish(sealed: dict) -> dict:
    """What follows from a seal: the identities training may never touch, the hash of the draw with its inputs
    (which a reserve substitution leaves alone) and the hash of everything (which it changes)."""
    aliases = sealed["aliases"]
    tasks = set(sealed["tasks"])
    canonical = {aliases.get(task, task) for task in tasks} | tasks
    sealed["protected"] = {"ids": sorted(tasks | {alias for alias, issue in aliases.items() if issue in canonical}),
                           "repositories": sorted({repository_of(issue) for issue in canonical})}
    sealed["draw_sha256"] = digest({key: sealed[key] for key in ("inputs", "seed", "sizes", "reserve_ratio", "draw")})
    sealed["seal_sha256"] = digest({key: value for key, value in sealed.items() if key != "seal_sha256"})
    return sealed


def check_training(sealed: dict, candidates: list[str]) -> list[tuple[str, str]]:
    """The candidates a training pool may not take, each with the reason."""
    aliases, protected = sealed["aliases"], set(sealed["protected"]["ids"])
    repositories = set(sealed["protected"]["repositories"])
    refused: list[tuple[str, str]] = []
    for name in candidates:
        canonical = aliases.get(name, name)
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
    repo = repository_of(sealed["aliases"].get(task, task))
    if not sealed["reserves"].get(repo):
        raise Refused(f"no reserve is left in {repo}: the audit would shrink")
    reserve = sealed["reserves"][repo].pop(0)
    for members in sealed["subsets"].values():
        if task in members:
            members[members.index(task)] = reserve
    sealed["withdrawn"].append({"task": task, "replaced_by": reserve, "state": state or "unresolved"})
    return finish(sealed)


def write(out: Path, sealed: dict) -> None:
    """Write a seal; `seal.json`, which names the rest, goes last."""
    out.mkdir(parents=True, exist_ok=True)
    largest = str(max(int(size) for size in sealed["subsets"]))
    for size, members in sealed["subsets"].items():
        (out / f"audit_{size}.txt").write_text("".join(f"{task}\n" for task in members), encoding="utf-8")
        (out / f"registry_{size}.json").write_text(json.dumps([{
            "name": f"{sealed['name']}-{size}", "version": "1.0",
            "description": f"Sealed audit set of {size} tasks ({sealed['seal_sha256'][:12]}).",
            "tasks": [sealed["tasks"][task] for task in members]}], indent=1) + "\n", encoding="utf-8")
    (out / "audit_slice.txt").write_bytes((out / f"audit_{largest}.txt").read_bytes())
    (out / "protected_ids.txt").write_text("".join(f"{task}\n" for task in sealed["protected"]["ids"]), encoding="utf-8")
    (out / "seal.json").write_text(json.dumps(sealed, indent=1, sort_keys=True) + "\n", encoding="utf-8")


def build(args: argparse.Namespace) -> dict:
    sizes, aliases, excluded = sizes_of(args.sizes), read_aliases(args.aliases), read_names(args.exclude)
    sources = [source_of(spec) for spec in args.source]
    names = [f"{source['dataset']}@{source['version']}" for source in sources]
    if len(set(names)) != len(names):
        raise ValueError(f"the sources repeat a dataset: {names}")
    populations = [population_of(source, aliases, excluded) for source in sources]
    subsets, reserves = draw(populations, sizes, args.seed, args.reserve_ratio, names)
    drawn = ({task for members in subsets.values() for task in members}
             | {task for rest in reserves.values() for task in rest})
    picked = [(index, task) for index, source in enumerate(sources) for task in sorted(source["tasks"]) if task in drawn]
    sealed = {
        "schema": SCHEMA, "name": args.name, "seed": args.seed, "sizes": sizes, "reserve_ratio": args.reserve_ratio,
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
                if old.get("draw_sha256") == fresh["draw_sha256"]:
                    print(f"already sealed: {len(fresh['subsets'][str(fresh['sizes'][0])])} audit tasks at {args.out}")
                    return 0
                moved = sorted(key for key in ("sources", "aliases_sha256", "exclude_sha256")
                               if old.get("inputs", {}).get(key) != fresh["inputs"][key])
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
