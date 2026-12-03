"""scripts/rsi_round.sh: one loop round as ordered, pre-checked stages.

The driver's own job is order, preconditions and the exact command per stage, so
the block scripts stand-ins that record how they were called; only the SFT
merge runs the real script.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
BLOCKS = ("curator", "tracer", "trainer", "evaluator")

START_STUB = """#!/usr/bin/env bash
echo "$(basename "$PWD") start.sh $(env | grep -E '^(EVAL_CONFIG|TRAJGEN_CONFIG|SFT_CONFIG|LEGOFLOW_RSI_ROUND)=' | sort | tr '\\n' ' ')args=$*" >> "$RECORD"
"""
STUB_ADMIT = """#!/usr/bin/env python3
import json, os, shutil, sys
from pathlib import Path
with open(os.environ["RECORD"], "a") as fh:
    fh.write("python tracer admit_sft_records.py " + " ".join(sys.argv[1:]) + "\\n")
jobs = sys.argv[sys.argv.index("--jobs") + 1].split(",")
for job in jobs:                                   # the real one writes what it admitted; the merge then reads that
    shutil.copy2(Path("artifacts/sft_data") / job / "lf.json", Path("artifacts/sft_data") / job / "lf.admitted.json")
"""
PY_STUB = """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
with open(os.environ["RECORD"], "a") as fh:
    fh.write("python " + str(Path(__file__).resolve().parents[1].name) + " " + Path(sys.argv[0]).name + " " + " ".join(sys.argv[1:]) + "\\n")
