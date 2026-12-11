"""blocks/evaluator/scripts/efficiency_metrics.py: what each assignment cost, beside whether it solved its task.

A fine-tuned model may solve more tasks by spending more, or the other way round, so pass rate alone says nothing
about efficiency. One row an assignment joins the task, the trial states, the proxy's trajectory (one line a request
to the model) and the reward: turns, tokens in and out, retries, tool calls, and the time the model spent on it.
The totals give a cost per solve and a cost per assignment. These tests build small jobs in Harbor's layout.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "blocks" / "evaluator" / "scripts" / "efficiency_metrics.py"
spec = importlib.util.spec_from_file_location("efficiency_metrics", SCRIPT)
assert spec is not None and spec.loader is not None
metrics = importlib.util.module_from_spec(spec)
spec.loader.exec_module(metrics)


def line(prompt: int, completion: int, ok: bool = True, cached: int = 0, reasoning: int = 0, response: dict | None = None,
         ms: int = 1000, at: int = 0) -> str:
    """One line of the proxy's trajectory, as its logger writes it: one request to the model, sent at `at` seconds."""
    row: dict = {"session_id": "s", "success": ok, "request_time": at, "timestamp": "", "duration_ms": ms,
                 "request_body": {"model": "m"}, "trajectory_route": "route"}
    if ok:
        row["response_body"] = response or {"choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}]}
        row["usage"] = {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion,
                        "prompt_tokens_details": {"cached_tokens": cached},
                        "completion_tokens_details": {"reasoning_tokens": reasoning}}
    return json.dumps(row) + "\n"


EDIT = {"choices": [{"message": {"role": "assistant", "content": None, "finish_reason": "tool_calls", "tool_calls": [
    {"id": "c1", "type": "function", "function": {"name": "edit", "arguments": "{\"path\": \"a.py\"}"}}]}}]}


def trial(job: Path, task: str, reward: float | None, lines: list[str] | None, suffix: str = "AbC123", exception: str | None = None,
          transcript: int | None = None, seconds: float = 60.0) -> Path:
    """A trial directory: Harbor's result and, unless `lines` is None, the proxy's trajectory beside it."""
    folder = job / f"{task[:32]}__{suffix}"
    (folder / "agent").mkdir(parents=True)
    start = "2026-12-01T00:00:00Z"
    end = f"2026-12-01T00:{int(seconds // 60):02d}:{int(seconds % 60):02d}Z"
    (folder / "result.json").write_text(json.dumps({
        "task_name": task, "verifier_result": {"rewards": {"reward": reward}},
        "exception_info": {"exception_type": exception} if exception else {}, "started_at": start, "finished_at": end,
        "agent_execution": {"started_at": start, "finished_at": end}}))
    if lines is not None:
        (folder / "agent" / "litellm-trajectory.jsonl").write_text("".join(lines))
    if transcript is not None:
        (folder / "agent" / "claude-code.txt").write_text(json.dumps({"type": "result", "num_turns": transcript}) + "\n")
    return folder


def job_at(root: Path, name: str, max_turns: int = 50) -> Path:
    job = root / name
    job.mkdir(parents=True)
    (job / "config.json").write_text(json.dumps({"agents": [{"kwargs": {"max_turns": max_turns}}]}))
    return job


def test_cost_per_solve_and_cost_per_assignment_from_a_solved_and_a_failed_assignment(tmp_path: Path) -> None:
    job = job_at(tmp_path, "fam")
    trial(job, "owner__repo-1", 1.0, [line(400, 50, cached=300, response=EDIT, ms=2000, at=0), line(0, 0, ok=False, ms=0, at=2),
                                      line(350, 30, at=3)], suffix="A1")
    trial(job, "owner__repo-2", 0.0, [line(150, 10, ms=500, at=10)], suffix="B2")
    report = metrics.measure([job])
    rows = {row["task"]: row for row in report["rows"]}
    solved = rows["owner__repo-1"]
    assert (solved["assignment"], solved["solved"], solved["state"]) == ("1:fam:owner__repo-1", True, "valid")
    assert (solved["turns"], solved["attempts"], solved["retries"]) == (2, 3, 1)        # two decisions, one request more
    assert (solved["input_tokens"], solved["output_tokens"], solved["cached_tokens"]) == (750, 80, 300)
    assert (solved["tool_calls"], solved["invalid_calls"], solved["missing_usage"]) == (1, 0, False)
    assert (solved["model_seconds"], solved["busy_seconds"], solved["wall_seconds"]) == (3.0, 3.0, 60.0)
    assert solved["card_hours"] == pytest.approx(3.0 / 3600)
    assert (rows["owner__repo-2"]["solved"], rows["owner__repo-2"]["turns"]) == (False, 1)
    assert (report["totals"]["turns"], report["totals"]["input_tokens"], report["totals"]["output_tokens"]) == (3, 900, 90)
    assert report["per_solve"] == {"assignments": 1, "turns": 3.0, "input_tokens": 900.0, "output_tokens": 90.0,
                                   "card_hours": pytest.approx(3.5 / 3600)}
    assert report["per_assignment"] == {"assignments": 2, "turns": 1.5, "input_tokens": 450.0, "output_tokens": 45.0,
                                        "card_hours": pytest.approx(1.75 / 3600)}
    assert report["rows_with_missing_usage"] == 0


def test_a_reply_without_usage_is_flagged_and_an_unparseable_call_is_the_model_s(tmp_path: Path) -> None:
    job = job_at(tmp_path, "fam")
    silent = json.loads(line(100, 10))
    del silent["usage"]                                           # the model answered; the proxy recorded no usage
    broken = {"choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [
        {"id": "c", "type": "function", "function": {"name": "edit", "arguments": "{not json"}}]}}]}
    claude = {"content": [{"type": "tool_use", "id": "t", "name": "Bash", "input": {"command": "ls"}}], "stop_reason": "tool_use"}
    trial(job, "o__r-1", 0.0, [json.dumps(silent) + "\n", line(100, 20, response=broken), line(100, 20, response=claude, reasoning=7)])
    report = metrics.measure([job])
    (row,) = report["rows"]
    assert (row["turns"], row["missing_usage"], row["tool_calls"], row["invalid_calls"]) == (3, True, 2, 1)
    assert (row["input_tokens"], row["output_tokens"], row["reasoning_tokens"]) == (200, 40, 7)
    assert report["rows_with_missing_usage"] == 1 and report["per_solve"] is None        # nothing solved: undefined


