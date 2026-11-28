"""The paired head-versus-tail contrast, prepared and scored on this machine as far as it can be.

scripts/prepare_quality_contrast.py takes a round's original records and the records its admission
let through, holds whole repositories out first, and writes two training arms from the same source
trials with one supervised budget per paired example, plus the frozen development rows.
scripts/training_signal.py scores two runs on those rows. On an identity run U is exactly 0.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
from test_lf_supervised_view import CharTokenizer, a_record  # noqa: E402,F401


def load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(spec.name, module)
    spec.loader.exec_module(module)
    return module


prepare = load("prepare_quality_contrast")
signal = load("training_signal")
EDIT = "<tool_call>\n<function=Edit>\n<parameter=file_path>a.c\n</parameter>\n<parameter=new_string>y\n</parameter>\n</function>\n</tool_call>"


def messages(task: str, pairs: int, edits: tuple[int, ...]) -> list[dict]:
    out = [{"role": "system", "content": "SYS"}, {"role": "user", "content": "TASK"}]
    for index in range(pairs):
        out += [{"role": "assistant", "content": f"<think>t</think>A{index}" + (EDIT if index in edits else "*last*" if index == pairs - 1 else "")},
                {"role": "user", "content": "<tool_response>\n" + "o" * 40 + f"{index}\n</tool_response>"}]
    return out + [{"role": "assistant", "content": "<think>t</think>done."}]


def a_round(tmp_path: Path) -> tuple[Path, Path]:
    """Three tasks: one whose record is admitted as it is, one repaired by the tail window, one held out."""
    originals = tmp_path / "lf.json"
    originals.write_text(json.dumps([
        {"_instance_id": "o__keep-1", "_agent_type": "cc", "_score": {}, "messages": messages("o__keep-1", 2, (0,))},
        {"_instance_id": "o__long-2", "_agent_type": "cc", "_score": {}, "messages": messages("o__long-2", 6, (0, 5))},
        {"_instance_id": "o__held-3", "_agent_type": "cc", "_score": {}, "messages": messages("o__held-3", 3, (1,))}]))
    admitted = tmp_path / "lf.admitted.json"
    kept = json.loads(originals.read_text())
    windowed = {"_instance_id": "o__long-2", "_agent_type": "cc", "_score": {}, "messages": messages("o__long-2", 3, (2,)),
                "_admission": {"repair": "tail_window", "parent_sha256": signal.digest(json.dumps(kept[1]["messages"], sort_keys=True))}}
    admitted.write_text(json.dumps([kept[0], windowed, {**kept[2], "_admission": {"repair": "tail_window", "parent_sha256": "0" * 12}}]))
    return originals, admitted


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_the_arms_are_built_from_the_same_trials_with_one_budget_and_a_frozen_development_set(tmp_path):
    originals, admitted = a_round(tmp_path)
    out = tmp_path / "contrast"
    manifest = prepare.prepare(originals, admitted, holdout=["o__held"], seed=1, tokenizer=CharTokenizer(), cutoff_len=10_000, out=out)
    assert manifest["development"]["repositories"] == ["o__held"] and manifest["training_repositories"] == ["o__keep", "o__long"]
    arms = {arm: [json.loads(line) for line in (out / f"{arm}.jsonl").read_text().splitlines()] for arm in ("head", "tail")}
    # the admitted record of the held-out task does not derive from its original: it is refused, wherever it is
    assert manifest["refused"] == [{"instance": "o__held-3", "reason": "the admitted record does not derive from the original"}]
    assert sorted(row["task"] for row in arms["head"]) == sorted(row["task"] for row in arms["tail"]) == ["o__keep-1", "o__long-2"]
    for head, tail in zip(arms["head"], arms["tail"]):
        assert head["input_ids"] == tail["input_ids"] or head["task"] == "o__long-2"          # the same trials, represented two ways
        assert sum(label != -100 for label in head["labels"]) == sum(label != -100 for label in tail["labels"]) > 0
        assert len(head["input_ids"]) == len(head["labels"]) and len(head["labels"]) <= 10_000
    budgets = {pair["instance"]: pair for pair in manifest["pairs"]}
    # supervised = token positions with a label, before the budget rule; the budget is the smaller of the two
    assert 0 < budgets["o__long-2"]["supervised"]["tail"] < budgets["o__long-2"]["supervised"]["head"]
    assert budgets["o__long-2"]["budget"] == budgets["o__long-2"]["supervised"]["tail"] < budgets["o__long-2"]["supervised"]["head"]
    assert budgets["o__keep-1"]["budget"] == budgets["o__keep-1"]["supervised"]["head"] == budgets["o__keep-1"]["supervised"]["tail"]
    assert manifest["arms"]["head"]["sha256"] == sha(out / "head.jsonl") != manifest["arms"]["tail"]["sha256"] == sha(out / "tail.jsonl")
    assert manifest["development"]["sha256"] == sha(out / "dev.jsonl") and manifest["development"]["rows"] == 1
    dev = json.loads((out / "dev.jsonl").read_text().splitlines()[0])
    assert dev["task"] == "o__held-3" and len(dev["input_ids"]) == len(dev["labels"]) and sum(label != -100 for label in dev["labels"]) > 0
    # the same seed gives the same arms; another seed moves which positions are supervised
    again = prepare.prepare(originals, admitted, holdout=["o__held"], seed=1, tokenizer=CharTokenizer(), cutoff_len=10_000, out=tmp_path / "again")
    assert again["arms"] == manifest["arms"]
    other = prepare.prepare(originals, admitted, holdout=["o__held"], seed=2, tokenizer=CharTokenizer(), cutoff_len=10_000, out=tmp_path / "other")
    assert other["arms"]["head"]["sha256"] != manifest["arms"]["head"]["sha256"] or other["arms"]["tail"]["sha256"] != manifest["arms"]["tail"]["sha256"]
    assert manifest["sources"] == {"o__keep-1": {"parent_sha256": signal.digest(json.dumps(json.loads(originals.read_text())[0]["messages"], sort_keys=True))},
                                  "o__long-2": {"parent_sha256": budgets["o__long-2"]["parent_sha256"]}}


def test_a_development_repository_that_is_in_no_record_is_an_error(tmp_path):
    originals, admitted = a_round(tmp_path)
    with pytest.raises(ValueError, match="o__nobody"):
        prepare.prepare(originals, admitted, holdout=["o__nobody"], seed=1, tokenizer=CharTokenizer(), cutoff_len=10_000, out=tmp_path / "c")


def test_the_contrast_is_scored_on_the_frozen_rows_and_refuses_a_run_of_another_mix(tmp_path):
    torch = pytest.importorskip("torch")
    pytest.importorskip("transformers")
    from transformers import GPT2Config, GPT2LMHeadModel

    originals, admitted = a_round(tmp_path)
    out = tmp_path / "contrast"
    manifest = prepare.prepare(originals, admitted, holdout=["o__held", "o__keep"], seed=1, tokenizer=CharTokenizer(), cutoff_len=512, out=out)
    assert manifest["development"]["rows"] == 2 and [json.loads(line)["task"] for line in (out / "head.jsonl").read_text().splitlines()] == ["o__long-2"]
    torch.manual_seed(0)
    model = GPT2LMHeadModel(GPT2Config(vocab_size=256, n_positions=512, n_embd=16, n_layer=1, n_head=2, bos_token_id=1, eos_token_id=2)).eval()
    dev = signal.load_development(out / "dev.jsonl", manifest)
    rows = signal.score_rows(model, dev)
    assert len(rows) == 2 and all(row["tokens"] > 0 for row in rows) and [row["repo"] for row in rows] == ["o__held", "o__keep"]
    head = {"mix_manifest_sha256": manifest["arms"]["head"]["sha256"], "checkpoint_sha256": "c" * 64}
    tail = {"mix_manifest_sha256": manifest["arms"]["tail"]["sha256"], "checkpoint_sha256": "d" * 64}
    assert signal.arm_of(head, manifest) == "head" and signal.arm_of(tail, manifest) == "tail"
    with pytest.raises(ValueError, match="neither arm"):
        signal.arm_of({"mix_manifest_sha256": "0" * 64}, manifest)
    with pytest.raises(ValueError, match="another mix"):
        signal.arm_of({"mix_manifest_sha256": manifest["arms"]["tail"]["sha256"], "expected": "head"}, manifest, expected="head")
    result = signal.contrast(rows, rows)
    assert result["U"] == 0.0 and result["repositories"] == {"o__held": 0.0, "o__keep": 0.0}
    # a development file that is not the frozen one, or two runs of one arm, are refused rather than scored
    lines = (out / "dev.jsonl").read_text().splitlines()
    (out / "dev.jsonl").write_text("\n".join(lines[:1]) + "\n")
    with pytest.raises(ValueError, match="development rows"):
        signal.load_development(out / "dev.jsonl", manifest)
    (out / "dev.jsonl").write_text("\n".join(lines) + "\n")
    with pytest.raises(ValueError, match="same arm"):
        signal.contrast_of(head, head, manifest)


def test_the_command_line_scores_the_two_arms_of_an_identity_run(tmp_path):
    pytest.importorskip("torch")
    pytest.importorskip("transformers")
    from transformers import GPT2Config, GPT2LMHeadModel

    originals, admitted = a_round(tmp_path)
    out = tmp_path / "contrast"
    manifest = prepare.prepare(originals, admitted, holdout=["o__held"], seed=1, tokenizer=CharTokenizer(), cutoff_len=512, out=out)
    model = tmp_path / "tiny-model"
    GPT2LMHeadModel(GPT2Config(vocab_size=256, n_positions=512, n_embd=16, n_layer=1, n_head=2, bos_token_id=1, eos_token_id=2)).save_pretrained(model)
    (out / "head-receipt.json").write_text(json.dumps({"mix_manifest_sha256": manifest["arms"]["head"]["sha256"]}))
    (out / "tail-receipt.json").write_text(json.dumps({"mix_manifest_sha256": manifest["arms"]["tail"]["sha256"]}))
    result = subprocess_run([sys.executable, str(ROOT / "scripts/training_signal.py"), "--manifest", str(out / "contrast.json"), "--tokenizer", "char",
                             "--candidate-receipt", str(out / "head-receipt.json"), "--control-receipt", str(out / "tail-receipt.json"),
                             "--candidate", str(model), "--control", str(model), "--out", str(out / "u.json")])
    assert result.returncode == 0, result.stderr
    assert json.loads((out / "u.json").read_text())["contrast"]["U"] == 0.0


def subprocess_run(command: list[str]):
    import subprocess
    return subprocess.run(command, capture_output=True, text=True)
