"""blocks/tracer/scripts/allocate_rollouts.py: which tasks each collector works on, bought once and on record.

A round of rollouts spends model calls on tasks. The allocator draws, for each collector, tasks from the qualified
training candidates that the sealed audit lets it use, marks half of each matched pair as a fresh start and half as
a handoff from a student's state, gives every assignment an id that the inputs alone decide, and writes each one to
a ledger where it stays pending, done or failed with its cost. A second allocation never buys a task twice.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "blocks" / "tracer" / "scripts" / "allocate_rollouts.py"
spec = importlib.util.spec_from_file_location("allocate_rollouts", SCRIPT)
assert spec is not None and spec.loader is not None
allocate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(allocate)


def seal_at(tmp_path: Path, protected: list[str], aliases: dict[str, str] | None = None) -> Path:
    """A seal directory as seal_subsets.py writes it: the protected identities and their repositories."""
    folder = tmp_path / "seal"
    folder.mkdir(exist_ok=True)
    data = {"schema": "legoflow.sealed_subsets.v1", "aliases": aliases or {},
            "protected": {"ids": sorted(set(protected) | set((aliases or {}).keys())),
                          "repositories": sorted({allocate.repository_of(task) for task in protected})}}
    data["seal_sha256"] = allocate.seal_tools.digest(data)                 # a seal a reader can check
    (folder / "seal.json").write_text(json.dumps(data))
    return folder


def candidates_at(tmp_path: Path, repos: dict[str, int], name: str = "candidates.txt") -> Path:
    path = tmp_path / name
    path.write_text("".join(f"o__{repo}-{n}\n" for repo, count in repos.items() for n in range(1, count + 1)))
    return path


def base(tmp_path: Path, *more: str) -> list[str]:
    return ["allocate", "--candidates", str(candidates_at(tmp_path, {"alpha": 8, "beta": 6, "gamma": 6, "delta": 6})),
            "--seal", str(seal_at(tmp_path, ["o__alpha-1"], {"o__alpha-1-alt": "o__alpha-1"})), "--seed", "7",
            "--collectors", "teacher,student-S1", "--tasks", "8", "--ledger", str(tmp_path / "ledger.jsonl"), *more]


def rows_of(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def test_two_allocations_with_the_same_inputs_are_the_same_and_never_touch_the_audit(tmp_path: Path) -> None:
    first, second = tmp_path / "a.json", tmp_path / "b.json"
    ledger = tmp_path / "ledger.jsonl"
    assert allocate.main(base(tmp_path, "--out", str(first))) == 0
    assert allocate.main(base(tmp_path, "--out", str(second), "--ledger", str(tmp_path / "other.jsonl"))) == 0
    a, b = (json.loads(path.read_text()) for path in (first, second))
    assert [(row["assignment"], row["task"], row["kind"]) for row in rows_of(ledger)] == [          # by collector name
        (row["assignment"], row["task"], row["kind"]) for name in sorted(a["collectors"]) for row in a["collectors"][name]]
    assert {row["assignment"]: row["task"] for row in a["collectors"]["teacher"]} == {row["assignment"]: row["task"] for row in b["collectors"]["teacher"]}
    tasks = {row["task"] for row in rows_of(ledger)}
    assert "o__alpha-1-alt" not in tasks and not any(task.startswith("o__alpha-") for task in tasks)
    assert a["refused"] == 8 and a["eligible"] == 18                    # the audit task and its repository's other seven
    for rows in a["collectors"].values():
        assert len(rows) == 8 and len({row["task"] for row in rows}) == 8
        blocks: dict[int, list[dict]] = {}
        for row in rows:
            blocks.setdefault(row["block"], []).append(row)
        assert sum(len(block) for block in blocks.values()) == 8
        assert sum(1 for row in rows if row["kind"] == "handoff") == 4    # four pairs: four fresh starts, four handoffs
        for block in blocks.values():                        # a block is two tasks of one repository: a start and a handoff
            assert len(block) == 2 and len({allocate.repository_of(row["task"]) for row in block}) == 1
            assert {row["kind"] for row in block} == {"fresh", "handoff"}
        assert len({row["assignment"] for row in rows}) == 8 and all(len(row["assignment"]) == 12 for row in rows)
    swapped = tmp_path / "swapped.json"
    assert allocate.main([*base(tmp_path, "--out", str(swapped), "--ledger", str(tmp_path / "swapped.jsonl"),
                                "--collectors", "student-S1,teacher")]) == 0
    assert json.loads(swapped.read_text())["collectors"] == b["collectors"]        # the order of the collectors changes nothing
    assert all(row["state"] == "pending" and row["round"] == 1 for row in rows_of(ledger))


def test_a_later_allocation_buys_new_tasks_and_a_failed_one_is_bought_again_only_once(tmp_path: Path) -> None:
    ledger, out = tmp_path / "ledger.jsonl", tmp_path / "a.json"
    assert allocate.main(base(tmp_path, "--out", str(out))) == 0
    first = rows_of(ledger)
    assert allocate.main(["record", "--ledger", str(ledger), "--assignment", first[0]["assignment"], "--state", "failed",
                          "--cost", "prompt_tokens=1200", "--cost", "seconds=90"]) == 0
    assert allocate.main(["record", "--ledger", str(ledger), "--assignment", first[1]["assignment"], "--state", "done"]) == 0
    failed_task = first[0]["task"]
    assert not {row["task"] for row in first if row["collector"] == "teacher"} & {row["task"] for row in first if row["collector"] == "student-S1"}
    grown = candidates_at(tmp_path, {"alpha": 8, "beta": 6, "gamma": 6, "delta": 6,
                                     **{f"new-{letter}": 2 for letter in "abcdefg"}}, "grown.txt")   # seven repositories more
    assert allocate.main(base(tmp_path, "--candidates", str(grown), "--out", str(out))) == 0   # the pool grew: new repositories
    later = [row for row in rows_of(ledger) if row["round"] == 2]
    bought = {(row["collector"], row["task"]) for row in first}
    assert len(later) == 16 and not bought & {(row["collector"], row["task"]) for row in later}
    assert sum(1 for row in later if row["exploration"]) == 4                   # a quarter from repositories not yet worked on
    for _ in range(2):                                                          # a retry of what failed: once
        assert allocate.main(base(tmp_path, "--out", str(out), "--retry-failed")) == 0
    again = [row for row in rows_of(ledger) if row["round"] == 3]
    assert [(row["collector"], row["task"]) for row in again] == [(first[0]["collector"], failed_task)]
    assert all(row["round"] != 3 for row in rows_of(ledger) if row["task"] != failed_task)
    states = [row for row in rows_of(ledger) if row["assignment"] == first[0]["assignment"]]
    assert (states[0]["state"], states[0]["cost"]) == ("failed", {"prompt_tokens": 1200.0, "seconds": 90.0})   # its cost stays
    assert len({(row["collector"], row["task"]) for row in rows_of(ledger) if row["state"] in ("pending", "done")}) == \
        len([row for row in rows_of(ledger) if row["state"] in ("pending", "done")])


def test_an_unknown_assignment_or_a_short_pool_is_refused(tmp_path: Path, capsys) -> None:
    ledger = tmp_path / "ledger.jsonl"
    assert allocate.main(["record", "--ledger", str(ledger), "--assignment", "nope", "--state", "done"]) == 2
    assert allocate.main(base(tmp_path, "--out", str(tmp_path / "a.json"), "--tasks", "30")) == 2
    assert "ERROR" in capsys.readouterr().err and not ledger.exists()


def test_a_retry_keeps_the_condition_a_cut_ledger_is_refused_and_ceilings_hold(tmp_path: Path, capsys) -> None:
    ledger, out = tmp_path / "ledger.jsonl", tmp_path / "a.json"
    assert allocate.main([*base(tmp_path, "--out", str(out)), "--collectors", "teacher", "--max-total", "8"]) == 0
    first = rows_of(ledger)
    handoff = next(row for row in first if row["kind"] == "handoff")
    assert allocate.main([*base(tmp_path, "--out", str(out)), "--collectors", "teacher", "--retry-failed"]) == 0   # nothing failed
    assert "nothing to retry" in capsys.readouterr().out and len(rows_of(ledger)) == 8
    assert allocate.main(["record", "--ledger", str(ledger), "--assignment", handoff["assignment"], "--state", "failed"]) == 0
    assert allocate.main([*base(tmp_path, "--out", str(out)), "--collectors", "teacher", "--retry-failed", "--max-total", "8"]) == 2
    assert len(rows_of(ledger)) == 8                                                 # the ceiling: nothing bought
    assert allocate.main([*base(tmp_path, "--out", str(out)), "--collectors", "teacher", "--retry-failed"]) == 0
    (again,) = [row for row in rows_of(ledger) if row["round"] == 2]
    assert (again["task"], again["kind"]) == (handoff["task"], "handoff")            # the condition it failed under
    assert again["assignment"] != handoff["assignment"]                              # and a new purchase of it
    assert allocate.main([*base(tmp_path, "--out", str(out)), "--collectors", "teacher,teacher"]) == 2
    assert allocate.main([*base(tmp_path, "--out", str(out)), "--collectors", "teacher", "--retry-failed"]) == 0
    assert len(rows_of(ledger)) == 9
    with ledger.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(rows_of(ledger)[0])[:40])                            # a line cut by a crash
    assert allocate.main([*base(tmp_path, "--out", str(out)), "--collectors", "teacher"]) == 2
    assert "no purchase" in capsys.readouterr().err and len(ledger.read_text().splitlines()) == 10   # the 9 and the cut one


def test_a_draw_takes_whole_pairs_so_that_every_collector_gets_handoffs_and_one_task_left_over_is_a_fresh_start() -> None:
    """A pool of one task a repository gives no handoff at all; pairs do. A repository with an odd number of tasks
    leaves one alone, and a draw that is odd itself takes it as a fresh start."""
    pairs, singles = allocate.units({"o__a-1": "o__a", "o__a-2": "o__a", "o__a-3": "o__a", "o__b-1": "o__b", "o__b-2": "o__b"})
    assert pairs == {"o__a#0": ("o__a-1", "o__a-2"), "o__b#0": ("o__b-1", "o__b-2")} and singles == {"o__a-3": "o__a"}
    drawn = allocate.draw({"o__a-1": "o__a", "o__a-2": "o__a", "o__a-3": "o__a", "o__b-1": "o__b", "o__b-2": "o__b"}, 3, set(), 0.25, 7, 1)
    assert len(drawn) == 3 and not any(explore for _, explore in drawn)            # the first round explores nothing
    kinds = allocate.pair_kinds(drawn, 7)
    blocks: dict[int, list[dict]] = {}
    for row in kinds:
        blocks.setdefault(row["block"], []).append(row)
    assert all(len(block) == 2 and {row["kind"] for row in block} == {"fresh", "handoff"} for block in blocks.values() if len(block) == 2)
    assert sum(1 for row in kinds if row["kind"] == "handoff") == 1 and any(row["kind"] == "fresh" and row["exploration"] is False for row in kinds)
    later = allocate.draw({"o__a-1": "o__a", "o__a-2": "o__a", "o__c-1": "o__c", "o__c-2": "o__c", "o__c-3": "o__c"}, 4, {"o__a"}, 0.5, 7, 2)
    assert sum(1 for _, explore in later if explore) == 2 and {task for task, explore in later if explore} <= {"o__c-1", "o__c-2", "o__c-3"}
    thin = allocate.draw({"o__a-1": "o__a", "o__a-2": "o__a"}, 1, set(), 0.25, 7, 1)
    assert len(thin) == 1


def test_scarce_pairs_top_up_from_singles_and_share_handoffs_evenly_across_collectors(tmp_path: Path) -> None:
    """When fewer than 2 * (count // 2) pairs remain across two collectors, scarce pairs are shared evenly and
    remaining slots top up from single-task repos without raising an out-of-population error."""
    repos = {"alpha": 2, "prior": 1, **{f"pair{i:02d}": 2 for i in range(40)}, **{f"single{i:02d}": 1 for i in range(27)}}
    ledger = tmp_path / "ledger.jsonl"
    ledger.write_text(json.dumps({"assignment": "boot00000001", "collector": "teacher", "round": 1, "state": "done", "task": "o__prior-1", "kind": "fresh"}) + "\n")
    out = tmp_path / "round2.json"
    rc = allocate.main([
        "allocate", "--candidates", str(candidates_at(tmp_path, repos)), "--seal", str(seal_at(tmp_path, ["o__alpha-1"])),
        "--seed", "20261203", "--collectors", "student-S0,student-S1", "--tasks", "48", "--name", "round2",
        "--ledger", str(ledger), "--out", str(out),
    ])
    assert rc == 0
    plan = json.loads(out.read_text())["collectors"]
    s0 = plan["student-S0"]
    s1 = plan["student-S1"]
    assert len(s0) == 48 and len(s1) == 48
    s0_tasks = {row["task"] for row in s0}
    s1_tasks = {row["task"] for row in s1}
    assert len(s0_tasks) == 48 and len(s1_tasks) == 48 and not (s0_tasks & s1_tasks)
    assert sum(1 for row in s0 if row["kind"] == "handoff") == 20
    assert sum(1 for row in s1 if row["kind"] == "handoff") == 20
    assert sum(1 for row in s0 if row["kind"] == "fresh") == 28
    assert sum(1 for row in s1 if row["kind"] == "fresh") == 28
