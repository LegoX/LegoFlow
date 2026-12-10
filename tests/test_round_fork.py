"""scripts/round_fork.py: one fork of the loop, three children of one parent.

A round trains three children of the same parent on purpose: Active learns from the collector's own solves and the
teacher's continuations out of its states, Frozen from a collector that never changed, Teacher-only from the
teacher alone. They are comparable only when they come from one parent and their receipts say so. The fork plans
the three, writes what each training needs, and when it is run again after an interrupt it reuses what finished,
refuses a child that was trained from another parent, never allocates or trains anything a second time, and names
the one child that is promoted.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "blocks" / "trainer" / "scripts"


def load(name: str, folder: Path = ROOT / "scripts"):
    spec = importlib.util.spec_from_file_location(name, folder / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(name, module)
    spec.loader.exec_module(module)
    return module


fork = load("round_fork")
plant_tools = load("receipt_plant", SCRIPTS)
sys.path.insert(0, str(ROOT / "tests"))
from test_decision_windows import (  # a tokenizer that makes one token a character
    Chars,
    call,
    tool,
)

load("decision_windows", SCRIPTS)


def adapter_at(root: Path, weights: bytes = b"adapter") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "adapter_config.json").write_text('{"r": 16}\n')
    (root / "adapter_model.safetensors").write_bytes(weights)
    return root


def receipt_of(checkpoint: Path, parent: Path | None, base: Path) -> Path:
    """A round receipt as the Trainer writes it: the checkpoint, and a plant naming its base and its parent adapter."""
    mix = checkpoint.parent / f"{checkpoint.name}-mix.json"
    mix.write_text('{"task": "o__r-1"}\n')
    profile = checkpoint.parent / f"{checkpoint.name}-base.json"
    profile.write_text('{"served_names": {"base": "student"}}\n')
    spec = checkpoint.parent / f"{checkpoint.name}-plant.json"
    spec.write_text(json.dumps({"base": profile.name, "adapter": str(parent) if parent else None, "mix": mix.name,
                                "steps": 310}))
    out = checkpoint / "round_receipt.json"
    run = subprocess.run([sys.executable, str(SCRIPTS / "round_receipt.py"), "--checkpoint-path", str(checkpoint),
                          "--out", str(out), "--plant", str(spec)], capture_output=True, text=True, check=False)
    assert run.returncode == 0, run.stderr
    return out


def lessons(tmp_path: Path) -> Path:
    path = tmp_path / "lessons.jsonl"
    rows = []
    for sibling, solves in (("active", 5), ("frozen", 5), ("teacher_only", 0)):
        for index in range(solves):
            rows.append({"id": f"{sibling}-c{index}", "task": f"o__c{index % 3}-{index // 3 + 1}", "source": "collector",
                         "labels": 1000, "content_sha256": f"c{index}", "certified": True, "sibling": sibling,
                         "messages": window(f"cat a{index}"), "target": 1})
        for index in range(10 if sibling != "teacher_only" else 0):
            rows.append({"id": f"{sibling}-h{index}", "task": f"o__h{index}", "source": "handoff", "labels": 1000,
                         "content_sha256": f"h{index}", "certified": True, "sibling": sibling, "messages": window(f"ls {index}"),
                         "target": 1})
        for index in range(5):
            rows.append({"id": f"{sibling}-i{index}", "task": f"o__i{index}", "source": "inherited", "labels": 1000,
                         "content_sha256": f"i{index}", "certified": True, "sibling": sibling,
                         "messages": window(f"echo {index}"), "target": 1})
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    return path


def window(command: str) -> list[dict]:
    """A lesson line as `make_lessons.py` writes it: the task and the one action it teaches, which is the last message."""
    return [{"role": "user", "content": "Fix it."}, call("shell", {"command": command}, "c1")]


def finished(out: Path, name: str, parent: Path | None, base: Path, weights: bytes = b"adapter") -> Path:
    """A child's finished training: its checkpoint where its request said, and its receipt."""
    return receipt_of(adapter_at(out / name / "training", weights), parent, base)


def sealed(tmp_path: Path, task: str = "o__audit-1") -> Path:
    folder = tmp_path / "seal"
    folder.mkdir(parents=True)
    data = {"schema": "legoflow.sealed_subsets.v1", "aliases": {}, "protected": {"ids": [task], "repositories": []}}
    data["seal_sha256"] = fork.tools("seal_subsets").digest(data)
    (folder / "seal.json").write_text(json.dumps(data))
    (folder / "registry_320.json").write_text("[]")
    return folder


def world(tmp_path: Path) -> dict:
    parent = adapter_at(tmp_path / "s1")
    (parent / "trainer_log.jsonl").write_text('{"loss": 1.2}\n')
    base = tmp_path / "base"
    base.mkdir()
    (base / "config.json").write_text("{}\n")
    (base / "model.safetensors").write_bytes(b"0123456789")
    ledger = tmp_path / "ledger.jsonl"
    ledger.write_text("".join(json.dumps({"assignment": f"a{n}", "task": f"o__s{n}", "collector": "student-S1", "state": "done",
                                          "solved": True}) + "\n" for n in range(3)))
    return {"parent": parent, "base": base, "receipt": receipt_of(parent, None, base), "seal": sealed(tmp_path),
            "lessons": lessons(tmp_path), "ledger": ledger}