"""


def write(path: Path, text: str, executable: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    if executable:
        path.chmod(0o755)


@pytest.fixture
def tree(tmp_path):
    """A repo skeleton: the real driver, recording stand-ins, one real merge script."""
    write(tmp_path / "scripts" / "rsi_round.sh", (REPO / "scripts" / "rsi_round.sh").read_text(), executable=True)
    for block in BLOCKS:
        write(tmp_path / "blocks" / block / "scripts" / "start.sh", START_STUB, executable=True)
    for block, name in (("curator", "apply_targeting.py"), ("curator", "select_stratified_tasks.py"),
                        ("evaluator", "build_weakness_report.py")):
        write(tmp_path / "blocks" / block / "scripts" / name, PY_STUB, executable=True)
    write(tmp_path / "blocks" / "tracer" / "scripts" / "admit_sft_records.py", STUB_ADMIT, executable=True)
    write(tmp_path / "blocks" / "tracer" / "scripts" / "build_pool_feedback.py",                        # the task bands are built by the real script
          (REPO / "blocks" / "tracer" / "scripts" / "build_pool_feedback.py").read_text())
    write(tmp_path / "scripts" / "sft_record_provenance.py", (REPO / "scripts" / "sft_record_provenance.py").read_text())
    shutil.copy2(REPO / "blocks" / "tracer" / "scripts" / "merge_sft_data.py", tmp_path / "blocks" / "tracer" / "scripts" / "merge_sft_data.py")
    shutil.copytree(REPO / "blocks" / "tracer" / "dashboard", tmp_path / "blocks" / "tracer" / "dashboard",
                    ignore=shutil.ignore_patterns("__pycache__", ".cache", "site"))
    record = tmp_path / "record.txt"
    record.write_text("")
    profile(tmp_path, "tracer", "tr", {"harbor_job": {"job_name_prefix": "tr"}})      # exists, but no job has run

    def run(stage: str, *args: str, **env: str) -> subprocess.CompletedProcess:
        full = {key: value for key, value in os.environ.items() if not key.endswith("_CONFIG")}
        full.update({"RECORD": str(record), "RSI_EVAL_CLOSING_PROFILE": "", **{k: v for k, v in env.items() if v is not None}})
        return subprocess.run(["bash", str(tmp_path / "scripts" / "rsi_round.sh"), stage, *args], env=full, capture_output=True, text=True)

    return tmp_path, run, record.read_text


def profile(tmp_path: Path, block: str, name: str, inputs: dict, outputs: dict | None = None) -> str:
    write(tmp_path / "blocks" / block / "artifacts" / "profiles" / f"{name}.yaml",
          yaml.safe_dump({"runtime_info": {"input": inputs, "output": outputs or {}}}))
    return f"artifacts/profiles/{name}.yaml"


def tracer_jobs(tmp_path: Path) -> None:
    sft = tmp_path / "blocks" / "tracer" / "artifacts" / "sft_data"
    jobs = tmp_path / "blocks" / "tracer" / "artifacts" / "jobs"
    for job, record_id in (("tr-20260101000000", "owner__repo-1"), ("tr-20260101000000-rpr1", "owner__repo-2")):
        (jobs / job).mkdir(parents=True)
        write(sft / job / "lf.json", json.dumps([{"messages": [], "_instance_id": record_id}]))
        write(jobs / job / "result.json", json.dumps({"task_name": record_id, "verifier_result": {"rewards": {"reward": 1.0}}, "finished_at": "2026-01-01T01:00:00"}))


def trained(tmp_path: Path) -> str:
    """A trainer profile whose round has already been (identity) trained."""
    # as train.sh lays it out: the receipt in the run directory, the checkpoint below it
    run_dir = tmp_path / "blocks" / "trainer" / "artifacts" / "model" / "r1"
    checkpoint = run_dir / "checkpoint-identity"
    write(run_dir / "round_receipt.json", json.dumps({"training": "identity", "instances": []}))
    value = str(checkpoint)
    trainer = profile(tmp_path, "trainer", "round001",
                      {"source": {"type": "local_lf", "lf_path": "../tracer/artifacts/sft_data/round_001/lf.json"},   # the file train.sh registers
                       "training": {"fake_train": True}},
                      {"checkpoint_path": {"value": value}})
    return trainer


def calls(record) -> list[str]:
    return [line for line in record().splitlines() if line]


def test_status_on_an_empty_round(tree):
    _, run, record = tree
    proc = run("status")
    assert proc.returncode == 0, proc.stderr
    assert [line.split()[1] for line in proc.stdout.splitlines()] == ["1", "-", "-", "-", "-", "-"] and calls(record) == []


def test_each_stage_waits_for_the_one_before(tree):
    _, run, record = tree
    for stage, missing in (("target", "weakness report"), ("pool", "directives"), ("sft", "no tracer job"),
                           ("train", "merged SFT dataset"), ("closing-eval", "set SFT_CONFIG"),
                           ("report", "set SFT_CONFIG"), ("close", "hypothesis ledger")):
        proc = run(stage, TRAJGEN_CONFIG="artifacts/profiles/tr.yaml")
        assert proc.returncode == 1 and missing in proc.stderr, (stage, proc.stderr)
    assert calls(record) == []            # nothing ran


def test_dry_run_prints_the_command_and_runs_nothing(tree):
    _, run, record = tree
    write(tree[0] / "blocks" / "evaluator" / "artifacts" / "weakness" / "weakness_report.json", "{}")
    proc = run("target", "--dry-run", RSI_GATE_FLAGS="--supply-basis sft --allow-absolute-weakness")
    assert proc.returncode == 0, proc.stderr
    assert "DRY-RUN: (cd" in proc.stdout and "apply_targeting.py --report" in proc.stdout and "--supply-basis sft --allow-absolute-weakness" in proc.stdout
    assert calls(record) == []


def test_target_then_pool(tree):
    tmp_path, run, record = tree
    write(tmp_path / "blocks" / "evaluator" / "artifacts" / "weakness" / "weakness_report.json", "{}")
    run("target", RSI_GATE_FLAGS="--allow-absolute-weakness")
    assert calls(record) == ["python curator apply_targeting.py --report " + str(tmp_path / "blocks/evaluator/artifacts/weakness/weakness_report.json")
                             + " --pool-root artifacts/swe_tasks --allow-absolute-weakness"]
    # a second target for the same round is refused once the directives exist
    directives = tmp_path / "blocks" / "curator" / "artifacts" / "targeting" / "directives_round_001.yaml"
    write(directives, "round: 1\ntarget_tags: [language:go]\n")
    again = run("target")
    assert again.returncode == 1 and "already has directives" in again.stderr
    # the pool needs the frozen split
    split = tmp_path / "blocks" / "evaluator" / "artifacts" / "eval_split" / "eval_task_ids.txt"
    assert "frozen eval split" in run("pool").stderr
    write(split, "owner__repo-9\n")
    run("pool", RSI_POOL_COUNT="12")
    assert calls(record)[-1].endswith(f"select_stratified_tasks.py --plan {directives} --exclude-ids {split} --exclude-level repo --count 12 "
                                      f"--out {tmp_path}/blocks/curator/artifacts/targeting/pool_round_001")


def test_pool_selects_by_the_task_bands_once_tracer_has_written_them(tree):
    """What the rollouts showed about each task (frontier, impossible, invalid) steers the pool as soon as
    Tracer has written its bands; until then every task is selected as if it had never been rolled out."""
    tmp_path, run, record = tree
    directives = tmp_path / "blocks" / "curator" / "artifacts" / "targeting" / "directives_round_001.yaml"
    write(directives, "round: 1\ntarget_tags: [language:go]\n")
    write(tmp_path / "blocks" / "evaluator" / "artifacts" / "eval_split" / "eval_task_ids.txt", "owner__repo-9\n")
    bands = tmp_path / "blocks" / "tracer" / "artifacts" / "pool_feedback" / "frontier_bands.json"
    assert run("pool").returncode == 0 and "--bands" not in calls(record)[-1]
    write(bands, json.dumps({"bands": {}}))
    assert run("pool").returncode == 0 and calls(record)[-1].endswith(f"--out {tmp_path}/blocks/curator/artifacts/targeting/pool_round_001 --bands {bands}")
    bands.unlink()
    assert run("pool", RSI_FRONTIER_BANDS=str(directives)).returncode == 0 and calls(record)[-1].endswith(f"--bands {directives}")


def test_rollout_must_target_this_rounds_pool(tree):
    tmp_path, run, record = tree
    pool = tmp_path / "blocks" / "curator" / "artifacts" / "targeting" / "pool_round_001"
    elsewhere = profile(tmp_path, "tracer", "elsewhere", {"task_source": {"stratified_dataset_dir": "../curator/artifacts/stratified_swe_tasks"}})
    write(pool / "verifiable_tasks.txt", "owner__repo-1\n")
    proc = run("rollout", TRAJGEN_CONFIG=elsewhere)
    assert proc.returncode == 1 and "not on this round's pool" in proc.stderr and calls(record) == []
    right = profile(tmp_path, "tracer", "onpool", {"task_source": {"stratified_dataset_dir": "../curator/artifacts/targeting/pool_round_001"}})
    run("rollout", TRAJGEN_CONFIG=right)
    assert calls(record) == [f"tracer start.sh TRAJGEN_CONFIG={tmp_path}/blocks/tracer/{right} args="]


def test_sft_merges_two_scaffolds_that_have_no_repair_pass(tree):
    """A main job without a repair pass used to be listed twice and the merger refused the duplicates."""
    tmp_path, run, record = tree
    jobs = tmp_path / "blocks" / "tracer" / "artifacts" / "jobs"
    sft = tmp_path / "blocks" / "tracer" / "artifacts" / "sft_data"
    for job, record_id in (("cc-20260101000000", "owner__repo-cc"), ("oc-20260101000000", "owner__repo-oc")):
        (jobs / job).mkdir(parents=True)
        write(sft / job / "lf.json", json.dumps([{"messages": [], "_instance_id": record_id}]))
        write(jobs / job / "result.json", json.dumps({"finished_at": "2026-01-01T01:00:00"}))
    proc = run("sft", TRAJGEN_CONFIG=profile(tmp_path, "tracer", "noprefix", {}),
               RSI_TRACER_JOBS="cc-20260101000000,oc-20260101000000")
    assert proc.returncode == 0, proc.stderr
    merged = tmp_path / "blocks" / "tracer" / "artifacts" / "sft_data" / "round_001" / "lf.json"
    assert sorted(record_["_instance_id"] for record_ in json.loads(merged.read_text())) == ["owner__repo-cc", "owner__repo-oc"]


def test_sft_waits_for_a_rollout_that_is_still_running(tree):
    """Harbor retries a failed trial for up to three agent budgets; a merge before that leaves the later trials out."""
    tmp_path, run, record = tree
    tracer_jobs(tmp_path)
    jobs = tmp_path / "blocks" / "tracer" / "artifacts" / "jobs"
    write(jobs / "tr-20260101000000" / "result.json", json.dumps({"finished_at": None}))        # still retrying
    merged = tmp_path / "blocks" / "tracer" / "artifacts" / "sft_data" / "round_001" / "lf.json"
    env = {"TRAJGEN_CONFIG": profile(tmp_path, "tracer", "noprefix", {}), "RSI_TRACER_JOBS": "tr-20260101000000"}
    proc = run("sft", **env)
    assert proc.returncode != 0 and "tr-20260101000000 is still running" in proc.stderr
    assert not merged.exists() and record() == ""
    proc = run("sft", RSI_ROLLOUT_CUTOFF="two third attempts of tasks that failed twice at the turn cap", **env)
    assert proc.returncode == 0, proc.stderr
    assert "rollout cut off while tr-20260101000000 is still running: two third attempts" in proc.stdout
    assert len(json.loads(merged.read_text())) == 2


def test_sft_counts_a_record_under_the_scaffold_its_converter_wrote(tree):
    """The Claude Code converter labels its records "claudecode"; the merger used to file them as unknown."""
    tmp_path, run, record = tree
    jobs = tmp_path / "blocks" / "tracer" / "artifacts" / "jobs"
    sft = tmp_path / "blocks" / "tracer" / "artifacts" / "sft_data"
    (jobs / "cc-20260101000000").mkdir(parents=True)
    write(sft / "cc-20260101000000" / "lf.json", json.dumps([{"messages": [], "_instance_id": "owner__repo-1", "_score": {"scaffold": "claudecode"}}]))
    write(jobs / "cc-20260101000000" / "result.json", json.dumps({"finished_at": "2026-01-01T01:00:00"}))
    proc = run("sft", TRAJGEN_CONFIG=profile(tmp_path, "tracer", "noprefix", {}), RSI_TRACER_JOBS="cc-20260101000000")
    assert proc.returncode == 0, proc.stderr
    assert json.loads((sft / "round_001" / "merge_manifest.json").read_text())["per_scaffold_counts"] == {"claude_code": 1}


def test_sft_merges_every_scaffold_and_repair_pass(tree):
    tmp_path, run, record = tree
    tracer_jobs(tmp_path)
    tr = profile(tmp_path, "tracer", "tr", {"harbor_job": {"job_name_prefix": "tr"}})
    proc = run("sft", TRAJGEN_CONFIG=tr, RSI_SFT_PER_TASK_CAP="1")
    assert proc.returncode == 0, proc.stderr
    merged = tmp_path / "blocks" / "tracer" / "artifacts" / "sft_data" / "round_001" / "lf.json"
    assert sorted(record_["_instance_id"] for record_ in json.loads(merged.read_text())) == ["owner__repo-1", "owner__repo-2"]
    merged_jobs = json.loads((merged.parent / "merge_manifest.json").read_text())["jobs"]
    assert sorted(merged_jobs) == ["tr-20260101000000", "tr-20260101000000-rpr1"]
    # RSI_TRACER_JOBS names the jobs when the profile has no prefix
    (tmp_path / "blocks" / "tracer" / "artifacts" / "sft_data" / "round_001").rename(tmp_path / "moved")
    run("sft", TRAJGEN_CONFIG=profile(tmp_path, "tracer", "noprefix", {}), RSI_TRACER_JOBS="tr-20260101000000")
    assert merged.is_file()


def test_sft_judges_every_record_against_the_trainers_cutoff_before_merging(tree):
    """By default the judgement is only recorded and the merge takes every converted record; `apply` lets
    only the admitted ones through, with the Trainer's own template and cutoff read from its profile."""
    tmp_path, run, record = tree
    tracer_jobs(tmp_path)
    tr = profile(tmp_path, "tracer", "tr", {"harbor_job": {"job_name_prefix": "tr"}})
    trainer = profile(tmp_path, "trainer", "round001", {"training": {"cutoff_len": 4096, "template": "qwen3_5"},
                                                       "model": {"model_name_or_path": "qwen/tiny-base"}})
    env = {"TRAJGEN_CONFIG": tr, "SFT_CONFIG": trainer}

    assert run("sft", **env).returncode == 0
    admit = next(line for line in calls(record) if "admit_sft_records.py" in line)
    assert "--mode shadow" in admit and "--cutoff-len 4096 --template qwen3_5" in admit
    assert "--tokenizer qwen/tiny-base" in admit                         # the records are measured with the student's own tokenizer
    assert "--jobs tr-20260101000000,tr-20260101000000-rpr1" in admit
    merged = tmp_path / "blocks" / "tracer" / "artifacts" / "sft_data" / "round_001"
    assert json.loads((merged / "merge_manifest.json").read_text())["admitted"] is False       # every converted record

    merged.rename(tmp_path / "moved-shadow")
    assert run("sft", RSI_RECORD_ADMISSION="apply", **env).returncode == 0
    assert "--mode apply" in [line for line in calls(record) if "admit_sft_records.py" in line][-1]
    assert json.loads((merged / "merge_manifest.json").read_text())["admitted"] is True        # only what passed

    merged.rename(tmp_path / "moved-apply")
    before = len(calls(record))
    assert run("sft", RSI_RECORD_ADMISSION="off", **env).returncode == 0
    assert not any("admit_sft_records.py" in line for line in calls(record)[before:])
    bad = run("sft", RSI_RECORD_ADMISSION="enforce", **env)
    assert bad.returncode != 0 and "RSI_RECORD_ADMISSION must be off, shadow or apply" in bad.stderr


