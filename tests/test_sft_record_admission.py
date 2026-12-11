"""Record admission between conversion and merge: the tracer script that runs the table, and the merge reading its result."""

from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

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


EDIT_CALL = "<tool_call>\n<function=Edit>\n<parameter=file_path>a.c\n</parameter>\n</function>\n</tool_call>"


def records() -> list[dict]:
    """Two solved records that each make an edit: one that fits the cutoff, one that does not."""
    def edited(units: int) -> list[dict]:
        messages = a_record(units=units, answer="EDIT" if units > 1 else "ANSWER")
        for message in messages:
            if message.get("role") == "assistant":
                message["content"] += EDIT_CALL
        return messages
    return [{"messages": edited(1), "_instance_id": "owner__repo-1", "_score": {"composite_score": 0.9}},
            {"messages": edited(6), "_instance_id": "owner__repo-2", "_score": {"composite_score": 0.8}}]


def test_the_table_is_written_for_every_job_and_in_apply_mode_so_are_the_admitted_records(tmp_path):
    sft_root, jobs_root = tmp_path / "sft_data", tmp_path / "jobs"
    (sft_root / "j1").mkdir(parents=True)
    (sft_root / "j1" / "lf.json").write_text(json.dumps(records()))
    for record in records():                       # each record has its solved trial, with its transcript and the patch it left behind
        trial = jobs_root / "j1" / f"{record['_instance_id'][:30]}__abcdef1"
        (trial / "artifacts").mkdir(parents=True)
        (trial / "agent").mkdir()
        calls = [{"type": "tool_use", "id": "c0", "name": "Edit", "input": {"file_path": "a.c"}}]
        (trial / "agent" / "claude-code.txt").write_text("\n".join(json.dumps(event) for event in [
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "an edit"}] + calls}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "c0", "content": "ok"}]}}]) + "\n")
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


def a_trial(job: Path, task: str, calls: list[tuple[str, dict]], refused: set[int] = frozenset()) -> Path:
    """A solved Claude Code trial: its transcript, its final patch, its result."""
    trial = job / f"{task[:30]}__abcdef1"
    (trial / "agent").mkdir(parents=True)
    lines = [json.dumps({"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": f"toolu_{index:02d}", "name": name, "input": input_}]}}) for index, (name, input_) in enumerate(calls)]
    lines.append(json.dumps({"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": f"toolu_{index:02d}", "content": "<tool_use_error>File has not been read yet." if index in refused else "ok"}
        for index in range(len(calls))]}}))
    (trial / "agent" / "claude-code.txt").write_text("\n".join(lines) + "\n")
    (trial / "artifacts").mkdir()
    (trial / "artifacts" / "predict_patch.diff").write_text("+int b;\n")
    (trial / "result.json").write_text(json.dumps({"task_name": task, "verifier_result": {"rewards": {"reward": 1.0}}}))
    return trial


def text_call(name: str, **parameters) -> str:
    return "<tool_call>\n<function=" + name + ">" + "".join(f"\n<parameter={key}>\n{value}\n</parameter>" for key, value in parameters.items()) + "\n</function>\n</tool_call>"


def a_lost_edits_case(tmp_path: Path) -> tuple[Path, Path, dict]:
    """A record that lost two edits the agent made alongside one that was refused."""
    sft_root, jobs_root = tmp_path / "sft_data", tmp_path / "jobs"
    (sft_root / "j1").mkdir(parents=True)
    task = "owner__repo-1"
    a_trial(jobs_root / "j1", task, [("Edit", {"file_path": "a.c", "new_string": "x"}), ("Edit", {"file_path": "b.c", "new_string": "y"}),
                                      ("Edit", {"file_path": "c.c", "new_string": "z"})], refused={0})
    record = {"messages": [{"role": "system", "content": "S"}, {"role": "user", "content": "q"}, {"role": "assistant", "content": "<think>t</think>Done."}],
              "_instance_id": task, "_agent_type": "main", "_score": {}}
    (sft_root / "j1" / "lf.json").write_text(json.dumps([record]))
    return sft_root, jobs_root, record