def test_three_children_of_one_parent_are_planned_and_the_active_one_is_the_one_promoted(tmp_path: Path) -> None:
    w = world(tmp_path)
    out = tmp_path / "round-2"
    plan = fork.fork(out, w["receipt"], w["base"], w["seal"], w["lessons"], w["ledger"], tokenizer=Chars(), round_=2)
    assert plan["schema"] == fork.SCHEMA and plan["mix"] == "first_fork" and plan["promote"] == "active"
    assert set(plan["children"]) == {"active", "frozen", "teacher_only"}
    assert plan["parent"]["checkpoint"] == str(w["parent"]) and len(plan["parent"]["plant_sha256"]) == 64
    for name, child in plan["children"].items():
        assert (child["status"], child["parent"]) == ("pending", str(w["parent"]))
        request = json.loads((out / name / "request.json").read_text())
        assert (request["parent_adapter"], request["base"]) == (str(w["parent"]), str(w["base"]))
        assert (request["dataset_file"], request["output_dir"]) == (str(out / name / "lf.json"), str(out / name / "training"))   # outside the repository: as they are
        assert request["dataset_name"] == f"{name}-round-2"
        assert (out / name / "lf.json").is_file() and (out / name / "mix.json").is_file() and (out / name / "train.yaml").is_file()
    shares = json.loads((out / "active" / "mix.json").read_text())["shares"]
    assert shares == {"collector": 0.25, "handoff": 0.5, "inherited": 0.25}
    assert len(json.loads((out / "teacher_only" / "mix.json").read_text())["selected"]) == 5     # the teacher alone
    records = [json.loads(line) for line in (out / "active" / "lf.json").read_text().splitlines()]
    assert len(records) == 20 and records[0]["messages"][-1]["tool_calls"][0]["function"]["name"] == "shell"
    assert all(record["messages"][-1]["role"] == "assistant" and len(record["messages"]) == 2 for record in records)
    assert [tool["function"]["name"] for tool in records[0]["tools"]] == ["shell", "finish"]
    assert all(request["gpu"] == 0 for request in (json.loads((out / name / "request.json").read_text()) for name in fork.CHILDREN))
    mixes = {name: json.loads((out / name / "mix.json").read_text()) for name in fork.CHILDREN}
    chosen_commands = {row["messages"][row["target"]]["tool_calls"][0]["function"]["arguments"] for row in mixes["active"]["selected"]}
    assert {json.dumps(record["messages"][-1]["tool_calls"][0]["function"]["arguments"]) for record in records} == chosen_commands
    assert mixes["active"]["common_support"] == {"mode": "matched", "fresh_tasks": {"active": 5, "frozen": 5}}
    assert mixes["active"]["selected"] == [row for row in mixes["active"]["selected"] if row["sibling"] == "active"]
    assert mixes["teacher_only"]["target_shares"] == {"collector": 0.0, "handoff": 0.0, "inherited": 1.0}   # the teacher's repairs alone
    counted = lambda line: sum(1 for label in fork.windows.decide(               # what the window really supervises
        Chars(), line["messages"], fork.TOOL_SCHEMA, 4096, boundary=line["target"])["windows"][0]["labels"] if label != -100)
    assert mixes["teacher_only"]["labels"] == sum(counted(line) for line in mixes["teacher_only"]["selected"])
    assert 0 < mixes["teacher_only"]["labels"] < mixes["active"]["labels"]
    assert json.loads((out / "active" / "plant.json").read_text())["labels"] == {"coding": mixes["active"]["labels"]}
    (other,) = [name for name in fork.CHILDREN if mixes[name]["selected"] and name != "active" and name != "teacher_only"]
    assert [row["id"] for row in mixes[other]["selected"]] != [row["id"] for row in mixes["active"]["selected"]]   # its own collector's
    assert plan["evaluation"] == [] and plan["allocation"]["ledger"] == str(w["ledger"])
    grown = plant_tools.plant_of(out / "active" / "plant.json")                # what the child's run is made of, for its receipt
    assert set(grown["inputs"]) == {"parent_receipt", "adapter", "mix", "base", "records", "config"}   # the parent pinned no tokenizer and no anchors; the records and the YAML it trains on are pinned too
    assert Path(grown["inputs"]["adapter"]["path"]) == w["parent"] and Path(grown["inputs"]["parent_receipt"]["path"]) == w["receipt"]
    assert grown["inputs"]["mix"]["path"] == str(out / "active" / "mix.json") and grown["strings"]["quantization"] == "bnb-nf4-4bit"
    assert grown["labels"] == {"coding": json.loads((out / "active" / "mix.json").read_text())["labels"]}   # as really supervised, not as estimated


def test_after_an_interrupt_the_finished_work_is_reused_and_a_child_of_another_parent_is_refused(tmp_path: Path) -> None:
    w = world(tmp_path)
    out = tmp_path / "round-2"
    fork.fork(out, w["receipt"], w["base"], w["seal"], w["lessons"], w["ledger"], tokenizer=Chars(), round_=2)
    before = {path: path.read_bytes() for path in out.rglob("*") if path.is_file()}
    active = out / "active" / "training"
    finished(out, "active", w["parent"], w["base"])                                   # Active finished, from the right parent
    finished(out, "frozen", active, w["base"])                                        # Frozen, by mistake, from Active as its parent
    plan = fork.fork(out, w["receipt"], w["base"], w["seal"], w["lessons"], w["ledger"], tokenizer=Chars(), round_=2)
    assert plan["children"]["active"]["status"] == "trained"
    assert plan["children"]["frozen"]["status"] == "refused"
    assert str(active) in plan["children"]["frozen"]["reason"] and "not this round's parent" in plan["children"]["frozen"]["reason"]
    assert plan["children"]["teacher_only"]["status"] == "pending"
    assert [item["child"] for item in plan["evaluation"]] == ["active"]                            # only what may be scored
    assert plan["promote"] == "active" and plan["children"]["active"]["receipt"].endswith("round_receipt.json")
    for path, content in before.items():                                                          # nothing planned twice
        if path.name != "plan.json":
            assert path.read_bytes() == content, path
    assert w["ledger"].read_text().count("\n") == 3                                               # and no purchase was made
    finished(out, "frozen", w["parent"], w["base"], weights=b"its own training")   # corrected
    plan = fork.fork(out, w["receipt"], w["base"], w["seal"], w["lessons"], w["ledger"], tokenizer=Chars(), round_=2)
    assert plan["children"]["frozen"]["status"] == "trained" and len(plan["evaluation"]) == 2
    assert plan["children"]["frozen"]["plant_sha256"] != plan["children"]["active"]["plant_sha256"]


