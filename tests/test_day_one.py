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
    summary = probe.summarize(job, of=9)
    assert (summary["tasks"], summary["reached"], summary["legal_edits"]) == (10, 9, 8)       # ten records, a task counted once
    assert summary["fraction"] == pytest.approx(8 / 9) and summary["unreached"] == 1           # the share is over those that reached the model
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
    assert summary["decision"] == "undecided: the model was reached on 10 of 16 probes; finish the probe job first"
    assert summary["reached"] == 10 and summary["tasks"] == 10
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
    assert better["cost"]["candidate"]["solve"]["input_tokens"] == pytest.approx(1000 * 16 / 12)   # all assignments' cost
    assert better["ratio"]["assignment"]["turns"] == pytest.approx(9 / 10)
    assert better["cost"]["baseline"]["solve"]["turns"] == pytest.approx(40.0)                  # everything over four solves
    assert better["ratio"]["solve"]["input_tokens"] == pytest.approx(1 / 3)                    # three times the solves, the same spend
    assert better["on_tasks_both_solved"]["candidate"]["turns"] == 10.0          # the four tasks both solved: as before
    assert better["on_tasks_both_solved"]["baseline"]["turns"] == 10.0
    same = audit.compare(report(BASE), report(BASE), runs=100, seed=1)
    assert same["difference"] == 0.0 and same["interval"] == [0.0, 0.0] and same["success"] == "inconclusive"


def test_four_repositories_cannot_settle_forty_losses_however_large_they_look() -> None:
    """A repository is the unit that is independent. Forty losses in one repository against three wins in three
    others are four units, and a draw of four repositories sometimes holds the large one not at all."""
    baseline = [row(f"o__big-{n}", True, 10, 1000, 100) for n in range(40)]
    baseline += [row(f"o__s{n}-1", False, 10, 1000, 100) for n in range(3)]
    candidate = [{**entry, "solved": not entry["solved"]} for entry in baseline]
    verdict = audit.compare(report(candidate), report(baseline), runs=400, seed=3)
    assert (verdict["wins"], verdict["losses"], verdict["repositories"]) == (3, 40, 4)
    assert verdict["difference"] == pytest.approx(-37 / 43) and verdict["success"] == "inconclusive"
    spread = [row(f"o__l{n // 3}-{n}", True, 10, 1000, 100) for n in range(39)] + [row(f"o__w{n}-1", False, 10, 1000, 100) for n in range(3)]
    verdict = audit.compare(report([{**entry, "solved": not entry["solved"]} for entry in spread]), report(spread), runs=400, seed=3)
    assert (verdict["wins"], verdict["losses"], verdict["repositories"]) == (3, 39, 16)
    assert verdict["success"] == "negative" and verdict["interval"][1] < 0                # the same losses over sixteen units


def test_a_task_held_twice_too_few_resamplings_and_other_tasks_are_refused() -> None:
    with pytest.raises(ValueError, match="same tasks"):
        audit.compare(report(BASE[:10]), report(BASE), runs=100, seed=1)
    with pytest.raises(ValueError, match="more than once"):
        audit.compare(report([*BASE, BASE[3]]), report(BASE), runs=100, seed=1)
    for runs in (0, 99):
        with pytest.raises(ValueError, match="at least 100"):
            audit.compare(report(BASE), report(BASE), runs=runs, seed=1)
        with pytest.raises(ValueError, match="at least 100"):
            audit.retention([1.0, 0.0], [1.0, 1.0], runs=runs, seed=1)
    with pytest.raises(ValueError, match="same items"):
        audit.retention([1.0], [1.0, 0.0], runs=100, seed=1)
    assert audit.wilson(8, 16) == pytest.approx((0.2799, 0.7201), abs=1e-4)      # the Wilson interval of eight of sixteen
    assert audit.wilson(0, 0) == (0.0, 0.0) and audit.wilson(16, 16)[0] > 0.80


