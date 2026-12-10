"""blocks/trainer/scripts/receipt_plant.py and `round_receipt.py --plant`: what a training run was made of, pinned.

A child that is an adapter on a base, trained by a collector on a mix of lessons, is only comparable with its
siblings when every one of those parts is the same as the receipt says. The plant hashes each input's bytes; the
receipt carries the hashes; and verification refuses the receipt when a file changed under the same name, be it
the adapter or the mix.
"""

from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "blocks" / "trainer" / "scripts"


def load(name: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(name, module)
    spec.loader.exec_module(module)
    return module


plant_tools = load("receipt_plant")


def run_at(tmp_path: Path) -> tuple[Path, Path, Path]:
    """A run directory holding a checkpoint, a parent adapter, a mix and a plant; returns (plant, adapter, mix)."""
    run = tmp_path / "run"
    checkpoint = run / "checkpoint"
    checkpoint.mkdir(parents=True)
    (checkpoint / "adapter_config.json").write_text('{"r": 16}\n')
    (checkpoint / "trainer_log.jsonl").write_text('{"loss": 1.5}\n')
    adapter = run / "parent-adapter"
    adapter.mkdir()
    (adapter / "adapter_config.json").write_text('{"r": 16}\n')
    (adapter / "adapter_model.safetensors").write_bytes(b"parent weights")
    mix = run / "mix.jsonl"
    mix.write_text('{"task": "o__r-1"}\n{"task": "o__r-2"}\n')
    for name in ("base", "collector"):
        (run / f"{name}.profile.json").write_text('{"served_names": {"base": "qwen35-4b"}}\n')
    (run / "tokenizer").mkdir()
    (run / "tokenizer" / "tokenizer.json").write_text("{}\n")
    plant = run / "plant.json"
    plant.write_text(json.dumps({
        "base": "base.profile.json", "adapter": "parent-adapter", "collector": "collector.profile.json",
        "tokenizer_template": "tokenizer", "mix": "mix.jsonl", "renderer": "tool-bounded-v1", "quantization": "nf4",
        "labels": {"student": 12000, "teacher": 34000}, "steps": 310}))
    return plant, adapter, mix


def receipt_of(plant: Path, name: str = "round_receipt.json") -> Path:
    checkpoint = plant.parent / "checkpoint"
    out = checkpoint / name
    run = subprocess.run([sys.executable, str(SCRIPTS / "round_receipt.py"), "--checkpoint-path", str(checkpoint),
                          "--out", str(out), "--plant", str(plant)], capture_output=True, text=True, check=False)
    assert run.returncode == 0, run.stderr
    return out


def test_a_child_s_own_weights_are_told_apart_whatever_their_size(tmp_path: Path, capsys) -> None:
    """An adapter is one weight file far above the size at which the receipt's manifest hash counts a file by name and
    size only, so two children of one parent have one manifest hash. Their weights are hashed by their bytes too, and
    a receipt refuses the checkpoint whose weights changed under the same name."""
    first, _, _ = run_at(tmp_path / "first")
    second, _, _ = run_at(tmp_path / "second")
    limit = plant_tools.receipt_tools.HASH_SIZE_LIMIT
    for plant, byte in ((first, b"\1"), (second, b"\2")):
        (plant.parent / "checkpoint" / "adapter_model.safetensors").write_bytes(byte * (limit + 1))
    one, two = (json.loads(receipt_of(plant).read_text()) for plant in (first, second))
    assert one["checkpoint_sha256"] == two["checkpoint_sha256"]            # the same names and sizes
    assert one["weights"]["files"] == 1 and one["weights"]["sha256"] != two["weights"]["sha256"]
    assert plant_tools.main(["verify", "--receipt", str(first.parent / "checkpoint" / "round_receipt.json")]) == 0
    (first.parent / "checkpoint" / "adapter_model.safetensors").write_bytes(b"\3" * (limit + 1))   # another child's, same size
    assert plant_tools.main(["verify", "--receipt", str(first.parent / "checkpoint" / "round_receipt.json")]) == 3
    assert "weights" in capsys.readouterr().out
    identity = first.parent / "checkpoint" / "legoflow_identity_checkpoint.json"
    identity.write_text(json.dumps({"fake_train": True, "base_model": "student"}))
    identity_receipt = json.loads(receipt_of(first, "identity.json").read_text())
    assert identity_receipt["training"] == "identity" and "weights" not in identity_receipt     # the base by design


def test_the_plant_hashes_every_named_input_and_names_what_moved(tmp_path: Path) -> None:
    plant, adapter, mix = run_at(tmp_path)
    hashed = plant_tools.plant_of(plant)
    assert set(hashed["inputs"]) == {"base", "adapter", "collector", "tokenizer_template", "mix"}
    assert hashed["inputs"]["adapter"]["files"] == 2 and hashed["inputs"]["mix"]["files"] == 1
    assert (hashed["strings"], hashed["labels"], hashed["steps"]) == ({"renderer": "tool-bounded-v1", "quantization": "nf4"},
                                                                     {"student": 12000, "teacher": 34000}, 310)
    assert plant_tools.moved(hashed) == []
    (adapter / "adapter_model.safetensors").write_bytes(b"other weights")     # another run's adapter, same names
    assert plant_tools.moved(hashed) == [f"adapter: {adapter.resolve()} changed since the receipt was written"]
    assert plant_tools.moved(hashed)[0].startswith("adapter") and hashed["inputs"]["adapter"]["sha256"] != plant_tools.plant_of(plant)["inputs"]["adapter"]["sha256"]
    assert plant_tools.plant_of(plant)["inputs"]["adapter"]["sha256"] != hashed["inputs"]["adapter"]["sha256"]
    mix.write_text(mix.read_text() + '{"task": "o__r-3"}\n')
    assert [problem.split(":")[0] for problem in plant_tools.moved(hashed)] == ["adapter", "mix"]


def test_verification_refuses_a_changed_adapter_or_a_changed_mix_before_any_evaluation(tmp_path: Path, capsys) -> None:
    plant, adapter, mix = run_at(tmp_path)
    receipt_path = receipt_of(plant)
    receipt = json.loads(receipt_path.read_text())
    assert (receipt["schema"], receipt["n_instances"]) == ("legoflow.round_receipt.v1", None)
    assert set(receipt["plant"]["inputs"]) == {"base", "adapter", "collector", "tokenizer_template", "mix"}
    assert receipt["plant_sha256"] == plant_tools.digest(receipt["plant"])
    assert plant_tools.main(["verify", "--receipt", str(receipt_path)]) == 0
    assert "holds" in capsys.readouterr().out
    before = (adapter / "adapter_model.safetensors").read_bytes()
    (adapter / "adapter_model.safetensors").write_bytes(b"another child's weights")
    assert plant_tools.main(["verify", "--receipt", str(receipt_path)]) == 3
    assert "adapter" in capsys.readouterr().out and json.loads(receipt_path.read_text())["n_instances"] == receipt["n_instances"]
    (adapter / "adapter_model.safetensors").write_bytes(before)
    assert plant_tools.main(["verify", "--receipt", str(receipt_path)]) == 0
    mix.write_text(mix.read_text().replace("o__r-2", "o__r-9"))                # another mix under the same name
    assert plant_tools.main(["verify", "--receipt", str(receipt_path)]) == 3
    assert "mix:" in capsys.readouterr().out


def test_verification_covers_the_checkpoint_and_a_receipt_changed_by_hand(tmp_path: Path, capsys) -> None:
    plant, _, _ = run_at(tmp_path)
    receipt_path = receipt_of(plant)
    (plant.parent / "checkpoint" / "extra.bin").write_bytes(b"added later")
    assert plant_tools.main(["verify", "--receipt", str(receipt_path)]) == 3
    assert "checkpoint:" in capsys.readouterr().out
    assert plant_tools.main(["verify", "--receipt", str(receipt_path), "--skip-checkpoint"]) == 0
    receipt = json.loads(receipt_path.read_text())
    receipt["plant"]["steps"] = 999
    receipt_path.write_text(json.dumps(receipt))
    assert plant_tools.main(["verify", "--receipt", str(receipt_path)]) == 3
    assert "changed by hand" in capsys.readouterr().out
    assert plant_tools.main(["show", "--plant", str(plant.parent / "absent.json")]) == 2


def test_a_receipt_written_where_the_training_ran_is_read_where_the_next_round_is_planned(tmp_path: Path, monkeypatch) -> None:
    """The card is on one machine and the plan is made on another. A path inside the repository is written as the
    repository names it, and is found again wherever the repository stands; the weights' hash is the weights'."""
    plant, adapter, mix = run_at(tmp_path / "machine-a" / "repo")
    checkpoint = plant.parent / "checkpoint"
    (checkpoint / "adapter_model.safetensors").write_bytes(b"the adapter's weights")
    (checkpoint / "training_args.bin").write_bytes(b"how this run was configured")
    monkeypatch.setattr(plant_tools, "ROOT", tmp_path / "machine-a" / "repo")
    grown = plant_tools.plant_of(plant)
    assert grown["inputs"]["adapter"]["path"] == "run/parent-adapter" and grown["inputs"]["mix"]["path"] == "run/mix.jsonl"
    assert plant_tools.portable(checkpoint) == "run/checkpoint" and plant_tools.portable(Path("/elsewhere")) == "/elsewhere"
    (tmp_path / "machine-b").mkdir()
    shutil.move(str(tmp_path / "machine-a" / "repo"), str(tmp_path / "machine-b" / "repo"))
    monkeypatch.setattr(plant_tools, "ROOT", tmp_path / "machine-b" / "repo")
    assert plant_tools.moved(grown) == []                                # nothing moved: the repository did
    (tmp_path / "machine-b" / "repo" / "run" / "parent-adapter" / "adapter_model.safetensors").write_bytes(b"another adapter")
    assert plant_tools.moved(grown) == ["adapter: run/parent-adapter changed since the receipt was written"]
    twins = [tmp_path / "one", tmp_path / "two"]
    for index, folder in enumerate(twins):
        folder.mkdir()
        (folder / "adapter_model.safetensors").write_bytes(b"the same weights")
        (folder / "adapter_config.json").write_text('{"r": 16}\n')
        (folder / "training_args.bin").write_bytes(f"configured differently {index}".encode())
    assert plant_tools.weights_of(twins[0]) == plant_tools.weights_of(twins[1]) == {"sha256": plant_tools.weights_of(twins[0])["sha256"], "files": 1}
    assert plant_tools.located("run/checkpoint") == tmp_path / "machine-b" / "repo" / "run" / "checkpoint"


def test_dpo_merged_base_and_objective_plant_verification(tmp_path: Path, capsys) -> None:
    s1_plant, _, _ = run_at(tmp_path / "s1")
    s1_receipt_path = receipt_of(s1_plant)
    run = tmp_path / "s2"
    ckpt = run / "checkpoint"
    ckpt.mkdir(parents=True)
    (ckpt / "adapter_config.json").write_text('{"r": 32}\n')
    (ckpt / "adapter_model.safetensors").write_bytes(b"s2 dpo weights")
    merged = run / "s1-merged"
    merged.mkdir()
    (merged / "config.json").write_text('{"model_type": "qwen3"}\n')
    (merged / "model.safetensors").write_bytes(b"merged weights")
    dpo_ep = run / "dpo_episodes.jsonl"
    dpo_ep.write_text('{"task": "o__r-1", "pair_type": "turn_zero"}\n')
    mix = run / "mix.json"
    mix.write_text('{"selected": []}\n')
    cfg = run / "request.json"
    cfg.write_text('{"objective": "dpo_nll"}\n')
    p_file = run / "plant.json"
    p_file.write_text(json.dumps({
        "s1_receipt": str(s1_receipt_path),
        "merged_base": "s1-merged",
        "dpo_dataset": "dpo_episodes.jsonl",
        "mix": "mix.json",
        "config": "request.json",
        "renderer": "decision_windows.dpo.v1",
        "quantization": "bf16-dpo",
        "objective": "dpo_nll",
    }))
    out_receipt = run / "checkpoint" / "round_receipt.json"
    res = subprocess.run(
        [sys.executable, str(SCRIPTS / "round_receipt.py"), "--checkpoint-path", str(ckpt),
         "--out", str(out_receipt), "--plant", str(p_file)],
        capture_output=True, text=True, check=False,
    )
    assert res.returncode == 0, res.stderr
    assert plant_tools.main(["verify", "--receipt", str(out_receipt)]) == 0
    receipt = json.loads(out_receipt.read_text())
    assert set(receipt["plant"]["inputs"]) == {"s1_receipt", "merged_base", "dpo_dataset", "mix", "config"}
    assert receipt["plant"]["strings"]["objective"] == "dpo_nll"

    # Mutating dpo_dataset invalidates receipt verification.
    dpo_ep.write_text('{"task": "o__r-2", "pair_type": "turn_zero"}\n')
    assert plant_tools.main(["verify", "--receipt", str(out_receipt)]) == 3
    assert "dpo_dataset" in capsys.readouterr().out