def test_another_parent_a_tampered_receipt_and_the_second_mix(tmp_path: Path) -> None:
    w = world(tmp_path)
    out = tmp_path / "round-2"
    fork.fork(out, w["receipt"], w["base"], w["seal"], w["lessons"], w["ledger"], tokenizer=Chars(), round_=2)
    other = adapter_at(tmp_path / "s9", b"another")
    with pytest.raises(fork.Refused, match="another parent"):
        fork.fork(out, receipt_of(other, None, w["base"]), w["base"], w["seal"], w["lessons"], w["ledger"], tokenizer=Chars(), round_=2)
    active = finished(out, "active", w["parent"], w["base"])
    (Path(json.loads(active.read_text())["checkpoint_path"]) / "adapter_model.safetensors").write_bytes(b"changed after")
    plan = fork.fork(out, w["receipt"], w["base"], w["seal"], w["lessons"], w["ledger"], tokenizer=Chars(), round_=2)
    assert plan["children"]["active"]["status"] == "refused" and "changed" in plan["children"]["active"]["reason"]
    w["ledger"].write_text(w["ledger"].read_text() + "".join(
        json.dumps({"assignment": f"b{n}", "task": f"o__t{n}", "collector": "student-S1", "state": "done", "solved": True})
        + "\n" for n in range(5)))
    plan = fork.fork(tmp_path / "round-3", w["receipt"], w["base"], w["seal"], w["lessons"], w["ledger"],
                     tokenizer=Chars(), round_=3, students={"student-S1"})
    assert plan["mix"] == "second_fork"                                           # eight distinct fresh repairs have been done
    third = json.loads((tmp_path / "round-3" / "active" / "mix.json").read_text())
    assert third["target_shares"] == {"collector": 0.5, "handoff": 0.25, "inherited": 0.25}   # the supply still gives what it has
    assert plan["fresh_repairs"] == 8                                       # eight distinct repairs by the student
    assert fork.main(["fork", "--parent-receipt", str(w["receipt"]), "--base", str(w["base"]), "--seal", str(w["seal"]),
                      "--lessons", str(w["lessons"]), "--ledger", str(w["ledger"]), "--out", str(tmp_path / "round-4"), "--round", "4"]) == 2   # no tokenizer
    assert fork.main(["fork", "--parent-receipt", str(tmp_path / "absent.json"), "--base", str(w["base"]),
                      "--seal", str(w["seal"]), "--lessons", str(w["lessons"]), "--ledger", str(w["ledger"]), "--out", str(tmp_path / "round-5"),
                      "--round", "5"]) == 2


def test_a_purchase_is_a_repair_only_when_the_ledger_says_it_solved_the_task(tmp_path: Path) -> None:
    w = world(tmp_path)
    w["ledger"].write_text("".join(json.dumps({"assignment": f"a{n}", "task": f"o__s{n}", "collector": "student-S1",
                                               "state": state, **({"solved": solved} if solved is not None else {})}) + "\n"
                                 for n, (state, solved) in enumerate([("done", False), ("done", None), ("failed", True)])))
    plan = fork.fork(tmp_path / "round-2", w["receipt"], w["base"], w["seal"], w["lessons"], w["ledger"], tokenizer=Chars(), round_=2)
    assert plan["mix"] == "first_fork" and plan["fresh_repairs"] == 0            # finished, but none of them solved


def test_a_resumed_round_refuses_a_child_whose_plan_changed_and_other_lessons_or_another_seal(tmp_path: Path) -> None:
    w = world(tmp_path)
    out = tmp_path / "round-2"

    def again(seal: Path | None = None, lessons: Path | None = None) -> dict:
        return fork.fork(out, w["receipt"], w["base"], seal or w["seal"], lessons or w["lessons"], w["ledger"],
                         tokenizer=Chars(), round_=2)

    plan = again()
    assert set(plan["inputs"]) == {"lessons_sha256", "seal_sha256"}
    assert set(plan["children"]["active"]["files"]) == {"request.json", "lf.json", "train.yaml", "mix.json", "plant.json"}
    (out / "active" / "lf.json").write_text((out / "active" / "lf.json").read_text() + "{}\n")      # a record added by hand
    plan = again()
    assert (plan["children"]["active"]["status"], plan["children"]["active"]["reason"]) == (
        "refused", "its lf.json changed after the round was planned")
    assert plan["children"]["frozen"]["status"] == "pending"                                   # the others are as they were
    more = tmp_path / "more.jsonl"
    more.write_text(w["lessons"].read_text() + json.dumps({"id": "active-c9", "task": "o__c9-9", "source": "collector",
                                                           "labels": 1000, "content_sha256": "c9", "certified": True,
                                                           "sibling": "active", "messages": window("pwd")}) + "\n")
    with pytest.raises(fork.Refused, match="lessons changed"):
        again(lessons=more)
    with pytest.raises(fork.Refused, match="seal changed"):
        again(seal=sealed(tmp_path.parent / f"{tmp_path.name}-elsewhere", task="o__audit-2"))
    assert again()["children"]["teacher_only"]["status"] == "pending"                           # what was never changed resumes


def test_two_children_with_one_set_of_weights_are_refused(tmp_path: Path) -> None:
    w = world(tmp_path)
    out = tmp_path / "round-2"

    def again() -> dict:
        return fork.fork(out, w["receipt"], w["base"], w["seal"], w["lessons"], w["ledger"], tokenizer=Chars(), round_=2)

    again()
    active, frozen = finished(out, "active", w["parent"], w["base"]), finished(out, "frozen", w["parent"], w["base"])
    plan = again()                                            # one training, copied into the second child's place
    assert [plan["children"][name]["status"] for name in ("active", "frozen")] == ["refused", "refused"]
    assert "frozen" in plan["children"]["active"]["reason"] and "active" in plan["children"]["frozen"]["reason"]
    assert plan["evaluation"] == []
    shown = [json.loads(path.read_text())["checkpoint_sha256"] for path in (active, frozen)]
    assert shown[0] == shown[1]                                                # small files: even the manifest hash is the same
    finished(out, "frozen", w["parent"], w["base"], weights=b"trained on its own mix")
    plan = again()
    assert [plan["children"][name]["status"] for name in ("active", "frozen")] == ["trained", "trained"]
    assert len(plan["evaluation"]) == 2 and plan["children"]["active"]["weights_sha256"] != plan["children"]["frozen"]["weights_sha256"]