def test_sft_refuses_a_trainer_profile_the_admission_cannot_stand_in_for(tree):
    """mask_history and train_on_prompt change what the Trainer keeps of a record; the admission models neither."""
    tmp_path, run, record = tree
    tracer_jobs(tmp_path)
    tr = profile(tmp_path, "tracer", "tr", {"harbor_job": {"job_name_prefix": "tr"}})
    for key in ("mask_history", "train_on_prompt"):
        trainer = profile(tmp_path, "trainer", "masked", {"training": {key: True}})
        proc = run("sft", TRAJGEN_CONFIG=tr, SFT_CONFIG=trainer)
        assert proc.returncode != 0 and key in proc.stderr, proc.stderr
    assert not any("admit_sft_records.py" in line or "merge_sft_data.py" in line for line in calls(record))


def test_sft_bands_the_tasks_over_this_round_s_jobs_and_earlier_ones(tree):
    """What the rollouts showed about each task is the Tracer's message to the Curator; the pool stage reads it."""
    tmp_path, run, record = tree
    tracer_jobs(tmp_path)
    tr = profile(tmp_path, "tracer", "tr", {"harbor_job": {"job_name_prefix": "tr"}})
    for job, task in (("tr-20260101000000", "owner__repo-1"), ("tr-20260101000000-rpr1", "owner__repo-2")):    # solved in both of its trials
        for trial in ("abcdef1", "ghijkl2"):
            write(tmp_path / "blocks" / "tracer" / "artifacts" / "jobs" / job / f"{task}__{trial}" / "result.json",
                  json.dumps({"task_name": task, "verifier_result": {"rewards": {"reward": 1.0}}}))
    proc = run("sft", TRAJGEN_CONFIG=tr, RSI_RECORD_ADMISSION="off")
    assert proc.returncode == 0, proc.stderr
    bands = tmp_path / "blocks" / "tracer" / "artifacts" / "pool_feedback" / "frontier_bands.json"
    assert bands.is_file(), proc.stdout + proc.stderr
    report = json.loads(bands.read_text())
    assert sorted(Path(job).name for job in report["jobs"]) == ["tr-20260101000000", "tr-20260101000000-rpr1"]
    assert {task: entry["band"] for task, entry in report["bands"].items()} == {"owner__repo-1": "saturated", "owner__repo-2": "saturated"}