def test_a_verdict_waits_until_every_sealed_task_is_measured_in_both_reports(tmp_path: Path) -> None:
    """Two reports short of the same tasks agree with each other and are not the audit; a task whose environment
    failed is not a solve and not a failure of the model either."""
    sealed = tmp_path / "audit_24.txt"
    sealed.write_text("# the nested audit\n" + "".join(f"{entry['task']}\n" for entry in BASE))
    assert audit.compare(report(BASE), report(BASE), runs=100, seed=1, audit=[entry["task"] for entry in BASE])["tasks"] == 16
    with pytest.raises(ValueError, match="6 of its 16 tasks are missing"):
        audit.compare(report(BASE[:10]), report(BASE[:10]), runs=100, seed=1, audit=[entry["task"] for entry in BASE])
    broken = [{**entry, "state": "infra"} if entry["task"] == "o__r1-5" else entry for entry in BASE]
    with pytest.raises(ValueError, match="1 tasks were not measured in both reports.*o__r1-5"):
        audit.compare(report(broken), report(BASE), runs=100, seed=1)
    everything = audit.compare(report(candidate([1, 6, 11, 2, 7, 12, 3, 8], [])), report(BASE), runs=400, seed=3)
    (verdict, knowledge) = (tmp_path / "verdict.json", tmp_path / "knowledge.json")
    verdict.write_text(json.dumps(everything))
    knowledge.write_text(json.dumps(audit.retention([1.0] * 512, [1.0] * 512, runs=200, seed=1)))
    assert audit.main(["--accept", str(verdict), "--accept-knowledge", str(knowledge)]) == 1     # the costs are not down by a third
    cheaper = {**everything, "ratio": {"solve": {"turns": 0.75, "input_tokens": 0.69, "output_tokens": 0.7},
                                      "assignment": {"turns": 0.8, "input_tokens": 0.9, "output_tokens": 0.85}}}
    verdict.write_text(json.dumps(cheaper))
    assert audit.main(["--accept", str(verdict), "--accept-knowledge", str(knowledge)]) == 0
    assert audit.accept(cheaper, {"retained": False})["accepted"] is False
    assert audit.accept({**cheaper, "success": "inconclusive"}, {"retained": True})["checks"]["pass_at_1"] is False
    assert audit.accept({**cheaper, "ratio": {"solve": {"turns": 0.9}, "assignment": {}}}, {"retained": True})["checks"]["turns_per_solve"] is False
    assert audit.main(["--candidate", str(verdict), "--baseline", str(verdict)]) == 2               # not efficiency reports


def test_knowledge_is_read_in_points_paired_by_item_and_an_unasked_item_is_not_a_wrong_one() -> None:
    """The probe writes 1, 0 or null an item. A model wrong on every item where the original was right on every item
    has lost a hundred points, and a floor of three points must refuse it."""
    same = audit.retention([1.0] * 512, [1.0] * 512, runs=200, seed=1)
    assert same["change"] == 0.0 and same["lower_bound"] == 0.0 and same["retained"] is True
    everything_lost = audit.retention([0.0] * 512, [1.0] * 512, runs=200, seed=1)
    assert everything_lost["change"] == -100.0 and everything_lost["retained"] is False
    slipped = audit.retention([0.0] * 5 + [1.0] * 507, [1.0] * 512, runs=200, seed=1)
    assert slipped["change"] == pytest.approx(-100 * 5 / 512) and slipped["retained"] is True
    lost = audit.retention([0.0] * 21 + [1.0] * 491, [1.0] * 512, runs=200, seed=1)
    assert lost["change"] == pytest.approx(-100 * 21 / 512) and lost["retained"] is False
    unasked = audit.retention([None] * 4 + [0.0] * 20 + [1.0] * 488, [1.0] * 512, runs=200, seed=1)
    assert unasked["unavailable"] == {"candidate": 4, "baseline": 0} and unasked["paired"] == 508 and unasked["retained"] is False
    with pytest.raises(ValueError, match="could not be asked too many items"):
        audit.retention([None] * 30 + [1.0] * 482, [1.0] * 512, runs=200, seed=1)
    items = [{"id": f"mmlu/a/{n}", "correct": True, "unavailable": False} for n in range(20)]
    moved = lambda answers, order: {"answers": [answers[index] for index in order]}      # noqa: E731
    worse = [dict(item, correct=index >= 3) for index, item in enumerate(items)]
    assert audit.retention(moved(worse, range(20)), moved(items, reversed(range(20))))["change"] == -15.0   # paired by id
    with pytest.raises(ValueError, match="same items"):
        audit.retention(moved(worse, range(20)), moved(items[:-1], range(19)))
    with pytest.raises(ValueError, match="knowledge answers"):
        audit.retention({"accuracy": 0.5}, [1.0, 0.0], runs=100, seed=1)