TOKENIZERS = Path.home() / ".cache" / "huggingface" / "hub" / "models--Qwen--Qwen3.5-35B-A3B-Base" / "snapshots"


def test_each_trained_child_gets_its_closing_profile_beside_its_request_and_its_own_job_prefix(tmp_path: Path) -> None:
    w = world(tmp_path)
    out = tmp_path / "round-2"

    def again() -> dict:
        return fork.fork(out, w["receipt"], w["base"], w["seal"], w["lessons"], w["ledger"], tokenizer=Chars(), round_=2)

    again()
    finished(out, "active", w["parent"], w["base"])
    assert again()["children"]["active"]["status"] == "trained"
    evaluator = tmp_path / "evaluator"
    evaluator.mkdir()
    closing = evaluator / "closing.yaml"
    closing.write_text(yaml.safe_dump({"meta_info": {"name": "evaluator"}, "runtime_info": {"input": {
        "llm_api": {"model": "openai/student"}, "harbor_job": {"job_name_prefix": "closing", "n_concurrent": 4},
        "local_model_serving": {"model_path": str(w["base"])}}}}))
    serving = tmp_path / "parent.json"
    serving.write_text(json.dumps({"base": str(w["base"]), "name": "student-base", "adapter": {"name": "student", "path": str(w["parent"])},
                                   "port": 8100}))
    shown = subprocess.run([sys.executable, str(ROOT / "scripts" / "round_fork.py"), "closing", "--plan", str(out / "plan.json"),
                            "--closing", str(closing), "--serving", str(serving)], capture_output=True, text=True, check=False)
    assert shown.returncode == 0, shown.stderr
    child = out / "active"
    assert shown.stdout.splitlines()[0].startswith(f"active: EVAL_CONFIG={child / 'closing.yaml'}  SERVED_AS=student-")
    assert f"RSI_EVAL_EXPECTED_CHECKPOINT={child / 'training'} RSI_ROUND_RECEIPT={child / 'training' / 'round_receipt.json'}" \
        in shown.stdout and "rsi_round.sh closing-eval" in shown.stdout and "rsi_round.sh report" in shown.stdout
    assert f"SERVING_REQUEST={child / 'serving.json'}" in shown.stdout
    own = yaml.safe_load((child / "closing.yaml").read_text())
    assert not (child / "training" / "closing.yaml").exists()                # never inside the checkpoint
    inputs = own["runtime_info"]["input"]
    assert inputs["local_model_serving"] == {"model_path": str(w["base"]), "from_trainer_checkpoint": str(child / "training")}
    assert inputs["harbor_job"] == {"job_name_prefix": "closing-active", "n_concurrent": 4}
    assert inputs["llm_api"]["model"] == f"openai/{json.loads((child / 'serving.json').read_text())['adapter']['name']}"
    assert own["meta_info"] == {"name": "evaluator"} and inputs["llm_api"]["model"].startswith("openai/student-")
    original = yaml.safe_load(closing.read_text())
    assert "from_trainer_checkpoint" not in original["runtime_info"]["input"]["local_model_serving"]   # the round's profile is as it was
    served = json.loads((child / "serving.json").read_text())["adapter"]
    assert served["path"] == str(child / "training") and served["name"] == inputs["llm_api"]["model"].removeprefix("openai/")
    assert again()["children"]["active"]["status"] == "trained"              # the child's receipt still holds


@pytest.mark.skipif(not any(TOKENIZERS.glob("*/tokenizer.json")), reason="the student's tokenizer is not in the local cache")
def test_the_fork_stage_plans_and_then_queues_what_trained(tmp_path: Path) -> None:
    """The driver's fork stage as it runs: with a real tokenizer it plans, and run again once a child is trained it
    writes that child's closing profile and prints the variables of the stages that follow."""
    pytest.importorskip("transformers")
    w = world(tmp_path)
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    shutil.copy(ROOT / "scripts" / "rsi_round.sh", repo / "scripts" / "rsi_round.sh")
    (repo / "scripts" / "round_fork.py").symlink_to(ROOT / "scripts" / "round_fork.py")     # its sibling scripts are found where it lives
    (repo / "blocks" / "evaluator" / "artifacts" / "profiles").mkdir(parents=True)
    trainer_profile = tmp_path / "trainer.yaml"
    trainer_profile.write_text(yaml.safe_dump({"runtime_info": {"input": {"model": {"model_name_or_path": str(w["base"])}},
                                                                        "output": {"checkpoint_path": {"value": str(w["parent"])},
                                                                                   "round_receipt": {"value": str(w["receipt"])}}}}))
    evaluator = repo / "blocks" / "evaluator"
    closing = evaluator / "artifacts" / "profiles" / "closing.yaml"
    closing.write_text(yaml.safe_dump({"runtime_info": {"input": {"harbor_job": {"job_name_prefix": "closing"}}}}))
    serving = tmp_path / "parent.json"
    serving.write_text(json.dumps({"base": str(w["base"]), "adapter": {"name": "student", "path": str(w["parent"])}}))
    environment = {**os.environ, "RSI_ROUND": "2", "SFT_CONFIG": str(trainer_profile), "RSI_SEAL_DIR": str(w["seal"]),
                   "RSI_LESSONS": str(w["lessons"]), "RSI_ROLLOUT_LEDGER": str(w["ledger"]),
                   "RSI_EVAL_CLOSING_PROFILE": str(closing), "RSI_SERVING_REQUEST": str(serving),
                   "RSI_TOKENIZER": str(next(TOKENIZERS.glob("*/tokenizer.json")).parent)}
    driver = ["bash", str(repo / "scripts" / "rsi_round.sh")]
    first = subprocess.run([*driver, "fork"], env=environment, capture_output=True, text=True, check=False)
    assert first.returncode == 0, first.stderr
    forked = repo / "blocks" / "trainer" / "artifacts" / "model" / "forks" / "round_002"
    assert not (forked / "active" / "closing.yaml").exists() and "THEN" not in first.stdout   # nothing trained yet
    finished(forked, "active", w["parent"], w["base"])
    second = subprocess.run([*driver, "fork"], env=environment, capture_output=True, text=True, check=False)
    assert second.returncode == 0, second.stderr
    assert f"active: EVAL_CONFIG={forked / 'active' / 'closing.yaml'}" in second.stdout
    assert yaml.safe_load((forked / "active" / "closing.yaml").read_text())["runtime_info"]["input"]["harbor_job"] == {
        "job_name_prefix": "closing-active"}
    served = json.loads((forked / "active" / "serving.json").read_text())["adapter"]
    assert served["path"] == str(forked / "active" / "training") and served["name"].startswith("student-")
    profile_model = yaml.safe_load((forked / "active" / "closing.yaml").read_text())["runtime_info"]["input"]["llm_api"]["model"]
    assert profile_model == f"openai/{served['name']}"                                  # the audit asks for what is served
    assert not (forked / "active" / "training" / "closing.yaml").exists()             # the checkpoint is as its receipt hashed it
    missing = subprocess.run([*driver, "fork"], env={**environment, "RSI_SERVING_REQUEST": str(tmp_path / "absent.json")},
                             capture_output=True, text=True, check=False)
    assert missing.returncode != 0 and "absent.json" in missing.stderr                 # a request that is not there is refused
    variables = {**environment, "RSI_EVAL_CLOSING_PROFILE": str(forked / "active" / "closing.yaml"),
                 "RSI_EVAL_EXPECTED_CHECKPOINT": str(forked / "active" / "training"),
                 "RSI_ROUND_RECEIPT": str(forked / "active" / "training" / "round_receipt.json")}
    shown = subprocess.run([*driver, "closing-eval", "--dry-run"], env={**variables, "SFT_CONFIG": "", "RSI_TOKENIZER": ""},
                           capture_output=True, text=True, check=False)
    assert shown.returncode == 0, shown.stderr                              # the child's checkpoint stands in for the round's
    assert f"EVAL_CONFIG={forked / 'active' / 'closing.yaml'}" in shown.stdout