def test_train_takes_only_this_rounds_dataset(tree):
    tmp_path, run, record = tree
    merged = tmp_path / "blocks" / "tracer" / "artifacts" / "sft_data" / "round_001" / "lf.json"
    write(merged, json.dumps([{"messages": [], "_instance_id": "owner__repo-1"}]))
    wrong = profile(tmp_path, "trainer", "other", {"source": {"type": "local_lf", "lf_path": "../tracer/artifacts/sft_data/round_002"}})
    assert "does not train on this round's dataset" in run("train", SFT_CONFIG=wrong).stderr
    hub = profile(tmp_path, "trainer", "hub", {"source": {"type": "hf_lf"}})
    assert "source.type local_lf" in run("train", SFT_CONFIG=hub).stderr
    run("train", SFT_CONFIG=trained(tmp_path))
    assert calls(record) == [f"trainer start.sh LEGOFLOW_RSI_ROUND=1 SFT_CONFIG={tmp_path}/blocks/trainer/artifacts/profiles/round001.yaml args="]
    folder = profile(tmp_path, "trainer", "folder", {"source": {"type": "local_lf", "lf_path": "../tracer/artifacts/sft_data/round_001"}})   # the directory is accepted too
    run("train", SFT_CONFIG=folder)


def test_closing_eval_and_report_follow_the_trained_checkpoint(tree):
    tmp_path, run, record = tree
    trainer = trained(tmp_path)
    checkpoint = tmp_path / "blocks" / "trainer" / "artifacts" / "model" / "r1" / "checkpoint-identity"
    stale = profile(tmp_path, "evaluator", "stale", {"local_model_serving": {"from_trainer_checkpoint": "/old/checkpoint"}})
    assert "from_trainer_checkpoint" in run("closing-eval", SFT_CONFIG=trainer, RSI_EVAL_CLOSING_PROFILE=stale).stderr
    closing = profile(tmp_path, "evaluator", "closing", {"local_model_serving": {"from_trainer_checkpoint": str(checkpoint)},
                                                         "harbor_job": {"job_name_prefix": "closing"}})
    run("closing-eval", SFT_CONFIG=trainer, RSI_EVAL_CLOSING_PROFILE=closing)
    assert calls(record) == [f"evaluator start.sh EVAL_CONFIG={tmp_path}/blocks/evaluator/{closing} SFT_CONFIG=artifacts/profiles/round001.yaml args="]

    # the report reads the finished closing jobs and keys the measurement to the receipt
    assert "no finished closing-eval job" in run("report", SFT_CONFIG=trainer, RSI_EVAL_CLOSING_PROFILE=closing).stderr
    jobs = tmp_path / "blocks" / "evaluator" / "artifacts" / "jobs"
    for job in ("closing-20260101000000", "closing-20260101000000-rpr1", "closing-20260101000001"):
        (jobs / job).mkdir(parents=True)
        write(jobs / job / "config.yaml", yaml.safe_dump({"runtime_info": {"input": {"task_source": {"dataset_name": "legoflow-core60"}}}}))
    # Harbor writes a job's result.json when its first trial finishes; only finished_at ends it
    write(jobs / "closing-20260101000000" / "result.json", json.dumps({"finished_at": "2026-01-01T01:00:00"}))
    write(jobs / "closing-20260101000000-rpr1" / "result.json", json.dumps({"finished_at": "2026-01-01T02:00:00"}))
    (jobs / "closing-20260101000002").mkdir()
    write(jobs / "closing-20260101000002" / "result.json", json.dumps({"finished_at": None}))     # still running
    write(tmp_path / "blocks" / "curator" / "artifacts" / "targeting" / "directives_round_001.yaml", "round: 1\n")
    proc = run("report", SFT_CONFIG=trainer, RSI_EVAL_CLOSING_PROFILE=closing)
    assert proc.returncode == 0, proc.stderr
    call = calls(record)[-1]
    assert f"--jobs {jobs}/closing-20260101000000 {jobs}/closing-20260101000000-rpr1 --dataset legoflow-core60" in call
    assert f"--receipt {checkpoint.parent}/round_receipt.json" in call and "--prev-directives" in call
    assert "20260101000001" not in call and "20260101000002" not in call
    # job names given by hand resolve under the jobs directory; an unfinished one is refused
    run("report", SFT_CONFIG=trainer, RSI_EVAL_CLOSING_PROFILE=closing, RSI_EVAL_CLOSING_JOBS="closing-20260101000000")
    assert f"--jobs {jobs}/closing-20260101000000 --dataset" in calls(record)[-1]
    unfinished = run("report", SFT_CONFIG=trainer, RSI_EVAL_CLOSING_PROFILE=closing, RSI_EVAL_CLOSING_JOBS="closing-20260101000001")
    assert unfinished.returncode == 1 and "has not finished" in unfinished.stderr


