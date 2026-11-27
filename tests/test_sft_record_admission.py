"""Record admission between conversion and merge: the tracer script that runs the table, and the merge reading its result."""

from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "tests"))
from test_lf_supervised_view import CharTokenizer, a_record  # noqa: E402,F401


def load(path: Path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(spec.name, module)
    spec.loader.exec_module(module)
    return module


admission = load(REPO / "blocks/tracer/scripts/admit_sft_records.py")


def records() -> list[dict]:
    return [{"messages": a_record(units=1), "_instance_id": "owner__repo-1", "_score": {"composite_score": 0.9}},
            {"messages": a_record(units=6, answer="EDIT", size=200), "_instance_id": "owner__repo-2", "_score": {"composite_score": 0.8}}]


def test_the_table_is_written_for_every_job_and_in_apply_mode_so_are_the_admitted_records(tmp_path):
    sft_root, jobs_root = tmp_path / "sft_data", tmp_path / "jobs"
    (sft_root / "j1").mkdir(parents=True)
    (sft_root / "j1" / "lf.json").write_text(json.dumps(records()))
    for record in records():                       # each record has its solved trial, with the patch it left behind
        trial = jobs_root / "j1" / f"{record['_instance_id'][:30]}__abcdef1"
        (trial / "artifacts").mkdir(parents=True)
        (trial / "artifacts" / "predict_patch.diff").write_text("+int b;\n")
        (trial / "result.json").write_text(json.dumps({"task_name": record["_instance_id"], "verifier_result": {"rewards": {"reward": 1.0}}}))

    totals = admission.run(["j1"], mode="shadow", cutoff_len=900, tokenizer=CharTokenizer(), sft_root=sft_root, jobs_root=jobs_root)
    assert totals == {"input": 2, "use": 1, "repair": 1, "reject": 0, "regenerate": 0}
    table = json.loads((sft_root / "j1" / "admission.json").read_text())
    assert table["mode"] == "shadow" and table["cutoff_len"] == 900
    assert [(row["instance"], row["action"]) for row in table["records"]] == [("owner__repo-1", "use"), ("owner__repo-2", "repair")]
    assert not (sft_root / "j1" / "lf.admitted.json").exists()             # shadow decides and records; it changes nothing

    admission.run(["j1"], mode="apply", cutoff_len=900, tokenizer=CharTokenizer(), sft_root=sft_root, jobs_root=jobs_root)
    admitted = json.loads((sft_root / "j1" / "lf.admitted.json").read_text())
    assert [record["_instance_id"] for record in admitted] == ["owner__repo-1", "owner__repo-2"]
    assert "_admission" not in admitted[0] and admitted[1]["_admission"]["repair"] == "tail_window"
    assert json.loads((sft_root / "j1" / "admission.json").read_text())["mode"] == "apply"


def test_the_merge_reads_the_admitted_records_only_when_asked(tmp_path):
    block = tmp_path / "blocks" / "tracer"
    (block / "scripts").mkdir(parents=True)
    shutil.copy2(REPO / "blocks/tracer/scripts/merge_sft_data.py", block / "scripts")
    shutil.copytree(REPO / "blocks/tracer/dashboard", block / "dashboard", ignore=shutil.ignore_patterns("__pycache__", ".cache", "site"))
    (block / "artifacts/sft_data/j1").mkdir(parents=True)
    original, kept = {"messages": [], "_instance_id": "owner__repo-a"}, {"messages": [], "_instance_id": "owner__repo-b"}
    (block / "artifacts/sft_data/j1/lf.json").write_text(json.dumps([original, kept]))
    out = block / "artifacts/sft_data/merged"

    def merge(*flags):
        return subprocess.run([sys.executable, str(block / "scripts/merge_sft_data.py"), "--jobs", "j1", "--out-dir", str(out), *flags],
                              cwd=block, capture_output=True, text=True)

    assert merge().returncode == 0 and len(json.loads((out / "lf.json").read_text())) == 2      # the default: everything converted
    (block / "artifacts/sft_data/j1/lf.admitted.json").write_text(json.dumps([kept]))
    assert merge("--admitted").returncode == 0
    assert [record["_instance_id"] for record in json.loads((out / "lf.json").read_text())] == ["owner__repo-b"]

    (block / "artifacts/sft_data/j2").mkdir()
    (block / "artifacts/sft_data/j2/lf.json").write_text(json.dumps([original]))
    missing = subprocess.run([sys.executable, str(block / "scripts/merge_sft_data.py"), "--jobs", "j1,j2", "--out-dir", str(out), "--admitted"],
                             cwd=block, capture_output=True, text=True)
    assert missing.returncode != 0 and "j2" in missing.stderr and "admit_sft_records.py" in missing.stderr


def test_the_script_finds_its_own_block_the_repository_scripts_and_the_trainer_tokenizer_env():
    """In a fresh interpreter, so that a module another test loaded cannot stand in for a wrong path."""
    code = ("import importlib.util, sys; spec = importlib.util.spec_from_file_location('admission', sys.argv[1]); "
            "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m); "
            "print(m.ROOT_DIR); print(m.view.__file__); print(m.DEFAULT_SFT_ROOT); print(m.DEFAULT_JOBS_ROOT); print(m.CRAFTER_PYTHON.parent.parent.name)")
    out = subprocess.run([sys.executable, "-c", code, str(REPO / "blocks/tracer/scripts/admit_sft_records.py")], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    root, view_file, sft_root, jobs_root, env = out.stdout.splitlines()
    assert Path(root) == REPO and Path(view_file) == REPO / "scripts/lf_supervised_view.py"
    assert Path(sft_root) == REPO / "blocks/tracer/artifacts/sft_data" and Path(jobs_root) == REPO / "blocks/tracer/artifacts/jobs"
    assert env == "legoflow-trace-crafter-uv"
