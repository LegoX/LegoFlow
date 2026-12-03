"""scripts/probe_summary.py and scripts/paired_audit.py: the day-one numbers and the audit's paired verdict.

Day one decides the design from three numbers. Two are computed here. The probe summary says how many of a set of
training-side issues a small model made a real edit on within its few calls, which decides whether the student can
collect its own experience or needs the teacher's continuations first. The paired audit compares two checkpoints on
the same sealed tasks assignment by assignment: who solved what, at what cost, with an interval that respects that
tasks from one repository are not independent drawings.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


probe, audit = load("probe_summary"), load("paired_audit")


def probe_record(task: str, calls: int, edit_at: int | None) -> dict:
    events = [{"call": call, "attempted": True, "parsed": True, "executed": True, "legal_edit": call == edit_at,
               "usage": {"prompt_tokens": 100, "completion_tokens": 10}} for call in range(1, calls + 1)]
    return {"task": task, "events": events, "first_legal_edit": edit_at, "error": None}


def job_at(root: Path, records: list[dict]) -> Path:
    for index, record in enumerate(records):
        folder = root / "job" / f"{record['task'][:32]}__A{index}"
        (folder / "agent").mkdir(parents=True)
        (folder / "agent" / "probe.json").write_text(json.dumps(record))
    return root / "job"


def test_the_probe_summary_counts_edits_calls_and_accepted_calls_and_names_the_decision() -> None:
    records = [probe_record(f"o__a-{n}", 3, 2 if n <= 8 else None) for n in range(1, 10)]
    lost = probe_record("o__b-1", 0, None)
    lost["error"] = "the model could not be reached: ConnectionRefusedError"
    records = [*records, lost, dict(records[0])]                                  # the first task once more: Harbor ran it twice
    job = job_at(_tmp("a"), records)
    summary = probe.summarize(job, of=10)
    assert (summary["tasks"], summary["legal_edits"], summary["fraction"]) == (10, 8, 0.8)     # ten issues, a task counted once
    assert summary["decision"] == "both student sources" and summary["decided"]     # eight of ten or more: half
    assert summary["attempts"] == 27 and summary["parsed"] == 27
    assert summary["mean_calls_to_edit"] == 2.0 and summary["unreached"] == 1
    assert [row["task"] for row in summary["per_task"] if row["legal_edit"]][:2] == ["o__a-1", "o__a-2"]
    thin = probe.summarize(job_at(_tmp("thin"), [probe_record(f"o__c-{n}", 2, 2 if n <= 3 else None) for n in range(16)]))
    assert thin["decision"] == "handoffs first, repeat after the bootstrap"     # one to seven of sixteen
    none = probe.summarize(job_at(_tmp("none"), [probe_record(f"o__d-{n}", 6, None) for n in range(16)]))
    assert none["decision"].startswith("diagnose") and none["fraction"] == 0.0
    refused = [dict(probe_record(f"o__e-{n}", 6, None), events=[
        {"call": 1, "attempted": True, "parsed": False, "executed": False, "legal_edit": False}]) for n in range(16)]
    summary = probe.summarize(job_at(_tmp("refused"), refused))
    assert summary["accepted_over_attempted"] == 0.0 and summary["unreached"] == 0     # a parser problem, not a coding one


def test_no_decision_is_made_on_a_probe_job_that_did_not_record_every_issue(tmp_path: Path) -> None:
    """Eight edits look like a pass; with six of the sixteen issues never recorded they are eight of ten, of a job
    that may have died. The decision waits, and the command exits with 3 so that no gate reads it as passed."""
    records = [probe_record(f"o__a-{n}", 3, 2) for n in range(1, 9)] + [probe_record(f"o__b-{n}", 6, None) for n in range(2)]
    job = job_at(tmp_path, records)
    summary = probe.summarize(job)
    assert (summary["tasks"], summary["legal_edits"]) == (10, 8) and summary["decided"] is False
    assert summary["decision"] == "undecided: 10 of 16 probes were recorded; finish the probe job first"
    out = tmp_path / "probe.json"
    assert probe.main(["--job", str(job), "--out", str(out)]) == 3 and json.loads(out.read_text())["decided"] is False
    assert probe.main(["--job", str(job), "--of", "10", "--out", str(out)]) == 0            # what was meant was ten: decided


def _tmp(name: str = "a") -> Path:
    import tempfile
    return Path(tempfile.mkdtemp(prefix=f"legoflow-day-one-{name}-"))


def row(task: str, solved: bool, turns: int, prompt: int, completion: int) -> dict:
    return {"task": task, "solved": solved, "turns": turns, "input_tokens": prompt, "output_tokens": completion}


def report(rows: list[dict]) -> dict:
    return {"schema": "legoflow.efficiency.v1", "rows": rows}


BASE = [row(f"o__r{index % 4}-{index}", index % 5 == 0, 10, 1000, 100) for index in range(16)]


def candidate(take: list[int], lose: list[int]) -> list[dict]:
    return [{**entry, "solved": (index in take or (entry["solved"] and index not in lose)), "turns": 8 if index in take else entry["turns"]}
            for index, entry in enumerate(BASE)]


def test_a_candidate_compared_with_the_baseline_on_the_same_tasks_task_by_task() -> None:
    verdict = audit.compare(report(candidate([1, 6, 11], [0])), report(BASE), runs=400, seed=3)
    assert (verdict["tasks"], verdict["wins"], verdict["losses"], verdict["both"], verdict["neither"]) == (16, 3, 1, 3, 9)
    assert verdict["pass_at_1"] == {"candidate": 6 / 16, "baseline": 4 / 16} and verdict["difference"] == 0.125
    assert verdict["success"] == "inconclusive" and verdict["won_tasks"] == ["o__r1-1", "o__r2-6", "o__r3-11"]
    better = audit.compare(report(candidate([1, 6, 11, 2, 7, 12, 3, 8], [])), report(BASE), runs=400, seed=3)
    assert (better["wins"], better["losses"]) == (8, 0) and better["success"] == "positive"
    assert 0 < better["interval"][0] <= better["interval"][1] <= 0.75            # whole repositories are drawn together
    assert better["interval"] == audit.compare(report(candidate([1, 6, 11, 2, 7, 12, 3, 8], [])), report(BASE), runs=400, seed=3)["interval"]
    assert better["cost"]["candidate"]["solve"]["input_tokens"] == pytest.approx(1000 * 16 / 12)   # all assignments' cost
    assert better["ratio"]["assignment"]["turns"] == pytest.approx(9 / 10)
    assert better["cost"]["baseline"]["solve"]["turns"] == pytest.approx(40.0)                  # everything over four solves
    assert better["ratio"]["solve"]["input_tokens"] == pytest.approx(1 / 3)                    # three times the solves, the same spend
    assert better["on_tasks_both_solved"]["candidate"]["turns"] == 10.0          # the four tasks both solved: as before
    assert better["on_tasks_both_solved"]["baseline"]["turns"] == 10.0
    same = audit.compare(report(BASE), report(BASE), runs=100, seed=1)
    assert same["difference"] == 0.0 and same["interval"] == [0.0, 0.0] and same["success"] == "inconclusive"
    knowledge = audit.retention([10.0] * 512, [10.0] * 512, runs=200, seed=1)
    assert knowledge["lower_bound"] == 0.0 and knowledge["retained"] is True
    slipped = audit.retention([9.0] * 512, [10.0] * 512, runs=200, seed=1)
    assert slipped["change"] == pytest.approx(-1.0) and slipped["retained"] is True       # a point is within the floor
    lost = audit.retention([6.0] * 512, [10.0] * 512, runs=200, seed=1)
    assert lost["retained"] is False and lost["change"] == pytest.approx(-4.0)


def test_a_task_held_twice_too_few_resamplings_and_other_tasks_are_refused() -> None:
    with pytest.raises(ValueError, match="same tasks"):
        audit.compare(report(BASE[:10]), report(BASE), runs=100, seed=1)
    with pytest.raises(ValueError, match="more than once"):
        audit.compare(report([*BASE, BASE[3]]), report(BASE), runs=100, seed=1)
    for runs in (0, 99):
        with pytest.raises(ValueError, match="at least 100"):
            audit.compare(report(BASE), report(BASE), runs=runs, seed=1)
        with pytest.raises(ValueError, match="at least 100"):
            audit.retention([1.0, 2.0], [1.0, 2.0], runs=runs, seed=1)
    with pytest.raises(ValueError, match="same items"):
        audit.retention([1.0], [1.0, 2.0], runs=100, seed=1)
    assert audit.wilson(8, 16) == pytest.approx((0.2799, 0.7201), abs=1e-4)      # the Wilson interval of eight of sixteen
    assert audit.wilson(0, 0) == (0.0, 0.0) and audit.wilson(16, 16)[0] > 0.80


def test_forty_losses_in_one_large_repository_are_not_outvoted_by_three_small_ones() -> None:
    """Repositories are drawn in proportion to how many audit tasks they hold. Drawn with equal chances, the large
    one would be left out of a third of the drawings and the verdict would be inconclusive."""
    baseline = [row(f"o__big-{n}", True, 10, 1000, 100) for n in range(40)]
    baseline += [row(f"o__s{n}-1", False, 10, 1000, 100) for n in range(3)]
    candidate = [{**entry, "solved": not entry["solved"]} for entry in baseline]
    verdict = audit.compare(report(candidate), report(baseline), runs=400, seed=3)
    assert (verdict["wins"], verdict["losses"], verdict["repositories"]) == (3, 40, 4)
    assert verdict["success"] == "negative" and verdict["interval"][1] < 0 and verdict["difference"] == pytest.approx(-37 / 43)