def test_closing_eval_and_report_take_a_child_of_a_fork_with_its_own_checkpoint_and_receipt(tree):
    """What the fork stage prints for a trained child names its checkpoint and its own receipt; with those the two
    stages need no trainer profile, and a profile that points at another checkpoint is still refused."""
    tmp_path, run, record = tree
    child = tmp_path / "blocks" / "trainer" / "artifacts" / "model" / "forks" / "round_002" / "active" / "training"
    write(child / "round_receipt.json", json.dumps({"round": 2, "checkpoint_sha256": "a" * 64}))
    closing = profile(tmp_path, "evaluator", "closing-active",
                      {"local_model_serving": {"from_trainer_checkpoint": str(child)}, "harbor_job": {"job_name_prefix": "closing-active"}})
    variables = {"RSI_EVAL_CLOSING_PROFILE": closing, "RSI_EVAL_EXPECTED_CHECKPOINT": str(child),
                 "RSI_ROUND_RECEIPT": str(child / "round_receipt.json")}
    run("closing-eval", **variables)
    assert calls(record) == [f"evaluator start.sh EVAL_CONFIG={tmp_path}/blocks/evaluator/{closing} args="]     # no SFT_CONFIG asked for
    elsewhere = profile(tmp_path, "evaluator", "elsewhere", {"local_model_serving": {"from_trainer_checkpoint": "/elsewhere"}})
    assert "set local_model_serving.from_trainer_checkpoint" in run("closing-eval", **{**variables, "RSI_EVAL_CLOSING_PROFILE": elsewhere}).stderr
    without = {key: value for key, value in variables.items() if key != "RSI_ROUND_RECEIPT"}
    assert "set RSI_ROUND_RECEIPT" in run("report", **without).stderr
    job = tmp_path / "blocks" / "evaluator" / "artifacts" / "jobs" / "closing-active-20260101000000"
    write(job / "config.yaml", yaml.safe_dump({"runtime_info": {"input": {"task_source": {"dataset_name": "legoflow-core60"}}}}))
    write(job / "result.json", json.dumps({"finished_at": "2026-01-01T01:00:00"}))
    proc = run("report", **variables)
    assert proc.returncode == 0, proc.stderr
    call = calls(record)[-1]
    assert f"--jobs {job} --dataset legoflow-core60" in call and f"--receipt {child}/round_receipt.json" in call


