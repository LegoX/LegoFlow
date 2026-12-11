"""Paired evaluation arms sampled from prior job outcomes."""

import importlib.util
import json
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "blocks" / "evaluator" / "scripts" / "make_eval_arm.py"
spec = importlib.util.spec_from_file_location("make_eval_arm", SCRIPT)
arm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(arm)


def trial(job: Path, task: str, reward, exception=None, name="t1"):
    folder = job / f"{task}__abcdef1{name}"
    folder.mkdir(parents=True)
    result = {"task_name": task}
    if reward is not None:
        result["verifier_result"] = {"rewards": {"reward": reward}}
    if exception:
        result["exception_info"] = {"exception_type": exception}
    (folder / "result.json").write_text(json.dumps(result))


@pytest.fixture
def baseline(tmp_path):
    job = tmp_path / "baseline"
    # solved in one repeat, timed out in the other -> solved
    trial(job, "a__one-1", 0.0, "AgentTimeoutError")
    trial(job, "a__one-1", 1.0, name="t2")
    # never passed, but one completed attempt with reward 0 -> finished
    trial(job, "b__two-2", 0.0)
    trial(job, "b__two-2", 0.0, "AgentTimeoutError", name="t2")
    # every scored attempt hit the time limit -> timed_out
    trial(job, "c__three-3", 0.0, "AgentTimeoutError")
    # environment never produced a reward -> excluded
    trial(job, "d__four-4", None, "RuntimeError")
    # passed, then an environment failure -> still solved
    trial(job, "e__five-5", 1.0)
    trial(job, "e__five-5", None, "RuntimeError", name="t2")
    pool = tmp_path / "pool"
    for task, language in (("a__one-1", "go"), ("b__two-2", "go"), ("c__three-3", "rust"), ("d__four-4", "py"), ("e__five-5", "java")):
        (pool / task).mkdir(parents=True)
        (pool / task / "task.toml").write_text(f'[metadata]\ntags = ["{language}", "x"]\n')
    return job, pool


def test_each_stratum_means_what_its_name_says(baseline):
    job, pool = baseline
    task_ids, meta = arm.build([job], pool, per_stratum=10, seed=1)
    assert meta["stratum_of"] == {"a__one-1": "solved", "b__two-2": "finished", "c__three-3": "timed_out", "e__five-5": "solved"}
    assert task_ids == sorted(task_ids) and "d__four-4" not in task_ids
    assert meta["pool"] == {"scored": 4, "solved": 2, "finished": 1, "timed_out": 1}


def test_per_stratum_cap_and_language_round_robin(baseline):
    job, pool = baseline
    _, meta = arm.build([job], pool, per_stratum=1, seed=1)
    assert meta["selected"] == {"solved": 1, "finished": 1, "timed_out": 1}
    assert meta["languages"] in ({"go": 1, "java": 1, "rust": 1}, {"go": 2, "rust": 1})


def test_sampling_is_deterministic_for_a_seed(baseline):
    job, pool = baseline
    first = arm.build([job], pool, per_stratum=10, seed=7)[0]
    assert arm.build([job], pool, per_stratum=10, seed=7)[0] == first


def test_several_baseline_jobs_are_pooled(baseline, tmp_path):
    job, pool = baseline
    later = tmp_path / "later"
    trial(later, "f__six-6", 1.0)
    (pool / "f__six-6").mkdir(parents=True)
    (pool / "f__six-6" / "task.toml").write_text('[metadata]\ntags = ["py"]\n')
    _, meta = arm.build([job, later], pool, per_stratum=10, seed=1)
    assert meta["stratum_of"]["f__six-6"] == "solved"


def test_cli_writes_ids_and_meta(baseline, tmp_path):
    job, pool = baseline
    out = tmp_path / "arms" / "core"
    import subprocess, sys
    proc = subprocess.run([sys.executable, str(SCRIPT), "--baseline-jobs", str(job), "--pool-dir", str(pool),
                           "--out", str(out), "--name", "core", "--per-stratum", "2", "--seed", "3"],
                          text=True, capture_output=True)
    assert proc.returncode == 0, proc.stderr
    ids = (out / "task_ids.txt").read_text().split()
    meta = json.loads((out / "arm.meta.json").read_text())
    assert ids == sorted(meta["stratum_of"]) and meta["name"] == "core" and meta["schema"] == "legoflow.eval_arm.v1"


def test_rescue_picks_only_tasks_no_trial_ever_scored(baseline):
    job, pool = baseline
    trial(job, "d__four-4", None, "RuntimeError", name="t2")          # now tried twice, never ran
    trial(job, "g__never-7", None, "RuntimeError")
    trial(job, "g__never-7", None, "EnvironmentStartTimeoutError", name="t2")
    (pool / "g__never-7").mkdir()
    (pool / "g__never-7" / "task.toml").write_text('[metadata]\ntags = ["go"]\n')
    task_ids, meta = arm.build([job], pool, per_stratum=10, seed=1, rescue=True)
    assert task_ids == ["d__four-4", "g__never-7"] and meta["selected"] == {"env_failed": 2}
    assert meta["pool"]["env_failed"] == 2
    # without --rescue nothing changes: the unscored tasks stay out and are not counted
    assert "d__four-4" not in arm.build([job], pool, per_stratum=10, seed=1)[0]


def test_rescue_needs_more_than_one_failed_attempt(baseline):
    job, pool = baseline
    trial(job, "h__once-8", None, "RuntimeError")                    # a single failed attempt
    (pool / "h__once-8").mkdir()
    (pool / "h__once-8" / "task.toml").write_text('[metadata]\ntags = ["rust"]\n')
    task_ids, _ = arm.build([job], pool, per_stratum=10, seed=1, rescue=True)
    assert "h__once-8" not in task_ids