def test_a_repair_pass_stays_under_its_assignment_and_keeps_its_cost(tmp_path: Path) -> None:
    main, repair, other = job_at(tmp_path, "fam"), job_at(tmp_path, "fam-rpr1"), job_at(tmp_path, "fam2")
    trial(main, "o__r-1", None, [line(50, 5, ms=250)], suffix="A1")              # the environment failed: nothing measured
    trial(repair, "o__r-1", 1.0, [line(300, 30, ms=750)], suffix="B2")
    trial(other, "o__r-1", 0.0, [line(200, 20)], suffix="C3")                   # another repeat: another assignment
    report = metrics.measure([main, repair, other])
    assert sorted(row["assignment"] for row in report["rows"]) == ["1:fam:o__r-1", "2:fam2:o__r-1"]
    (repaired,) = [row for row in report["rows"] if row["job"] == "fam"]
    assert (repaired["solved"], repaired["state"], repaired["turns"], repaired["attempts"]) == (True, "valid", 2, 2)
    assert (repaired["input_tokens"], repaired["model_seconds"]) == (350, 1.0)     # the failed environment's cost stays
    assert len(repaired["trials"]) == 2
    assert report["per_assignment"]["assignments"] == 2
    assert (report["per_solve"]["input_tokens"], report["per_assignment"]["input_tokens"]) == (550.0, 275.0)   # all assignments' cost over the solves


def test_an_early_finish_and_an_exhausted_budget_are_the_model_s_and_are_measured(tmp_path: Path) -> None:
    job = job_at(tmp_path, "fam", max_turns=50)
    trial(job, "o__r-1", 0.0, [line(100, 10)], transcript=1)                              # gave up after one turn
    trial(job, "o__r-2", 0.0, [line(100, 10)], exception="AgentTimeoutError", transcript=50)   # ran out of its budget
    report = metrics.measure([job])
    rows = {row["task"]: row for row in report["rows"]}
    assert (rows["o__r-1"]["state"], rows["o__r-1"]["finished_early"], rows["o__r-1"]["budget_exhausted"]) == ("give_up", True, False)
    assert (rows["o__r-2"]["state"], rows["o__r-2"]["finished_early"], rows["o__r-2"]["budget_exhausted"]) == ("keep", False, True)
    assert report["per_assignment"]["assignments"] == 2                       # both are measurements of the model
    assert report["jobs"] == ["fam"]


