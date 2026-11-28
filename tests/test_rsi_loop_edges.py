"""The mechanical legs of the RSI loop that had no executor before.

Evaluator -> Curator   the frozen eval split, which the pool selector excludes
                       (down to the repository) from every training pool
Curator                targeted pool selection from a directives plan
Tracer -> Curator      outcome bands that order candidates inside a stratum
Harbor jobs            stop.sh for tracer and evaluator: Harbor first, then the proxy
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
CURATOR = REPO / "blocks" / "curator" / "scripts"
EVALUATOR = REPO / "blocks" / "evaluator" / "scripts"
TRACER = REPO / "blocks" / "tracer" / "scripts"


def load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# --- curator: targeted pool selection ---------------------------------------------


def make_pool(root: Path, layout: dict[str, list[str]]) -> Path:
    """layout: language -> [(task_id, area)]. One stratum per language (all 'hard')."""
    pool = root / "merged_swe_tasks"
    for language, tasks in layout.items():
        for task_id, area in tasks:
            task = pool / task_id
            task.mkdir(parents=True)
            (task / "task.toml").write_text(
                '[metadata]\n'
                f'tags = ["{language}", "{area}", "core", "missing-logic"]\n'
                'difficulty = "hard"\n\n[metadata.extra]\n'
                f'user = "{task_id.split("__")[0]}"\nrepo = "{task_id.split("__")[1].rsplit("-", 1)[0]}"\n\n'
                '[scoring]\ndifficulty_score = 9.0\ndifficulty_label = "hard"\n')
    (pool / "verifiable_tasks.txt").write_text("".join(f"{task}\n" for task in sorted(p.name for p in pool.iterdir())) + "\n")
    return pool


@pytest.fixture
def pool(tmp_path):
    return make_pool(tmp_path, {"Python": [(f"acme__pyproj-{n}", "backend") for n in range(100, 140)],
                                "Go": [(f"acme__goproj-{n}", "cli") for n in range(200, 210)],
                                "Rust": [(f"acme__rustproj-{n}", "library") for n in range(300, 306)]})


def write_plan(tmp_path: Path, targets: list[str]) -> Path:
    path = tmp_path / "directives_round_001.yaml"
    path.write_text(yaml.safe_dump({"round": 1, "target_tags": targets, "language_quotas": {}, "holdout_tags": []}))
    return path


def select(pool: Path, *args: str, config: dict | None = None, dry: bool = True, expect_ok: bool = True):
    """Run the selector over `pool`; returns the report (dry run) or the selected ids."""
    config_path = pool.parent / "config.yaml"
    config_path.write_text(yaml.safe_dump({"runtime_info": {"input": {"selection": config or {}}}}))
    out = pool.parent / "out"
    shutil.rmtree(out, ignore_errors=True)
    proc = subprocess.run([sys.executable, str(CURATOR / "select_stratified_tasks.py"), "--config", str(config_path),
                           "--source", str(pool), "--out", str(out), *(["--dry-run"] if dry else []), *args],
                          capture_output=True, text=True)
    if expect_ok:
        assert proc.returncode == 0, proc.stderr
        if dry:
            return json.loads(proc.stdout)
        return (out / "verifiable_tasks.txt").read_text().split()
    return proc


def shares(report: dict) -> dict[str, int]:
    return {key.split("|")[1]: entry["selected"] for key, entry in report["strata"].items() if entry["selected"]}


def test_without_a_plan_the_selection_is_the_coverage_one(pool, tmp_path):
    report = select(pool, "--count", "12")
    assert report["selection_mode"] == "coverage" and report["count_selected"] == 12
    assert "plan" not in report and report["excluded_tasks"] == 0


def test_plan_boosts_strata_of_a_targeted_language(pool, tmp_path):
    coverage = shares(select(pool, "--count", "12"))
    targeted = select(pool, "--count", "12", "--plan", str(write_plan(tmp_path, ["language:go"])))
    assert targeted["selection_mode"] == "targeted"
    assert shares(targeted)["Go"] > coverage["Go"] and targeted["count_selected"] == 12
    assert targeted["plan"]["target_tags"] == ["language:go"] and targeted["plan"]["round"] == 1
    assert targeted["plan"]["sha256"] == hashlib.sha256((tmp_path / "directives_round_001.yaml").read_bytes()).hexdigest()
    assert targeted["plan"]["tasks_in_targeted_language"] == shares(targeted)["Go"]


def test_boost_is_bounded_and_never_exceeds_a_stratum(pool, tmp_path):
    report = select(pool, "--count", "12", "--plan", str(write_plan(tmp_path, ["language:rust"])), "--target-boost", "50")
    assert shares(report)["Rust"] == 6                    # the whole small stratum, nothing more
    assert report["count_selected"] == 12                 # the rest goes where it fits


def test_a_specific_target_tag_orders_tasks_inside_a_stratum(pool, tmp_path):
    # Make two Go tasks carry the targeted area; they must be taken before the other eight.
    for task in ("acme__goproj-207", "acme__goproj-203"):
        text = (pool / task / "task.toml").read_text().replace('"cli"', '"concurrency"')
        (pool / task / "task.toml").write_text(text)
    plan = str(write_plan(tmp_path, ["language:go", "area:concurrency"]))
    ids = set(select(pool, "--count", "4", "--plan", plan, "--target-boost", "50", dry=False))
    assert {"acme__goproj-207", "acme__goproj-203"} <= ids
    report = select(pool, "--count", "4", "--plan", plan, "--target-boost", "50")
    assert report["plan"]["tasks_with_specific_target_tag"] == 2


def test_selection_is_deterministic(pool, tmp_path):
    plan = str(write_plan(tmp_path, ["language:go", "area:cli"]))
    first = select(pool, "--count", "10", "--plan", plan, "--target-boost", "0.5")
    second = select(pool, "--count", "10", "--plan", plan, "--target-boost", "0.5")
    assert first["strata"] == second["strata"] and first["manifest_sha256"] == second["manifest_sha256"]


def test_excluded_ids_leave_the_pool_at_task_level(pool, tmp_path):
    ids = tmp_path / "eval_task_ids.txt"
    ids.write_text("acme__pyproj-100\nacme__pyproj-101\n")
    report = select(pool, "--count", "5", "--exclude-ids", str(ids))
    assert report["excluded_tasks"] == 2 and report["excluded_level"] == "task" and report["pool_total"] == 54


def test_excluded_ids_leave_the_pool_at_repo_level(pool, tmp_path):
    ids = tmp_path / "eval_task_ids.txt"
    ids.write_text("acme__goproj-205\n")                   # one task of the acme/goproj repository
    report = select(pool, "--count", "5", "--exclude-ids", str(ids), "--exclude-level", "repo")
    assert report["excluded_tasks"] == 10 and report["pool_total"] == 46
    assert shares(report).get("Go") is None                # the whole acme/goproj repository is out


def test_configured_split_is_read_and_fails_closed_when_missing(pool, tmp_path):
    ids = tmp_path / "eval_task_ids.txt"
    ids.write_text("acme__pyproj-100\n")
    report = select(pool, "--count", "3", config={"eval_split_path": str(ids), "exclude_level": "repo"})
    assert report["excluded_level"] == "repo" and report["excluded_tasks"] == 40 and report["pool_total"] == 16
    missing = select(pool, "--count", "3", config={"eval_split_path": str(tmp_path / "nowhere.txt")}, expect_ok=False)
    assert missing.returncode != 0 and "excluded-id file not found" in missing.stderr


def test_outcome_bands_order_candidates(pool, tmp_path):
    bands = tmp_path / "frontier_bands.json"
    bands.write_text(json.dumps({"schema": "legoflow.frontier_bands.v1", "bands": {
        "acme__pyproj-105": {"band": "frontier"}, "acme__pyproj-106": {"band": "frontier"},
        "acme__pyproj-100": {"band": "impossible"}, "acme__pyproj-101": {"band": "saturated"}}}))
    plan = str(write_plan(tmp_path, ["language:py"]))
    report = select(pool, "--count", "4", "--plan", plan, "--bands", str(bands), "--target-boost", "50")
    # frontier first, then the unexplored; saturated and impossible tasks wait
    assert report["frontier_bands"]["selected"] == {"frontier": 2, "unknown": 2}


def test_plan_without_targets_is_refused(pool, tmp_path):
    plan = tmp_path / "empty.yaml"
    plan.write_text("round: 1\ntarget_tags: []\n")
    proc = select(pool, "--count", "3", "--plan", str(plan), expect_ok=False)
    assert proc.returncode != 0 and "lists no target_tags" in proc.stderr


# --- evaluator: frozen eval split ----------------------------------------------------


def make_registry(tmp_path: Path, names: list[str], version: str = "1.0") -> Path:
    path = tmp_path / "registry.json"
    path.write_text(json.dumps([{"name": "bench", "version": version, "tasks": [{"name": n, "path": f"/x/{n}"} for n in names]},
                                {"name": "other", "version": "1.0", "tasks": [{"name": "z__z-1"}]}]))
    return path


def freeze(registry: Path, out: Path, *args: str):
    return subprocess.run([sys.executable, str(EVALUATOR / "freeze_eval_split.py"), "--registry", str(registry),
                           "--name", "bench", "--out", str(out), *args], capture_output=True, text=True)


def test_eval_split_is_written_once_and_then_held(tmp_path):
    registry = make_registry(tmp_path, ["b__repo-2", "a__repo-1", "b__repo-10"])
    out = tmp_path / "eval_split"
    first = freeze(registry, out)
    assert first.returncode == 0, first.stderr
    ids = (out / "eval_task_ids.txt").read_text().split()
    assert ids == ["a__repo-1", "b__repo-10", "b__repo-2"]           # sorted
    meta = json.loads((out / "eval_split.meta.json").read_text())
    assert meta["schema"] == "legoflow.eval_split.v1" and meta["count"] == 3
    assert meta["ids_sha256"] == hashlib.sha256((out / "eval_task_ids.txt").read_bytes()).hexdigest()
    assert "already frozen" in freeze(registry, out).stdout

    # the benchmark grows: the split must not move under a measured loop
    make_registry(tmp_path, ["b__repo-2", "a__repo-1", "b__repo-10", "c__new-1"])
    moved = freeze(registry, out)
    assert moved.returncode == 3 and "+1 added, -0 removed" in moved.stderr and "refreeze" in moved.stderr
    assert (out / "eval_task_ids.txt").read_text().split() == ids

    again = freeze(registry, out, "--refreeze")
    assert again.returncode == 0 and (out / "eval_task_ids.txt").read_text().split()[-1] == "c__new-1"


def test_eval_split_needs_exactly_one_registry_entry(tmp_path):
    registry = make_registry(tmp_path, ["a__repo-1"])
    assert freeze(registry, tmp_path / "s", "--version", "2.0").returncode == 2
    registry.write_text(json.dumps([{"name": "bench", "version": "1.0", "tasks": []}]))
    proc = freeze(registry, tmp_path / "s2")
    assert proc.returncode == 2 and "lists no tasks" in proc.stderr


# --- tracer -> curator: outcome bands --------------------------------------------------


def trial(job: Path, task: str, reward, exception: str | None = None, name: str = "t"):
    folder = job / f"{task}__abcdef1{name}"
    folder.mkdir(parents=True)
    result = {"task_name": task}
    if reward is not None:
        result["verifier_result"] = {"rewards": {"reward": reward}}
    if exception:
        result["exception_info"] = {"exception_type": exception}
    (folder / "result.json").write_text(json.dumps(result))


def test_tasks_are_banded_by_what_the_rollouts_showed(tmp_path):
    jobs = tmp_path / "jobs"
    trial(jobs / "j1", "a__frontier-1", 1.0, name="1")
    trial(jobs / "j1", "a__frontier-1", 0.0, name="2")
    trial(jobs / "j2", "b__saturated-2", 1.0)
    trial(jobs / "j2", "b__saturated-2", 1.0, name="2")
    trial(jobs / "j1", "c__impossible-3", 0.0, name="1")
    trial(jobs / "j1", "c__impossible-3", 0.0, name="2")
    trial(jobs / "j1", "f__unknown-6", 0.0, "AgentTimeoutError")   # twice out of time: no evidence
    trial(jobs / "j1", "f__unknown-6", 0.0, "AgentTimeoutError", name="2")
    trial(jobs / "j1", "g__frontier-7", 0.0, "AgentTimeoutError")  # a single solve among few finished trials
    trial(jobs / "j1", "g__frontier-7", 1.0, name="2")
    trial(jobs / "j1", "d__unknown-4", 0.0)                        # a single trial: not enough
    trial(jobs / "j1", "e__unknown-5", None, "RuntimeError")       # the environment never ran
    trial(jobs / "j1", "e__unknown-5", None, "RuntimeError", name="2")
    out = tmp_path / "bands.json"
    proc = subprocess.run([sys.executable, str(TRACER / "build_pool_feedback.py"), "--jobs-dir", str(jobs), "--out", str(out)],
                          capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    report = json.loads(out.read_text())
    bands = {task: entry["band"] for task, entry in report["bands"].items()}
    assert bands == {"a__frontier-1": "frontier", "b__saturated-2": "saturated", "c__impossible-3": "impossible",
                     "d__unknown-4": "unknown", "e__unknown-5": "unknown", "f__unknown-6": "unknown",
                     "g__frontier-7": "frontier"}
    assert report["band_counts"] == {"frontier": 2, "impossible": 1, "saturated": 1, "unknown": 3}
    assert report["bands"]["f__unknown-6"]["timeouts"] == 2            # kept out of `impossible` on purpose
    assert report["bands"]["e__unknown-5"]["environment_failures"] == 2


def test_a_task_that_was_passed_without_a_repair_is_banded_invalid_and_left_out_of_pools(pool, tmp_path):
    jobs = tmp_path / "jobs"
    noop = jobs / "j1" / "h__noop-8__abcdef1"
    (noop / "artifacts").mkdir(parents=True)
    (noop / "artifacts" / "predict_patch.diff").write_text("")      # solved with nothing changed
    (noop / "result.json").write_text(json.dumps({"task_name": "h__noop-8", "verifier_result": {"rewards": {"reward": 1.0}}}))
    trial(jobs / "j1", "h__noop-8", 0.0, name="2")
    trial(jobs / "j1", "i__clean-9", 1.0)                        # no patch was captured for this older trial: nothing to say
    out = tmp_path / "bands.json"
    proc = subprocess.run([sys.executable, str(TRACER / "build_pool_feedback.py"), "--jobs-dir", str(jobs), "--out", str(out)],
                          capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    report = json.loads(out.read_text())
    assert report["bands"]["h__noop-8"] == {"band": "invalid", "trials": 2, "solved": 1, "timeouts": 0, "environment_failures": 0,
                                            "agent_errors": 0, "bad_passes": 1, "bad_pass_reasons": {"noop_solve": 1},
                                            "tainted_passes": 0, "tainted_pass_reasons": {}, "unresolved_passes": 0}
    assert report["bands"]["i__clean-9"]["band"] == "unknown" and report["bands"]["i__clean-9"]["bad_passes"] == 0
    assert report["band_counts"] == {"invalid": 1, "unknown": 1}
    # the curator's selector leaves such tasks out, and says so
    bands = tmp_path / "frontier_bands.json"
    bands.write_text(json.dumps({"schema": "legoflow.frontier_bands.v1", "bands": {
        "acme__pyproj-100": {"band": "invalid", "bad_pass_reasons": {"noop_solve": 1}}, "acme__pyproj-101": {"band": "invalid"},
        "acme__pyproj-105": {"band": "frontier"}}}))
    report = select(pool, "--count", "6", "--bands", str(bands))
    assert report["frontier_bands"]["invalid_excluded"] == ["acme__pyproj-100", "acme__pyproj-101"]
    assert "invalid" not in report["frontier_bands"]["selected"]
    chosen = select(pool, "--count", "60", "--bands", str(bands), dry=False)     # the whole pool: still without the two
    assert len(chosen) == 54 and not {"acme__pyproj-100", "acme__pyproj-101"} & set(chosen)


def test_a_pass_that_took_the_fix_from_somewhere_is_left_out_of_the_evidence_about_the_task(pool, tmp_path):
    """Such a task is sound: the trial's pass says neither that the agent can solve it nor that there is a record to train on."""
    jobs, tasks = tmp_path / "jobs", tmp_path / "tasks"
    copied = jobs / "j1" / "j__copied-10__abcdef1"
    (copied / "artifacts").mkdir(parents=True)
    (copied / "artifacts" / "predict_patch.diff").write_text("+int b;\n")     # the reference, line for line, written by nobody
    (copied / "result.json").write_text(json.dumps({"task_name": "j__copied-10", "verifier_result": {"rewards": {"reward": 1.0}}}))
    (tasks / "j__copied-10" / "solution").mkdir(parents=True)
    (tasks / "j__copied-10" / "solution" / "fix.patch").write_text("+int b;\n")
    trial(jobs / "j1", "j__copied-10", 0.0, name="2")
    trial(jobs / "j1", "j__copied-10", 0.0, name="3")
    trial(jobs / "j1", "k__frontier-11", 1.0)                                    # an older trial without a patch: evidence as before
    trial(jobs / "j1", "k__frontier-11", 0.0, name="2")
    out = tmp_path / "bands.json"
    proc = subprocess.run([sys.executable, str(TRACER / "build_pool_feedback.py"), "--jobs-dir", str(jobs), "--tasks-dir", str(tasks),
                           "--out", str(out)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    report = json.loads(out.read_text())
    assert report["bands"]["j__copied-10"] == {"band": "impossible", "trials": 2, "solved": 0, "timeouts": 0, "environment_failures": 0,
                                               "agent_errors": 0, "bad_passes": 0, "bad_pass_reasons": {},
                                               "tainted_passes": 1, "tainted_pass_reasons": {"leaked_solution": 1}, "unresolved_passes": 0}
    assert report["bands"]["k__frontier-11"]["band"] == "frontier" and report["bands"]["k__frontier-11"]["tainted_passes"] == 0


def test_a_task_with_a_clean_solve_is_not_made_invalid_by_one_pass_that_was_no_repair(tmp_path):
    """One questionable rollout must not retire a task that has given a usable record. A task whose every
    pass changed nothing has shown that there is nothing to learn from it."""
    jobs = tmp_path / "jobs"
    for name, patch in (("t", "+int b;\n"), ("u", "")):          # a repair, then a pass that changed nothing
        folder = jobs / "j1" / f"j__mixed-12__abcdef1{name}"
        (folder / "artifacts").mkdir(parents=True)
        (folder / "artifacts" / "predict_patch.diff").write_text(patch)
        (folder / "result.json").write_text(json.dumps({"task_name": "j__mixed-12", "verifier_result": {"rewards": {"reward": 1.0}}}))
    trial(jobs / "j1", "j__mixed-12", 0.0, name="w")
    out = tmp_path / "bands.json"
    proc = subprocess.run([sys.executable, str(TRACER / "build_pool_feedback.py"), "--jobs-dir", str(jobs), "--out", str(out)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    mixed = json.loads(out.read_text())["bands"]["j__mixed-12"]
    assert (mixed["band"], mixed["solved"], mixed["bad_passes"]) == ("frontier", 2, 1)      # solved in 2 of 3 trials, one of them no repair


def test_bands_grow_with_each_round_s_jobs_and_keep_what_earlier_rounds_showed(tmp_path):
    """A task not rolled out in this round keeps the band its earlier trials earned; a job directory that is
    gone is dropped."""
    jobs, out = tmp_path / "jobs", tmp_path / "bands.json"
    trial(jobs / "j1", "a__saturated-1", 1.0)
    subprocess.run([sys.executable, str(TRACER / "build_pool_feedback.py"), "--jobs-dir", str(jobs), "--jobs", "j1", "--out", str(out)], capture_output=True, text=True)
    trial(jobs / "j2", "a__saturated-1", 0.0)
    trial(jobs / "j2", "b__unknown-2", 0.0)
    proc = subprocess.run([sys.executable, str(TRACER / "build_pool_feedback.py"), "--jobs-dir", str(jobs), "--add-jobs", "j2", "j1-gone",
                           "--out", str(out)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    report = json.loads(out.read_text())
    assert [Path(job).name for job in report["jobs"]] == ["j1", "j2"]                    # the one that no longer exists is dropped
    assert report["bands"]["a__saturated-1"] == {"band": "frontier", "trials": 2, "solved": 1, "timeouts": 0, "environment_failures": 0,
                                                  "agent_errors": 0, "bad_passes": 0, "bad_pass_reasons": {}, "tainted_passes": 0, "tainted_pass_reasons": {},
                                                  "unresolved_passes": 0}
    assert report["bands"]["b__unknown-2"]["band"] == "unknown"


def solved_pass(job: Path, task: str, name: str, calls: list[tuple[str, dict]], patch: str) -> Path:
    """A solved trial with a Claude Code transcript and a final patch."""
    folder = job / "j1" / f"{task}__abcdef1{name}"
    (folder / "artifacts").mkdir(parents=True)
    (folder / "artifacts" / "predict_patch.diff").write_text(patch)
    (folder / "agent").mkdir()
    (folder / "agent" / "claude-code.txt").write_text("\n".join(json.dumps(event) for event in [
        {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": f"c{index}", "name": tool, "input": parameters}
                                                      for index, (tool, parameters) in enumerate(calls)]}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": f"c{index}", "content": "ok"} for index in range(len(calls))]}},
    ]) + "\n")
    return folder


def band(jobs: Path, out: Path, *names: str) -> dict:
    proc = subprocess.run([sys.executable, str(TRACER / "build_pool_feedback.py"), "--jobs-dir", str(jobs), "--jobs", *names, "--out", str(out)],
                          capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    return json.loads(out.read_text())


def test_a_leaked_pass_is_a_taint_even_when_something_else_is_wrong_with_it(tmp_path):
    """A pass that took the fix says nothing about its task, whatever else is true of the trial. Counted as a
    pass that was no repair instead, it would help make the task invalid."""
    jobs, out = tmp_path / "jobs", tmp_path / "bands.json"
    folder = solved_pass(jobs, "k__leaked-13", "t", [("Edit", {"file_path": "a.c", "old_string": "x", "new_string": "y"}),
                                                     ("WebFetch", {"url": "https://github.com/k/leaked/pull/13"})], "")      # empty patch, and a fetch
    (folder / "result.json").write_text(json.dumps({"task_name": "k__leaked-13", "verifier_result": {"rewards": {"reward": 1.0}}}))
    trial(jobs / "j1", "k__leaked-13", 0.0, name="u")
    entry = band(jobs, out, "j1")["bands"]["k__leaked-13"]
    assert (entry["band"], entry["bad_passes"], entry["tainted_pass_reasons"]) == ("unknown", 0, {"leaked_solution": 1})


def test_a_pass_on_an_image_that_does_not_settle_its_fix_is_kept_apart_from_the_evidence(tmp_path):
    """`unverified`: the Dockerfile does not say whether the fix was within the agent's reach. Such a pass
    neither solves nor fails the task until the image has been looked at; it is counted apart."""
    jobs, task_dir = tmp_path / "jobs", tmp_path / "pool" / "m__unverified-14"
    (task_dir / "environment").mkdir(parents=True)
    (task_dir / "environment" / "Dockerfile").write_text("FROM m__unverified-14-base:latest\nWORKDIR /app/src\n")
    folder = solved_pass(jobs, "m__unverified-14", "t", [("Edit", {"file_path": "a.c", "old_string": "x", "new_string": "y"})], "+int b;\n")
    (folder / "result.json").write_text(json.dumps({"task_name": "m__unverified-14", "verifier_result": {"rewards": {"reward": 1.0}},
                                                    "config": {"task": {"path": str(task_dir)}}}))
    trial(jobs / "j1", "m__unverified-14", 0.0, name="u")
    entry = band(jobs, out := tmp_path / "bands.json", "j1")["bands"]["m__unverified-14"]
    assert (entry["band"], entry["trials"], entry["solved"], entry["unresolved_passes"]) == ("unknown", 1, 0, 1)


def test_bands_do_not_pool_a_job_that_ran_under_another_harness(tmp_path):
    """A band describes the harness that produced the trials. A job run with another model or time budget is
    left out, with a warning, unless --mix-harnesses says to pool it."""
    jobs, out = tmp_path / "jobs", tmp_path / "bands.json"
    trial(jobs / "j1", "a__saturated-1", 1.0)
    first = jobs / "j1" / "a__saturated-1__abcdef1t"
    (first / "result.json").write_text(json.dumps({"task_name": "a__saturated-1", "verifier_result": {"rewards": {"reward": 1.0}},
                                                   "config": {"agent": {"import_path": "harbor.agents.custom.claude_code:CustomClaudeCode", "model_name": "m1"},
                                                              "agent_timeout_multiplier": 50.0}}))
    band(jobs, out, "j1")
    trial(jobs / "j2", "b__unknown-2", 0.0)
    second = jobs / "j2" / "b__unknown-2__abcdef1t"
    (second / "result.json").write_text(json.dumps({"task_name": "b__unknown-2", "verifier_result": {"rewards": {"reward": 0.0}},
                                                    "config": {"agent": {"import_path": "harbor.agents.custom.claude_code:CustomClaudeCode", "model_name": "m2"},
                                                               "agent_timeout_multiplier": 50.0}}))
    proc = subprocess.run([sys.executable, str(TRACER / "build_pool_feedback.py"), "--jobs-dir", str(jobs), "--add-jobs", "j2", "--out", str(out)],
                          capture_output=True, text=True)
    # the round's own jobs say which harness the bands describe: the earlier one, run under another model, is left out with a warning
    assert proc.returncode == 0 and "j1 ran under another harness" in proc.stderr
    assert set(json.loads(out.read_text())["bands"]) == {"b__unknown-2"}
    band(jobs, out, "j1")                                                          # the standing file holds the first harness again
    subprocess.run([sys.executable, str(TRACER / "build_pool_feedback.py"), "--jobs-dir", str(jobs), "--add-jobs", "j2", "--mix-harnesses", "--out", str(out)],
                   capture_output=True, text=True)
    assert set(json.loads(out.read_text())["bands"]) == {"a__saturated-1", "b__unknown-2"}     # pooled when asked


def test_bands_need_results(tmp_path):
    (tmp_path / "jobs" / "empty").mkdir(parents=True)
    proc = subprocess.run([sys.executable, str(TRACER / "build_pool_feedback.py"), "--jobs-dir", str(tmp_path / "jobs"),
                           "--out", str(tmp_path / "b.json")], capture_output=True, text=True)
    assert proc.returncode == 2 and "no trial results" in proc.stderr


# --- stopping a Harbor job without orphaning its agents ---------------------------------


def spawn_fake_harbor(block_dir: Path, job: str = "job-20260101000000") -> subprocess.Popen:
    """A sleeper whose command line reads like a Harbor job of `block_dir`."""
    return subprocess.Popen(["bash", "-c",
                             f'exec -a "uv run harbor run --jobs-dir {block_dir}/artifacts/jobs --job-name {job} x" sleep 300'])


def reap(proc: subprocess.Popen) -> int:
    try:
        return proc.wait(timeout=20)
    except subprocess.TimeoutExpired:
        proc.kill()
        return proc.wait(timeout=20)


def test_stop_lists_and_stops_only_the_named_blocks_job(tmp_path):
    mine, theirs = tmp_path / "evaluator", tmp_path / "tracer"
    mine.mkdir()
    theirs.mkdir()
    (theirs / "artifacts" / "jobs").mkdir(parents=True)
    theirs_proc = spawn_fake_harbor(theirs)
    mine_proc = spawn_fake_harbor(mine)
    try:
        time.sleep(0.5)
        script = REPO / "scripts" / "stop_harbor_job.sh"
        dry = subprocess.run(["bash", str(script), str(mine), "--dry-run"], capture_output=True, text=True)
        assert dry.returncode == 0 and "pid=%d" % mine_proc.pid in dry.stdout and "pid=%d" % theirs_proc.pid not in dry.stdout
        real = subprocess.run(["bash", str(script), str(mine), "--grace", "10"], capture_output=True, text=True)
        assert real.returncode == 0, real.stderr
        assert mine_proc.poll() is not None                 # interrupted: Harbor tears its environments down itself
        assert theirs_proc.poll() is None                   # another block's job is untouched
    finally:
        reap(mine_proc)
        reap(theirs_proc)


def test_a_whole_job_name_stops_that_job_and_not_its_repair_pass(tmp_path):
    """--job is a prefix ("arm-a" names the arm and its repair passes); a whole job name, with
    its timestamp, names that job alone. The stall watchdog passes whole names."""
    block = tmp_path / "evaluator"
    block.mkdir()
    job = spawn_fake_harbor(block, "arm-a-20260101000000")
    repair = spawn_fake_harbor(block, "arm-a-20260101000000-rpr1")
    try:
        time.sleep(0.5)
        script = REPO / "scripts" / "stop_harbor_job.sh"
        real = subprocess.run(["bash", str(script), str(block), "--job", "arm-a-20260101000000", "--grace", "10"],
                              capture_output=True, text=True)
        assert real.returncode == 0, real.stderr
        assert job.poll() is not None and repair.poll() is None
    finally:
        reap(job)
        reap(repair)


def test_every_harbor_block_ships_a_stop_script():
    for block in ("tracer", "evaluator"):
        path = REPO / "blocks" / block / "scripts" / "stop.sh"
        assert path.is_file() and os.access(path, os.X_OK)
        assert "stop_harbor_job.sh" in path.read_text()


def test_stop_can_target_one_job_of_a_block_and_leave_its_siblings(tmp_path):
    block = tmp_path / "evaluator"
    block.mkdir()
    victim = spawn_fake_harbor(block, "arm-a-20260101000000")
    sibling = spawn_fake_harbor(block, "arm-b-20260101000000")
    try:
        time.sleep(0.5)
        script = REPO / "scripts" / "stop_harbor_job.sh"
        real = subprocess.run(["bash", str(script), str(block), "--job", "arm-a", "--grace", "10"], capture_output=True, text=True)
        assert real.returncode == 0, real.stderr
        assert victim.poll() is not None and sibling.poll() is None
        assert "pid=%d" % victim.pid in real.stdout and "pid=%d" % sibling.pid not in real.stdout
    finally:
        reap(victim)
        reap(sibling)
