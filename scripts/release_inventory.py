#!/usr/bin/env python3
"""What the released LegoFlow-SWE trajectories hold, and how they join the local tasks.

    python3 scripts/release_inventory.py --release <file.jsonl> [<file.jsonl> ...] [--local-names <task_ids.txt>]
        [--altered <task_ids.txt>] [--protected <task_ids.txt>] [--sample 32] [--seed 20261203] [--out inventory.json]

The public release (`Lego-X/LegoFlow-SWE`) holds one JSONL file a scaffold; a row is one teacher trajectory with its
messages, its tool schemas, its reward and its metadata. Before any of it is used as training data the loop needs to
know what it holds, so the files are streamed, never loaded whole:

- rows and parse failures (bad JSON, a byte that is not UTF-8, or a line that is not an object), rewarded rows
  (reward 1) and any other reward, and a rewarded row that names no issue;
- distinct rewarded issues, rewarded rows that repeat an issue, and issues rewarded in more than one scaffold;
- the join to local tasks by issue name: `exact` (present and not altered), `altered_locally` (its task image was
  repaired here), `missing`;
- rewarded issues an evaluation protects, which can never be trained on;
- the usage the rows record, the programming language of each rewarded row, and a seeded sample a scaffold.

An issue is `eligible` when a rewarded row exists, its task is local and unaltered, and no evaluation protects it.
Eligibility is a join, not a judgement of quality: provenance, replay and windowing come later.

Writes the inventory as JSON (`legoflow.release_inventory.v1`) and prints its headline.
"""

from __future__ import annotations

import argparse
import collections
import json
import random
import sys
from pathlib import Path
from typing import Iterator

SCHEMA = "legoflow.release_inventory.v1"
REWARDED = 1
SUMMARY = "What the released LegoFlow-SWE trajectories hold, and how they join the local tasks."


def read_rows(path: Path) -> Iterator[tuple[int, dict | None]]:
    """Each line of a release file with its number: the row, or None when the line does not parse into an object.
    The file is read as bytes, so one byte that is not UTF-8 is a parse failure and not a run that dies midway
    through gigabytes."""
    with path.open("rb") as handle:
        for number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError:
                row = None
            yield number, row if isinstance(row, dict) else None


def facts_of(row: dict) -> dict:
    """What the inventory keeps of one row."""
    info = row.get("meta_info") or {}
    unique = info.get("unique_info") if isinstance(info, dict) else None
    unique = unique if isinstance(unique, dict) else {}
    score, metadata, usage = unique.get("_score"), unique.get("_instance_metadata"), unique.get("_usage")
    score = score if isinstance(score, dict) else {}
    metadata = metadata if isinstance(metadata, dict) else {}
    usage = usage if isinstance(usage, dict) else {}
    tags = metadata.get("tags") if isinstance(metadata.get("tags"), list) else []
    return {"issue": str(unique.get("_instance_id") or ""), "reward": row.get("reward"),
            "scaffold": str(score.get("scaffold") or "unknown"), "language": str(tags[0]) if tags else "unknown",
            "prompt": usage.get("prompt_tokens"), "completion": usage.get("completion_tokens")}