def test_paired_audit_distinguishes_positive_gain_from_ten_pp_target_and_comparator(tmp_path: Path, capsys) -> None:
    # +0.50 over 4 balanced repos has interval[0] > 0 AND interval[0] >= 0.10.
    strong = audit.compare(report(candidate([1, 6, 11, 2, 7, 12, 3, 8], [])), report(BASE), runs=400, seed=3,
                           comparator="S1 vs Old-SFT")
    assert strong["positive_gain"] is True
    assert strong["target_gain"] == pytest.approx(0.10)
    assert strong["met_target"] is True
    assert strong["comparator"] == "S1 vs Old-SFT"

    # Small positive gain across 16 repos: lower bound = +1/16 = +6.25 pp (> 0, yet < +10 pp target).
    const_base = [row(f"o__g{r}-{t}", False, 10, 1000, 100) for r in range(16) for t in range(16)]
    const_cand = [{**entry, "solved": entry["task"].endswith("-0")} for entry in const_base]
    mild = audit.compare(report(const_cand), report(const_base), runs=200, seed=3)
    assert mild["success"] == "positive" and mild["positive_gain"] is True
    assert mild["interval"] == [pytest.approx(1 / 16), pytest.approx(1 / 16)]
    assert mild["met_target"] is False

    cand_p, base_p, out_p = tmp_path / "cand.json", tmp_path / "base.json", tmp_path / "out.json"
    cand_p.write_text(json.dumps(report(const_cand)))
    base_p.write_text(json.dumps(report(const_base)))
    rc = audit.main(["--candidate", str(cand_p), "--baseline", str(base_p), "--runs", "200", "--seed", "3",
                     "--min-gain", "0.10", "--comparator", "S1 vs S0", "--out", str(out_p)])
    assert rc == 0
    written = json.loads(out_p.read_text())
    assert (written["positive_gain"], written["met_target"], written["comparator"]) == (True, False, "S1 vs S0")
    assert "S1 vs S0" in capsys.readouterr().out


def test_paired_audit_stratum_weights_p_one_sided_and_fixed_sequence(tmp_path: Path) -> None:
    # Two strata: verified (12 tasks across 4 repos) with +6/12 gain, multilingual (4 tasks across 4 repos) with 0/4 gain.
    v_base = [row(f"o__v{r}-{t}", False, 10, 1000, 100) for r in range(4) for t in range(3)]
    v_cand = [{**entry, "solved": int(entry["task"].split("-")[-1]) < 2} for entry in v_base]  # 8/12 solved -> +8/12 - 0 = +0.667
    m_base = [row(f"o__m{r}-0", False, 10, 1000, 100) for r in range(4)]
    m_cand = [dict(entry) for entry in m_base]  # 0/4 solved

    seal_dir = tmp_path / "seal"
    seal_dir.mkdir()
    seal_tasks = {}
    for entry in v_base:
        seal_tasks[entry["task"]] = {"path": f"datasets/swebench-verified/{entry['task']}"}
    for entry in m_base:
        seal_tasks[entry["task"]] = {"path": f"datasets/swebench_multilingual/{entry['task']}"}
    (seal_dir / "seal.json").write_text(json.dumps({
        "inputs": {"sources": [{"dataset": "swebench-verified"}, {"dataset": "swebench_multilingual"}]},
        "tasks": seal_tasks,
    }))

    tasks = sorted(seal_tasks)
    sw = audit.parse_stratum_weights(f"{seal_dir}:verified=0.75,multilingual=0.25", tasks)
    verdict = audit.compare(report(v_cand + m_cand), report(v_base + m_base), runs=400, seed=5, stratum_weights=sw)
    assert verdict["p_one_sided"] < 0.05
    assert verdict["difference"] == pytest.approx(8 / 16)
    # 75/25 reweighted: 0.75 * (8/12) + 0.25 * 0 = 0.50 on these exact strata.
    assert verdict["weighted"]["difference"] == pytest.approx(0.75 * (8 / 12) + 0.25 * 0.0)
    assert verdict["weighted"]["p_one_sided"] < 0.05

    # Fixed-sequence FWER=0.05 gate: P2 passes only if P1 <= 0.05 AND P2 <= 0.05.
    p1_fail = {**verdict, "p_one_sided": 0.12, "comparator": "S2_active vs S2_frozen"}
    p2_strong = {**verdict, "p_one_sided": 0.005, "comparator": "S2_active vs S1"}
    p1_p, p2_p, out_seq = tmp_path / "p1.json", tmp_path / "p2.json", tmp_path / "seq.json"
    p1_p.write_text(json.dumps(p1_fail))
    p2_p.write_text(json.dumps(p2_strong))
    assert audit.main(["--sequence", f"{p1_p},{p2_p}", "--out", str(out_seq)]) == 0
    seq_blocked = json.loads(out_seq.read_text())
    assert seq_blocked["primary1"]["passed"] is False and seq_blocked["primary2"]["tested"] is False
    assert seq_blocked["rsi_confirmed"] is False

    p1_pass = {**verdict, "p_one_sided": 0.01, "comparator": "S2_active vs S2_frozen"}
    p1_p.write_text(json.dumps(p1_pass))
    assert audit.main(["--sequence", f"{p1_p},{p2_p}", "--out", str(out_seq)]) == 0
    seq_ok = json.loads(out_seq.read_text())
    assert seq_ok["primary1"]["passed"] is True and seq_ok["primary2"]["passed"] is True
    assert seq_ok["rsi_confirmed"] is True