def test_a_record_that_lost_edits_stays_rejected_when_it_cannot_be_converted_again(tmp_path):
    sft_root, jobs_root, _ = a_lost_edits_case(tmp_path)
    totals = admission.run(["j1"], mode="apply", cutoff_len=10_000, tokenizer=CharTokenizer(), sft_root=sft_root, jobs_root=jobs_root)
    assert totals == {"input": 1, "use": 0, "repair": 0, "reject": 1, "regenerate": 0}
    row = json.loads((sft_root / "j1" / "admission.json").read_text())["records"][0]
    assert (row["action"], row["reason"], row["fidelity"]["verdict"]) == ("reject", "lost_edits", "lost_edits")
    assert Path(row["trial"]) == jobs_root / "j1" / "owner__repo-1__abcdef1"


def test_a_record_that_lost_edits_is_converted_again_and_then_admitted(tmp_path):
    pytest.importorskip("legoflow_trace_crafter")
    sft_root, jobs_root, record = a_lost_edits_case(tmp_path)
    trial = jobs_root / "j1" / "owner__repo-1__abcdef1"
    # what the proxy logged: the agent's batch of three edits, one refused, and its final answer
    edit = {"type": "function", "function": {"name": "Edit", "parameters": {"type": "object", "properties": {"file_path": {"type": "string"}, "new_string": {"type": "string"}}}}}
    request = {"model": "m", "tools": [edit], "messages": [
        {"role": "user", "content": [{"type": "text", "text": "q"}]},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_00", "name": "Edit", "input": {"file_path": "a.c", "new_string": "x"}},
                                          {"type": "tool_use", "id": "toolu_01", "name": "Edit", "input": {"file_path": "b.c", "new_string": "y"}},
                                          {"type": "tool_use", "id": "toolu_02", "name": "Edit", "input": {"file_path": "c.c", "new_string": "z"}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_00", "is_error": True, "content": "<tool_use_error>File has not been read yet."},
                                     {"type": "tool_result", "tool_use_id": "toolu_01", "content": "b.c updated"}, {"type": "tool_result", "tool_use_id": "toolu_02", "content": "c.c updated"}]}]}
    (trial / "agent" / "litellm-trajectory.jsonl").write_text(json.dumps(
        {"request_time": 2, "success": True, "request_body": request, "response_body": {"choices": [{"message": {"role": "assistant", "content": "Done."}}]}}) + "\n")
    totals = admission.run(["j1"], mode="apply", cutoff_len=10_000, tokenizer=CharTokenizer(), sft_root=sft_root, jobs_root=jobs_root)
    assert totals == {"input": 1, "use": 1, "repair": 0, "reject": 0, "regenerate": 0}
    admitted = json.loads((sft_root / "j1" / "lf.admitted.json").read_text())[0]
    text = json.dumps(admitted["messages"])
    assert "b.c" in text and "c.c" in text and "a.c" not in text
    assert admitted["_admission"]["repair"] == "reconverted" and admitted["_admission"]["fidelity_before"]["verdict"] == "lost_edits"
    assert admitted["_instance_id"] == "owner__repo-1"
    row = json.loads((sft_root / "j1" / "admission.json").read_text())["records"][0]
    assert (row["action"], row["fidelity"]["verdict"]) == ("use", "exact")
    assert Path(row["trial"]) == trial and admitted["_admission"]["original_sha256"] == admission.view.digest(json.dumps(record["messages"], sort_keys=True))