def _driver_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    shutil.copy(ROOT / "scripts" / "rsi_round.sh", repo / "scripts" / "rsi_round.sh")
    (repo / "blocks" / "trainer" / "scripts").mkdir(parents=True)
    return repo


def test_the_round_driver_s_fork_stage_shows_its_command_and_refuses_what_is_missing(tmp_path: Path) -> None:
    w = world(tmp_path)
    repo = _driver_repo(tmp_path)
    trainer = tmp_path / "trainer"
    trainer.mkdir()
    profile = trainer / "sft.yaml"
    profile.write_text(yaml.safe_dump({"runtime_info": {
        "input": {"model": {"model_name_or_path": str(w["base"])}},
        "output": {"checkpoint_path": {"value": str(w["parent"])}, "round_receipt": {"value": str(w["receipt"])}}}}))
    environment = {**os.environ, "RSI_ROUND": "2", "SFT_CONFIG": str(profile), "RSI_SEAL_DIR": str(w["seal"]),
                   "RSI_LESSONS": str(w["lessons"]), "RSI_ROLLOUT_LEDGER": str(w["ledger"])}
    driver = repo / "scripts" / "rsi_round.sh"
    shown = subprocess.run(["bash", str(driver), "fork", "--dry-run"], env=environment, capture_output=True, text=True, check=False)
    assert shown.returncode == 0, shown.stderr
    assert f"DRY-RUN: (cd {repo}) && python3 scripts/round_fork.py fork --parent-receipt {w['receipt']}" in shown.stdout
    assert f"--out {repo / 'blocks' / 'trainer' / 'artifacts' / 'model' / 'forks' / 'round_002'}" in shown.stdout
    assert "--round 2 --tokenizer" in shown.stdout and "--students student" in shown.stdout
    assert "--gpu 0" in shown.stdout                                                # the card, unless the round names another
    hub = tmp_path / "hub.yaml"
    hub.write_text(yaml.safe_dump({"runtime_info": {
        "input": {"model": {"model_name_or_path": "Qwen/Qwen3.5-4B@851bf6e806efd8d0a36b00ddf55e13ccb7b8cd0a"}},
        "output": {"checkpoint_path": {"value": str(w["parent"])}, "round_receipt": {"value": str(w["receipt"])}}}}))
    on_card = subprocess.run(["bash", str(driver), "fork", "--dry-run"], env={**environment, "SFT_CONFIG": str(hub), "RSI_GPU": "2"},
                             capture_output=True, text=True, check=False)
    assert on_card.returncode == 0, on_card.stderr
    assert "--base Qwen/Qwen3.5-4B@851bf6e806efd8d0a36b00ddf55e13ccb7b8cd0a --seal" in on_card.stdout \
        and "--tokenizer Qwen/Qwen3.5-4B@851bf6e806efd8d0a36b00ddf55e13ccb7b8cd0a " in on_card.stdout \
        and "--gpu 2" in on_card.stdout                                           # a Hub id at a revision is not a path under the block
    local = tmp_path / "local.yaml"                                                 # a relative path that is there is the block's
    local.write_text(yaml.safe_dump({"runtime_info": {
        "input": {"model": {"model_name_or_path": "scripts"}},
        "output": {"checkpoint_path": {"value": str(w["parent"])}, "round_receipt": {"value": str(w["receipt"])}}}}))
    block_path = subprocess.run(["bash", str(driver), "fork", "--dry-run"], env={**environment, "SFT_CONFIG": str(local)},
                                capture_output=True, text=True, check=False)
    assert f"--base {repo / 'blocks' / 'trainer' / 'scripts'} --seal" in block_path.stdout
    assert "no plan yet" in shown.stdout and not (trainer / "artifacts").exists()   # a dry run plans nothing
    for name in ("RSI_SEAL_DIR", "RSI_LESSONS", "RSI_ROLLOUT_LEDGER"):
        without = {key: value for key, value in environment.items() if key != name}
        refused = subprocess.run(["bash", str(driver), "fork", "--dry-run"], env=without, capture_output=True, text=True, check=False)
        assert refused.returncode != 0 and f"set {name}" in refused.stderr, name