def test_report_waits_for_a_repair_pass_of_the_closing_eval(tree):
    """A report is written once per checkpoint and set of jobs; one written while a repair pass
    still runs would be followed by a second, and the curator would read the gap as progress."""
    tmp_path, run, record = tree
    trainer = trained(tmp_path)
    closing = profile(tmp_path, "evaluator", "closing", {"local_model_serving": {"from_trainer_checkpoint": str(tmp_path / "blocks/trainer/artifacts/model/r1/checkpoint-identity")},
                                                         "harbor_job": {"job_name_prefix": "closing"}})
    jobs = tmp_path / "blocks" / "evaluator" / "artifacts" / "jobs"
    for job in ("closing-20260101000000", "closing-20260101000000-rpr1"):
        (jobs / job).mkdir(parents=True)
        write(jobs / job / "config.yaml", yaml.safe_dump({"runtime_info": {"input": {"task_source": {"dataset_name": "legoflow-core60"}}}}))
    write(jobs / "closing-20260101000000" / "result.json", json.dumps({"finished_at": "2026-01-01T01:00:00"}))
    write(jobs / "closing-20260101000000-rpr1" / "result.json", json.dumps({"finished_at": None}))

    proc = run("report", SFT_CONFIG=trainer, RSI_EVAL_CLOSING_PROFILE=closing)
    assert proc.returncode != 0 and "repair pass closing-20260101000000-rpr1 of the closing eval is still running" in proc.stderr
    assert record() == ""

    write(jobs / "closing-20260101000000-rpr1" / "result.json", json.dumps({"finished_at": "2026-01-01T02:00:00"}))
    assert run("report", SFT_CONFIG=trainer, RSI_EVAL_CLOSING_PROFILE=closing).returncode == 0
    assert "closing-20260101000000-rpr1" in calls(record)[0]           # both jobs go to the one report