def test_bookkeeping_of_a_reconversion_follows_the_record_not_its_instance_id(tmp_path):
    """Two records of one task sit in one file; only the one that lost edits is converted again."""
    pytest.importorskip("legoflow_trace_crafter")
    sft_root, jobs_root, record = a_lost_edits_case(tmp_path)
    trial = jobs_root / "j1" / "owner__repo-1__abcdef1"
    calls = [c for m in (Path(trial) / "agent" / "claude-code.txt").read_text().splitlines() for c in []]
    whole = {"messages": [{"role": "system", "content": "S"}, {"role": "user", "content": "q"},
                          {"role": "assistant", "content": "<think>t</think>" + text_call("Edit", file_path="b.c", new_string="y")
                                                           + text_call("Edit", file_path="c.c", new_string="z").replace("</tool_call>", "</tool_call>", 1) + text_call("Edit", file_path="c.c", new_string="z")},
                          {"role": "assistant", "content": "<think>t</think>Done."}],
             "_instance_id": "owner__repo-1", "_agent_type": "main", "_score": {}}
    # `whole` reproduces the two calls that ran: a record that is fine as it is
    whole["messages"][2]["content"] = "<think>t</think>" + text_call("Edit", file_path="b.c", new_string="y") + text_call("Edit", file_path="c.c", new_string="z")
    whole["messages"] = whole["messages"][:3] + [{"role": "user", "content": "<tool_response>\nok\n</tool_response>"}, whole["messages"][3]]
    (sft_root / "j1" / "lf.json").write_text(json.dumps([whole, record]))
    edit = {"type": "function", "function": {"name": "Edit", "parameters": {"type": "object", "properties": {"file_path": {"type": "string"}, "new_string": {"type": "string"}}}}}
    request = {"model": "m", "tools": [edit], "messages": [
        {"role": "user", "content": [{"type": "text", "text": "q"}]},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_01", "name": "Edit", "input": {"file_path": "b.c", "new_string": "y"}},
                                          {"type": "tool_use", "id": "toolu_02", "name": "Edit", "input": {"file_path": "c.c", "new_string": "z"}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_01", "content": "b.c updated"}, {"type": "tool_result", "tool_use_id": "toolu_02", "content": "c.c updated"}]}]}
    (trial / "agent" / "litellm-trajectory.jsonl").write_text(json.dumps(
        {"request_time": 2, "success": True, "request_body": request, "response_body": {"choices": [{"message": {"role": "assistant", "content": "Done."}}]}}) + "\n")
    assert admission.run(["j1"], mode="apply", cutoff_len=10_000, tokenizer=CharTokenizer(), sft_root=sft_root, jobs_root=jobs_root) == {
        "input": 2, "use": 2, "repair": 0, "reject": 0, "regenerate": 0}
    admitted = json.loads((sft_root / "j1" / "lf.admitted.json").read_text())
    assert [record_.get("_admission", {}).get("reconverted") for record_ in admitted] == [None, True]
    assert [row.get("converted_again") for row in json.loads((sft_root / "j1" / "admission.json").read_text())["records"]] == [None, True]


def test_the_admission_refuses_a_trainer_configuration_it_cannot_stand_in_for(tmp_path):
    """The view keeps a conversation from its first turn and supervises every answer. A Trainer that masks
    the history or the prompt does something else, and a verdict computed here would not describe it."""
    for key in ("mask_history", "train_on_prompt"):
        config = tmp_path / f"{key}.yaml"
        config.write_text(f"template: qwen3_5\ncutoff_len: 131072\n{key}: true\n")
        proc = subprocess.run([sys.executable, str(REPO / "blocks/tracer/scripts/admit_sft_records.py"), "--jobs", "none", "--train-yaml", str(config)],
                              capture_output=True, text=True)
        assert proc.returncode == 2 and key in proc.stderr, proc.stderr


def test_the_standalone_view_refuses_a_job_directory_that_is_not_there_and_a_trainer_it_does_not_model(tmp_path):
    """Given a job directory to check against, it must not quietly go on without one."""
    lf = tmp_path / "lf.json"
    lf.write_text(json.dumps(records()))
    missing = subprocess.run([sys.executable, str(REPO / "scripts/lf_supervised_view.py"), "--lf", str(lf), "--job-dir", str(tmp_path / "nowhere")],
                             capture_output=True, text=True)
    assert missing.returncode == 2 and "nowhere" in missing.stderr
    config = tmp_path / "train.yaml"
    config.write_text("template: qwen3_5\ncutoff_len: 131072\nmask_history: true\n")
    masked = subprocess.run([sys.executable, str(REPO / "scripts/lf_supervised_view.py"), "--lf", str(lf), "--train-yaml", str(config)],
                            capture_output=True, text=True)
    assert masked.returncode == 2 and "mask_history" in masked.stderr, masked.stderr