def test_a_path_inside_the_repository_is_named_as_the_repository_names_it() -> None:
    """The plan is made on one machine and the training runs on another: inside the repository a path is relative
    to its root, and it is found again from there."""
    assert fork.named(fork.ROOT.parent / "blocks" / "x" / "lf.json") == "blocks/x/lf.json"
    assert fork.named(fork.ROOT.parent / "blocks" / ".." / "blocks" / "y.json") == "blocks/y.json"
    assert fork.named(Path("/elsewhere/b.json")) == "/elsewhere/b.json"
    assert fork.located("blocks/x/lf.json") == fork.ROOT.parent / "blocks" / "x" / "lf.json"
    assert fork.located("/elsewhere/b.json") == Path("/elsewhere/b.json")


def test_a_child_served_on_another_machine_gets_its_checkpoint_under_that_machine_s_root(tmp_path: Path) -> None:
    """The plan is made where Docker is and the model is served where the card is: the serving request names the
    adapter under the repository's place on that machine, never under the planning machine's."""
    w = world(tmp_path)
    out = tmp_path / "round-2"
    fork.fork(out, w["receipt"], w["base"], w["seal"], w["lessons"], w["ledger"], tokenizer=Chars(), round_=2)
    finished(out, "active", w["parent"], w["base"])
    plan = fork.fork(out, w["receipt"], w["base"], w["seal"], w["lessons"], w["ledger"], tokenizer=Chars(), round_=2)
    closing, serving = tmp_path / "closing.yaml", tmp_path / "parent.json"
    closing.write_text("runtime_info:\n  input:\n    harbor_job:\n      job_name_prefix: closing\n")
    serving.write_text(json.dumps({"base": str(w["base"]), "name": "student-base"}))
    (row,) = fork.closing(plan, closing, serving)
    assert json.loads(Path(row["serving"]).read_text())["adapter"]["path"] == row["checkpoint"]      # no other machine named
    (row,) = fork.closing(plan, closing, serving, "/gpu/legoflow")
    assert json.loads(Path(row["serving"]).read_text())["adapter"]["path"] == row["checkpoint"]      # outside the repository: as it is


def test_a_record_teaches_the_one_action_its_line_names_and_no_earlier_action(tmp_path: Path) -> None:
    """A lesson line of a continuation holds the student's read before the teacher's edit. Exactly the edit becomes a
    record; the read is shown in it and teaches nothing."""
    w = world(tmp_path)
    out = tmp_path / "round-2"
    line = {"id": "active-h9", "task": "o__h9", "source": "handoff", "sibling": "active", "labels": 30, "content_sha256": "h9",
            "certified": True, "target": 3, "target_event": "call-9", "target_actor": "teacher", "lesson": "repair", "final": True,
            "messages": [{"role": "user", "content": "Make a.py print three."}, call("shell", {"command": "cat a.py"}, "s1"),
                         tool("s1", "x = 1\n"), {**call("shell", {"command": "printf 'x = 3' > a.py"}, "t1"), "actor": "teacher"}]}
    w["lessons"].write_text("".join(json.dumps(row) + "\n" for row in [
        line, {**line, "id": "frozen-h9", "sibling": "frozen"},
        {**line, "id": "teacher_only-i9", "sibling": "teacher_only", "source": "inherited"}]))
    plan = fork.fork(out, w["receipt"], w["base"], w["seal"], w["lessons"], w["ledger"], tokenizer=Chars(), round_=2, gpu=2)
    (record,) = [json.loads(row) for row in (out / "active" / "lf.json").read_text().splitlines()]
    assert [message["role"] for message in record["messages"]] == ["user", "assistant", "tool", "assistant"]
    assert record["messages"][-1]["tool_calls"][0]["id"] == "t1" and "actor" not in record["messages"][-1]
    assert json.loads((out / "active" / "request.json").read_text())["gpu"] == 2
    assert all(plan["children"][name]["status"] == "pending" for name in fork.CHILDREN)
    wrong = {**line, "target": 1, "id": "active-h10", "task": "o__h10", "content_sha256": "h10"}   # a line that names a read
    w["lessons"].write_text("".join(json.dumps(row) + "\n" for row in [wrong, {**wrong, "id": "frozen-h10", "sibling": "frozen"}]))
    with pytest.raises(fork.Refused, match="cannot be planned"):
        fork.fork(tmp_path / "elsewhere", w["receipt"], w["base"], w["seal"], w["lessons"], w["ledger"], tokenizer=Chars(), round_=2)
    w["lessons"].write_text(json.dumps(line) + "\n")                                       # one sibling only: not a fork
    with pytest.raises(fork.Refused, match="cannot be planned"):
        fork.fork(tmp_path / "thin", w["receipt"], w["base"], w["seal"], w["lessons"], w["ledger"], tokenizer=Chars(), round_=2)


def test_each_child_s_audit_asks_for_its_own_served_name(tmp_path: Path) -> None:
    """Three children served one after another must never be scored as one another: the audit's model is a name
    that carries the weights' hash, and the serving request gives the adapter that name."""
    w = world(tmp_path)
    out = tmp_path / "round-2"
    fork.fork(out, w["receipt"], w["base"], w["seal"], w["lessons"], w["ledger"], tokenizer=Chars(), round_=2)
    active, frozen = (adapter_at(out / name / "training", name.encode()) for name in ("active", "frozen"))
    receipt_of(active, w["parent"], w["base"])
    receipt_of(frozen, w["parent"], w["base"])
    plan = fork.fork(out, w["receipt"], w["base"], w["seal"], w["lessons"], w["ledger"], tokenizer=Chars(), round_=2)
    names = {name: plan["children"][name]["served_name"] for name in ("active", "frozen")}
    assert names["active"] != names["frozen"] and all(name.startswith("student-") and len(name) == 20 for name in names.values())
    closing, serving = tmp_path / "closing.yaml", tmp_path / "parent.json"
    closing.write_text("runtime_info:\n  input:\n    llm_api:\n      model: openai/qwen35-4b\n    harbor_job:\n      job_name_prefix: closing\n")
    serving.write_text(json.dumps({"base": str(w["base"]), "name": "qwen35-4b", "adapter": None}))
    rows = {row["child"]: row for row in fork.closing(plan, closing, serving)}
    for name, row in rows.items():
        profile = yaml.safe_load(Path(row["closing"]).read_text())["runtime_info"]["input"]
        assert profile["llm_api"]["model"] == f"openai/{names[name]}"                   # not the base the round's profile named
        assert json.loads(Path(row["serving"]).read_text())["adapter"]["name"] == names[name]
    assert row["served_name"] == names[name] and profile["harbor_job"]["job_name_prefix"] == f"closing-{name}"
    assert fork.served_name_of("a" * 64, "b" * 64) == "student-" + "a" * 12 and fork.served_name_of(None, None) == "student-"