def test_close_records_the_audit_note_then_the_verdict(tree):
    tmp_path, run, record = tree
    write(tmp_path / "blocks" / "curator" / "artifacts" / "targeting" / "hypothesis_ledger.yaml", "- round: 1\n")
    write(tmp_path / "blocks" / "evaluator" / "artifacts" / "weakness" / "weakness_report.json", "{}")
    run("close", RSI_AUDIT_NOTE="closing eval covers 60 of 500 tasks")
    assert len(calls(record)) == 2
    assert "--record-audit --round 1 --audit-outcome applied --audit-note closing eval covers 60 of 500 tasks" in calls(record)[0]
    assert calls(record)[1].endswith(f"--close-round --round 1 --new-report {tmp_path}/blocks/evaluator/artifacts/weakness/weakness_report.json")


def test_status_reads_what_the_round_left(tree):
    tmp_path, run, record = tree
    write(tmp_path / "blocks" / "curator" / "artifacts" / "targeting" / "directives_round_001.yaml", "round: 1\n")
    write(tmp_path / "blocks" / "curator" / "artifacts" / "targeting" / "hypothesis_ledger.yaml",
          yaml.safe_dump([{"round": 1, "verdict": None}]))
    write(tmp_path / "blocks" / "curator" / "artifacts" / "targeting" / "pool_round_001" / "verifiable_tasks.txt", "a\nb\nc\n")
    write(tmp_path / "blocks" / "tracer" / "artifacts" / "sft_data" / "round_001" / "lf.json", json.dumps([{}, {}, {}, {}]))
    proc = run("status", SFT_CONFIG=trained(tmp_path))
    lines = proc.stdout.splitlines()
    assert "target:" in lines[2] and lines[2].endswith("done, ledger open")
    assert lines[3].endswith("3 tasks") and lines[4].endswith("4 records") and "receipt for" in lines[5]