def test_main_writes_the_report_and_prints_the_headline(tmp_path: Path, capsys) -> None:
    job = job_at(tmp_path, "fam")
    trial(job, "o__r-1", 1.0, [line(300, 30), line(300, 30, cached=300)])
    out = tmp_path / "metrics.json"
    assert metrics.main(["--job", str(job), "--out", str(out)]) == 0
    assert json.loads(out.read_text())["schema"] == metrics.SCHEMA
    shown = capsys.readouterr().out
    assert "1 solved of 1" in shown and "2 turns" in shown
    saved = json.loads(out.read_text())
    assert (saved["measured"], saved["occupied_hours"], saved["throughput"]) == (1, round(60 / 3600, 4), 60.0)   # the job's own clock
    assert "60.00 measured assignments an hour" in shown
    assert metrics.main(["--job", str(tmp_path / "absent")]) == 2
    assert "ERROR" in capsys.readouterr().err


def test_anthropic_usage_overlapping_requests_a_repeated_job_and_the_order_of_jobs(tmp_path: Path, capsys) -> None:
    job = job_at(tmp_path, "fam")
    anthropic = json.loads(line(0, 0))
    anthropic["usage"] = {"input_tokens": 3, "output_tokens": 7, "cache_read_input_tokens": 2000, "cache_creation_input_tokens": 100}
    trial(job, "o__r-1", 1.0, [json.dumps(anthropic) + "\n", line(10, 1, ms=2000, at=0), line(10, 1, ms=2000, at=1)])
    (row,) = metrics.measure([job])["rows"]
    assert (row["input_tokens"], row["output_tokens"], row["cached_tokens"]) == (2123, 9, 2000)   # the cached tokens put back
    assert (row["model_seconds"], row["busy_seconds"]) == (5.0, 3.0)      # five seconds of work in three seconds of clock
    assert row["card_hours"] == pytest.approx(3.0 / 3600) and row["busy_seconds"] < row["model_seconds"]
    assert metrics.main(["--job", str(job), "--job", str(job)]) == 2 and "twice" in capsys.readouterr().err
    main, repair = job_at(tmp_path, "pair"), job_at(tmp_path, "pair-rpr1")
    trial(main, "o__r-2", 0.0, [line(100, 10)], transcript=1)                    # it gave up; the repair pass ran it again
    trial(repair, "o__r-2", 0.0, [line(100, 10) for _ in range(5)], suffix="B2")
    trial(repair, "o__r-3", None, None, suffix="C3")                             # an environment that never came up
    forward = metrics.measure([main, repair])
    assert forward["rows"] == metrics.measure([repair, main])["rows"]           # the order of the jobs changes nothing
    assert {row["task"]: row["state"] for row in forward["rows"]} == {"o__r-2": "valid", "o__r-3": "infra"}
    assert forward["rows"][0]["assignment"] == "1:pair:o__r-2"
    assert forward["per_assignment"]["assignments"] == 1                     # the row that measured nothing is in no rate
    zeta = job_at(tmp_path / "elsewhere", "zeta")
    trial(zeta, "o__r-2", 1.0, [line(100, 10)])                                   # a second repeat, named after the first
    both = metrics.measure([zeta, main, repair])
    assert [row["assignment"] for row in both["rows"] if row["task"] == "o__r-2"] == ["1:pair:o__r-2", "2:zeta:o__r-2"]


def test_a_report_with_usage_missing_is_refused_until_it_is_asked_for(tmp_path: Path, capsys) -> None:
    """Tokens the proxy never recorded make a model look cheaper; the report is written, and the command says so."""
    job = job_at(tmp_path, "fam")
    silent = json.loads(line(100, 10))
    del silent["usage"]
    trial(job, "o__r-1", 1.0, [json.dumps(silent) + "\n"])
    out = tmp_path / "metrics.json"
    assert metrics.main(["--job", str(job), "--out", str(out)]) == 3
    assert "no usage for some assignment" in capsys.readouterr().err and json.loads(out.read_text())["rows_with_missing_usage"] == 1
    assert metrics.main(["--job", str(job), "--out", str(out), "--allow-missing-usage"]) == 0
