#!/usr/bin/env python3
"""The draw behind a seal: which tasks the audit takes, from where, in what order.

`seal_subsets.py` reads the sources, checks the inputs and writes the seal; this holds the part that decides the
members: what repository an issue belongs to, what an alias stands for, how one size is shared over the benchmarks,
which tasks a source offers, the reserves, and the nested draw itself. Other blocks import the first two from here
through `seal_subsets` (the Tracer's `allocate_rollouts.py` and the root's `select_lessons.py`), so the repository of
an issue is named the same way everywhere.
"""

from __future__ import annotations

import importlib.util
import itertools
import math
import random
import re
import sys
from pathlib import Path

_SLICE = importlib.util.spec_from_file_location("make_audit_slice", Path(__file__).with_name("make_audit_slice.py"))
assert _SLICE is not None and _SLICE.loader is not None
slice_tools = importlib.util.module_from_spec(_SLICE)
sys.modules.setdefault(_SLICE.name, slice_tools)
_SLICE.loader.exec_module(slice_tools)
stratified_sample = slice_tools.stratified_sample        # the loop's own stratified draw, beside this script

def repository_of(name: str) -> str:
    """The repository an issue belongs to. `owner__repo-12` gives `owner__repo`. A SWE-bench Pro instance,
    `instance_<owner>__<repo>-<commit>-v<commit>`, gives `owner__repo`: without this every task of that benchmark
    would be a repository of its own, and nothing would be stratified or protected."""
    pro = re.fullmatch(r"instance_(.+?)-[0-9a-f]{40}(?:-v(?:[0-9a-f]{40}|nan))?", name)
    if pro:
        return pro.group(1)
    head, _, tail = name.rpartition("-")
    return head if tail.isdigit() else name
def canonical_of(name: str, aliases: dict[str, str]) -> str:
    """The issue a name stands for, following an alias of an alias; a loop stops where it closes."""
    seen: set[str] = set()
    while name in aliases and name not in seen:
        seen.add(name)
        name = aliases[name]
    return name
def share(total: int, count: int, weights: list[int] | None = None) -> list[int]:
    """One audit size split over the sources: evenly when `weights` is omitted, else by largest remainder."""
    if weights is None:
        base, extra = divmod(total, count)
        return [base + (1 if index < extra else 0) for index in range(count)]
    if len(weights) != count or any(weight <= 0 for weight in weights):
        raise ValueError(f"weights must give {count} positive integers, not {weights!r}")
    weight_sum = sum(weights)
    exact = [total * weight / weight_sum for weight in weights]
    floors = [int(value) for value in exact]
    remainder = total - sum(floors)
    for index in sorted(range(count), key=lambda idx: (-(exact[idx] - floors[idx]), -weights[idx], idx))[:remainder]:
        floors[index] += 1
    return floors


def weights_of(text: str | None, count: int) -> list[int] | None:
    """Parse optional comma-separated positive source weights matching `count`."""
    if text is None:
        return None
    try:
        weights = [int(part.strip()) for part in text.split(",")]
    except ValueError:
        raise ValueError(f"weights must be comma-separated positive integers, not {text!r}") from None
    if len(weights) != count or any(weight <= 0 for weight in weights):
        raise ValueError(f"weights must name {count} positive integers, not {text!r}")
    return weights
def sizes_of(text: str) -> list[int]:
    try:
        sizes = [int(part) for part in text.split(",")]
    except ValueError:
        raise ValueError(f"sizes are integers, largest first, not {text!r}") from None
    if not sizes or sizes[0] < 1 or any(later >= earlier for earlier, later in itertools.pairwise(sizes)):
        raise ValueError("sizes are positive integers in decreasing order, largest first")
    return sizes
def population_of(source: dict, aliases: dict[str, str], excluded: set[str]) -> dict[str, str]:
    """The tasks a source offers the audit, each with its repository: in its registry, sound on the host, not already looked at under either name, once an issue."""
    population: dict[str, str] = {}
    seen: set[str] = set()
    for task in sorted(source["tasks"]):
        name = str(task)
        canonical = canonical_of(name, aliases)
        if source["verdicts"].get(name) != "sound" or canonical in excluded or name in excluded or canonical in seen:
            continue
        seen.add(canonical)
        population[name] = repository_of(canonical)
    return population
def reserves_of(population: dict[str, str], audited: set[str], ratio: float, seed: int) -> dict[str, list[str]]:
    """The tasks that could take an audit task's place in each audited repository, in order: a share `ratio` of its seats, at least one."""
    reserves: dict[str, list[str]] = {}
    for repo in sorted({repo for task, repo in population.items() if task in audited}):
        seats = sum(1 for task in audited if population[task] == repo)
        rest = sorted(task for task, home in population.items() if home == repo and task not in audited)
        reserves[repo] = random.Random(f"{seed}|reserve|{repo}").sample(rest, min(max(1, math.ceil(seats * ratio)), len(rest)))
    return reserves
def draw(populations: list[dict[str, str]], sizes: list[int], seed: int, ratio: float,
         names: list[str], weights: list[int] | None = None) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """The nested audit sets and the reserves. Each size is shared evenly or by `weights` over the sources; a
    smaller set is drawn from the largest, so every set holds the next smaller one."""
    for size in sizes:
        for name, population, seats in zip(names, populations, share(size, len(populations), weights), strict=True):
            if seats > len(population):
                raise ValueError(f"source {name} can fill {len(population)} of its {seats} tasks of an audit of "
                                 f"{size}: a smaller audit is weaker than planned, so nothing is sealed")
    members = [stratified_sample(population, seats, seed)[0]
               for population, seats in zip(populations, share(sizes[0], len(populations), weights), strict=True)]
    subsets = {str(sizes[0]): sorted(task for inner in members for task in inner)}
    level = members
    for size in sizes[1:]:
        level = [stratified_sample({task: population[task] for task in inner}, seats, seed * 1000 + size)[0] if seats else []
                 for inner, population, seats in zip(level, populations, share(size, len(populations), weights), strict=True)]
        subsets[str(size)] = sorted(task for inner in level for task in inner)
    reserves: dict[str, list[str]] = {}
    for population, inner in zip(populations, members, strict=True):
        reserves.update(reserves_of(population, set(inner), ratio, seed))
    return subsets, reserves