def inventory(paths: list[Path], local: set[str] | None = None, altered: set[str] | None = None,
              protected: set[str] | None = None, sample: int = 32, seed: int = 20261203) -> dict:
    """The inventory of the given release files (see the module's docstring)."""
    local, altered, protected = local or set(), altered or set(), protected or set()
    files: list[dict] = []
    rewarded_by_scaffold: dict[str, set[str]] = collections.defaultdict(set)
    rows_by_scaffold: collections.Counter = collections.Counter()
    rewarded_rows_by_scaffold: collections.Counter = collections.Counter()
    rewarded_issues: dict[str, list[str]] = collections.defaultdict(list)
    languages: collections.Counter = collections.Counter()
    usage = {"rows_with_usage": 0, "prompt_tokens": 0, "completion_tokens": 0}
    rows = rewarded_rows = 0
    for path in paths:
        counts = {"file": path.name, "lines": 0, "parse_failures": 0, "rewarded": 0, "unrewarded": 0, "other_rewards": 0,
                  "rewarded_without_issue": 0}
        for _, row in read_rows(path):
            counts["lines"] += 1
            if row is None:
                counts["parse_failures"] += 1
                continue
            rows += 1
            facts = facts_of(row)
            rows_by_scaffold[facts["scaffold"]] += 1
            if facts["reward"] == REWARDED:
                counts["rewarded"] += 1
                rewarded_rows += 1
                rewarded_rows_by_scaffold[facts["scaffold"]] += 1
                if facts["issue"]:                 # a rewarded row that names no issue is counted, never joined
                    rewarded_by_scaffold[facts["scaffold"]].add(facts["issue"])
                    rewarded_issues[facts["issue"]].append(facts["scaffold"])
                    languages[facts["language"]] += 1
                else:
                    counts["rewarded_without_issue"] += 1
            elif facts["reward"] == 0:
                counts["unrewarded"] += 1
            else:
                counts["other_rewards"] += 1
            if isinstance(facts["prompt"], int) and isinstance(facts["completion"], int):
                usage["rows_with_usage"] += 1
                usage["prompt_tokens"] += facts["prompt"]
                usage["completion_tokens"] += facts["completion"]
        files.append(counts)
    issues = set(rewarded_issues)
    join = {"local_tasks": len(local), "exact": 0, "altered_locally": 0, "missing": 0}
    eligible: list[str] = []
    for issue in sorted(issues):
        if issue not in local:
            join["missing"] += 1
        elif issue in altered:
            join["altered_locally"] += 1
        else:
            join["exact"] += 1
            if issue not in protected:
                eligible.append(issue)
    chooser = random.Random(seed)
    drawn = {scaffold: sorted(chooser.sample(sorted(members), min(sample, len(members))))
             for scaffold, members in sorted(rewarded_by_scaffold.items())}
    return {
        "schema": SCHEMA, "files": files, "rows": rows,
        "parse_failures": sum(f["parse_failures"] for f in files), "rewarded_rows": rewarded_rows,
        "rewarded_without_issue": sum(f["rewarded_without_issue"] for f in files),
        "unique_rewarded_issues": len(issues), "duplicate_rewarded_rows": rewarded_rows - len(issues),
        "by_scaffold": {scaffold: {"rows": rows_by_scaffold[scaffold], "rewarded": rewarded_rows_by_scaffold[scaffold]}
                        for scaffold in sorted(rows_by_scaffold)},
        "cross_scaffold_rewarded_issues": sorted(i for i, where in rewarded_issues.items() if len(set(where)) > 1),
        "join": join, "protected_rewarded_issues": sorted(issues & protected), "usage": usage,
        "languages": dict(languages.most_common()), "eligible_issues": eligible, "sample": drawn,
    }


def names_of(path: Path) -> set[str]:
    """The task names in a text file, one a line; `#` starts a comment."""
    return {line.split("#", 1)[0].strip() for line in path.read_text(encoding="utf-8").splitlines()} - {""}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=SUMMARY)
    parser.add_argument("--release", type=Path, nargs="+", required=True, help="release JSONL files")
    parser.add_argument("--local-names", type=Path, help="task names on this host, one a line (e.g. a verifiable_tasks.txt)")
    parser.add_argument("--altered", type=Path, help="task names whose image was changed locally, one a line")
    parser.add_argument("--protected", type=Path, help="task names an evaluation uses, one a line; never trained on")
    parser.add_argument("--sample", type=int, default=32, help="rewarded issues drawn a scaffold")
    parser.add_argument("--seed", type=int, default=20261203)
    parser.add_argument("--out", type=Path, help="where the inventory is written as JSON")
    args = parser.parse_args(argv)
    for path in [*args.release, *(path for path in (args.local_names, args.altered, args.protected) if path)]:
        if not path.is_file():
            print(f"ERROR: no file at {path}", file=sys.stderr)
            return 2
    if args.out and not args.out.parent.is_dir():
        print(f"ERROR: no directory for {args.out}", file=sys.stderr)
        return 2
    found = inventory(args.release, names_of(args.local_names) if args.local_names else None,
                      names_of(args.altered) if args.altered else None, names_of(args.protected) if args.protected else None,
                      args.sample, args.seed)
    if args.out:
        try:
            args.out.write_text(json.dumps(found, indent=1) + "\n", encoding="utf-8")
        except OSError as failure:
            print(f"ERROR: cannot write {args.out}: {failure}", file=sys.stderr)
            return 2
    join = found["join"]
    print(f"{len(found['files'])} files, {found['rows']} rows ({found['parse_failures']} did not parse), "
          f"{found['rewarded_rows']} rewarded on {found['unique_rewarded_issues']} issues "
          f"({found['rewarded_without_issue']} name no issue); join to {join['local_tasks']} "
          f"local tasks: {join['exact']} exact, {join['altered_locally']} altered locally, {join['missing']} missing; "
          f"{len(found['protected_rewarded_issues'])} protected; {len(found['eligible_issues'])} eligible")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
