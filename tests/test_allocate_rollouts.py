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
    assert [(row["assignment"], row["task"], row["kind"]) for row in rows_of(ledger)] == [
        (row["assignment"], row["task"], row["kind"]) for row in a["collectors"]["teacher"] + a["collectors"]["student-S1"]]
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
        for block in blocks.values():                        # a block is two tasks of one repository: a start and a handoff
            assert len(block) <= 2 and len({allocate.repository_of(row["task"]) for row in block}) == 1
            assert len(block) == 1 or {row["kind"] for row in block} == {"fresh", "handoff"}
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
    grown = candidates_at(tmp_path, {"alpha": 8, "beta": 6, "gamma": 6, "delta": 6, "new-a": 2, "new-b": 2, "new-c": 2}, "grown.txt")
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