def test_closing_updates_agent_probe_model_and_audit_size_selects_registry(tmp_path: Path) -> None:
    w = world(tmp_path)
    out = tmp_path / "round-2"
    fork.fork(out, w["receipt"], w["base"], w["seal"], w["lessons"], w["ledger"], tokenizer=Chars(), round_=2, audit_size=64)
    finished(out, "active", w["parent"], w["base"])
    plan = fork.fork(out, w["receipt"], w["base"], w["seal"], w["lessons"], w["ledger"], tokenizer=Chars(), round_=2, audit_size=64)
    assert plan["audit_size"] == 64
    assert plan["evaluation"][0]["registry"] == str(w["seal"] / "registry_64.json")
    closing, serving = tmp_path / "closing.yaml", tmp_path / "parent.json"
    closing.write_text(yaml.safe_dump({
        "runtime_info": {
            "input": {
                "llm_api": {"model": "openai/qwen35-4b"},
                "agent": {"name": "host-python", "import_path": "probe_agent:ProbeAgent",
                          "kwargs": {"probe_model": "qwen35-4b", "probe_max_calls": 60}},
                "harbor_job": {"job_name_prefix": "closing"},
            }
        }
    }))
    serving.write_text(json.dumps({"base": str(w["base"]), "name": "qwen35-4b", "adapter": None}))
    (row,) = fork.closing(plan, closing, serving)
    profile = yaml.safe_load(Path(row["closing"]).read_text())["runtime_info"]["input"]
    assert profile["llm_api"]["model"] == f"openai/{row['served_name']}"
    assert profile["agent"]["kwargs"]["probe_model"] == row["served_name"]


def test_round_fork_main_splits_pinned_hub_revision(tmp_path: Path, monkeypatch) -> None:
    w = world(tmp_path)
    out = tmp_path / "round-2"
    seen: list[tuple[str, dict]] = []
    import transformers
    monkeypatch.setattr(transformers.AutoTokenizer, "from_pretrained", lambda name, **kw: seen.append((name, kw)) or None)
    monkeypatch.setattr(fork.windows, "from_transformers", lambda tokenizer: Chars())
    rc = fork.main([
        "fork",
        "--parent-receipt", str(w["receipt"]),
        "--base", "Qwen/Qwen3.5-4B@851bf6e806efd8d0a36b00ddf55e13ccb7b8cd0a",
        "--seal", str(w["seal"]),
        "--lessons", str(w["lessons"]),
        "--ledger", str(w["ledger"]),
        "--out", str(out),
        "--round", "2",
        "--tokenizer", "Qwen/Qwen3.5-4B@851bf6e806efd8d0a36b00ddf55e13ccb7b8cd0a",
        "--audit-size", "128",
    ])
    assert rc == 0
    assert seen == [("Qwen/Qwen3.5-4B", {"revision": "851bf6e806efd8d0a36b00ddf55e13ccb7b8cd0a"})]
    plan = json.loads((out / "plan.json").read_text())
    assert plan["audit_size"] == 128


def test_rsi_round_driver_passes_optional_audit_size(tmp_path: Path) -> None:
    w = world(tmp_path)
    repo = _driver_repo(tmp_path)
    trainer = tmp_path / "trainer"
    trainer.mkdir()
    profile = trainer / "sft.yaml"
    profile.write_text(yaml.safe_dump({"runtime_info": {
        "input": {"model": {"model_name_or_path": str(w["base"])}},
        "output": {"checkpoint_path": {"value": str(w["parent"])}, "round_receipt": {"value": str(w["receipt"])}}}}))
    environment = {**os.environ, "RSI_ROUND": "2", "SFT_CONFIG": str(profile), "RSI_SEAL_DIR": str(w["seal"]),
                   "RSI_LESSONS": str(w["lessons"]), "RSI_ROLLOUT_LEDGER": str(w["ledger"]), "RSI_AUDIT_SIZE": "64"}
    shown = subprocess.run(["bash", str(repo / "scripts" / "rsi_round.sh"), "fork", "--dry-run"],
                           env=environment, capture_output=True, text=True, check=False)
    assert shown.returncode == 0, shown.stderr
    assert "--audit-size 64" in shown.stdout


def test_continuation_only_recomputes_shares_shortfall_and_encoded_exposure(tmp_path: Path) -> None:
    """When compare() falls back to continuation_only and WINDOW drops oversized lessons, mix.json reports the
    final post-match, post-cut exposure in shares/shortfall/encoded_exposure while retaining pre_match_selection."""
    w = world(tmp_path)
    out = tmp_path / "round-2"
    rows = []
    for sibling, n_collector, oversize_h1 in (("active", 2, False), ("frozen", 3, True), ("teacher_only", 0, False)):
        for i in range(n_collector):
            rows.append({"id": f"{sibling}-c{i}", "task": f"o__c-{i}", "source": "collector", "labels": 1000,
                         "content_sha256": f"c{i}", "certified": True, "sibling": sibling,
                         "messages": window(f"cat c{i}.py"), "target": 1})
        if sibling != "teacher_only":
            rows.append({"id": f"{sibling}-h0", "task": "o__h0", "source": "handoff", "labels": 500,
                         "content_sha256": "h0", "certified": True, "sibling": sibling,
                         "messages": window("echo ok"), "target": 1})
            h1_messages = ([{"role": "user", "content": "x" * 5000}, call("shell", {"command": "pwd"}, "h1")]
                           if oversize_h1 else window("echo ok2"))
            rows.append({"id": f"{sibling}-h1", "task": "o__h1", "source": "handoff", "labels": 600,
                         "content_sha256": "h1", "certified": True, "sibling": sibling,
                         "messages": h1_messages, "target": 1})
        for i in range(4):
            rows.append({"id": f"{sibling}-i{i}", "task": f"o__i-{i}", "source": "inherited", "labels": 1000,
                         "content_sha256": f"i{i}", "certified": True, "sibling": sibling,
                         "messages": window(f"echo i{i}"), "target": 1})
    w["lessons"].write_text("".join(json.dumps(r) + "\n" for r in rows))
    plan = fork.fork(out, w["receipt"], w["base"], w["seal"], w["lessons"], w["ledger"],
                     tokenizer=Chars(), round_=2, budget=20000)
    assert plan["children"]["active"]["status"] == "pending"
    active_mix = json.loads((out / "active" / "mix.json").read_text())
    frozen_mix = json.loads((out / "frozen" / "mix.json").read_text())
    teacher_mix = json.loads((out / "teacher_only" / "mix.json").read_text())
    assert active_mix["common_support"]["mode"] == "continuation_only"
    assert active_mix["pre_match_selection"]["shares"]["collector"] > 0
    assert frozen_mix["pre_match_selection"]["shares"]["collector"] > 0
    assert active_mix["shares"]["collector"] == 0.0 and frozen_mix["shares"]["collector"] == 0.0
    assert active_mix["shortfall"]["collector"] == 5000 and frozen_mix["shortfall"]["collector"] == 5000
    assert active_mix["encoded_exposure"]["by_source"]["collector"] == {"tasks": 0, "records": 0, "labels": 0}
    assert frozen_mix["encoded_exposure"]["windows_rejected_count"] == 1
    assert frozen_mix["encoded_exposure"]["records"] == frozen_mix["records"] == 5
    assert frozen_mix["encoded_exposure"]["by_source"]["handoff"] == {"tasks": 1, "records": 1, "labels": 500}
    assert frozen_mix["encoded_exposure"]["shares"] == frozen_mix["shares"]
    assert "pre_match_selection" not in teacher_mix
    assert teacher_mix["encoded_exposure"]["by_source"]["inherited"]["records"] == teacher_mix["records"] == 4


def test_round_fork_equal_budget_bf16_dpo_with_merged_base_and_s1_receipt(tmp_path: Path) -> None:
    w = world(tmp_path)
    out = tmp_path / "round-5"
    merged_base = tmp_path / "s1-merged"
    merged_base.mkdir()
    (merged_base / "config.json").write_text('{"model_type": "qwen3"}\n')
    (merged_base / "model.safetensors").write_bytes(b"merged-s1")

    sys_m = {"role": "system", "content": "Fix."}
    usr_m = {"role": "user", "content": "Fix bug."}
    ep_rows = []
    for sib, n_col in (("active", 3), ("frozen", 1)):
        for i in range(n_col):
            chosen = [sys_m, usr_m, call("shell", {"command": f"echo fix > {sib}{i}.py"}, f"c{i}"), tool("f{i}", "ok")]
            rejected = [sys_m, usr_m, call("finish", {}, "r0"), tool("r0", "")]
            ep_rows.append({
                "id": f"{sib}-ep-{i}",
                "task": f"o__{sib}-{i}",
                "source": "collector",
                "sibling": sib,
                "certified": True,
                "labels": 500,
                "content_sha256": f"{sib}{i}",
                "pair_type": "turn_zero",
                "chosen_messages": chosen,
                "rejected_messages": rejected,
                "tools": [],
            })
    w["lessons"].write_text("".join(json.dumps(r) + "\n" for r in ep_rows))
    plan = fork.fork(
        out, w["receipt"], w["base"], w["seal"], w["lessons"], w["ledger"],
        tokenizer=Chars(), round_=5, budget=100000, match_mode="equal_budget",
        window=16384, precision="bf16", objective="dpo", merged_base=merged_base,
        children_names=("active", "frozen"),
    )
    assert set(plan["children"]) == {"active", "frozen"}
    assert plan["mix"] == "equal_budget"
    active_req = json.loads((out / "active" / "request.json").read_text())
    active_plant = json.loads((out / "active" / "plant.json").read_text())
    assert active_req["objective"] == "dpo_nll" and active_req["precision"] == "bf16" and active_req["cutoff_len"] == 16384
    assert "adapter" not in active_plant and "merged_base" in active_plant and "s1_receipt" in active_plant
    assert (out / "active" / "dpo_arrow" / "dpo_encoding_stats.json").is_file()

    # Stamp a child receipt from merged_base + s1_receipt and verify round continuation marks it `trained`.
    for sib in ("active", "frozen"):
        ckpt = out / sib / "training"
        ckpt.mkdir(parents=True)
        (ckpt / "adapter_config.json").write_text('{"r": 32}\n')
        (ckpt / "adapter_model.safetensors").write_bytes(f"weights-{sib}".encode())
        rc = subprocess.run([
            sys.executable, str(ROOT / "blocks" / "trainer" / "scripts" / "round_receipt.py"),
            "--checkpoint-path", str(ckpt), "--out", str(ckpt / "round_receipt.json"),
            "--plant", str(out / sib / "plant.json"),
        ], capture_output=True, text=True, check=False)
        assert rc.returncode == 0, rc.stderr

    resumed = fork.fork(
        out, w["receipt"], w["base"], w["seal"], w["lessons"], w["ledger"],
        tokenizer=Chars(), round_=5, budget=100000, match_mode="equal_budget",
        window=16384, precision="bf16", objective="dpo", merged_base=merged_base,
        children_names=("active", "frozen"),
    )
    assert resumed["children"]["active"]["status"] == "trained"
    assert resumed["children"]["frozen"]["status"] == "trained"
    assert len(resumed["evaluation"]) == 2

