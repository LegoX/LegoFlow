"""blocks/trainer/scripts/qlora_config.py and train_qlora.sh: the one-card training profile.

The plan is validated on a single 24 GB card with a quantized model of at most 9B: a 4-bit NF4 base with a LoRA
adapter trained on it (QLoRA), one sequence at a time, 4,096 tokens a sequence. The config turns a request into the
YAML LLaMA-Factory takes and says what is wrong with a request before anything is run; the launcher shows its plan
without running it. The optimizer step itself needs the card and is not exercised here.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest
import yaml

SCRIPTS = Path(__file__).resolve().parents[1] / "blocks" / "trainer" / "scripts"
spec = importlib.util.spec_from_file_location("qlora_config", SCRIPTS / "qlora_config.py")
assert spec is not None and spec.loader is not None
qlora = importlib.util.module_from_spec(spec)
spec.loader.exec_module(qlora)


def request(tmp_path: Path, **extra) -> dict:
    base = tmp_path / "base"
    base.mkdir(exist_ok=True)
    (base / "config.json").write_text('{"model_type": "qwen3_5"}\n')
    (base / "model.safetensors").write_bytes(b"0" * 16)
    data = tmp_path / "mix.json"
    data.write_text('{"messages": [{"role": "user", "content": "x"}, {"role": "assistant", "content": "y"}]}\n')
    return {"base": str(base), "dataset_file": str(data), "dataset_name": "round2", "output_dir": str(tmp_path / "run"),
            "gpu": 0, **extra}


def test_the_yaml_is_llama_factory_s_qlora_with_the_planned_settings(tmp_path: Path) -> None:
    parent = tmp_path / "parent"
    parent.mkdir()
    (parent / "adapter_config.json").write_text('{"r": 16}\n')
    made = qlora.training_yaml(request(tmp_path, parent_adapter=str(parent), steps=310), tmp_path / "run")
    config = yaml.safe_load(made["yaml"])
    assert (config["quantization_bit"], config["quantization_method"], config["double_quantization"]) == (4, "bnb", True)
    assert (config["finetuning_type"], config["lora_rank"], config["lora_alpha"], config["lora_target"]) == ("lora", 16, 32, "all")
    assert (config["cutoff_len"], config["enable_thinking"], config["template"]) == (4096, False, "qwen3_5")
    assert (config["per_device_train_batch_size"], config["gradient_accumulation_steps"], config["gradient_checkpointing"]) == (1, 16, True)
    assert config["max_steps"] == 310 and "num_train_epochs" not in config
    assert "tensor_parallel_size" not in config and config["flash_attn"] == "sdpa"   # not the trainer's to take; no flash build
    assert qlora.known_to_trainer("lora_rank") and qlora.known_to_trainer("bf16") and not qlora.known_to_trainer("tensor_parallel_size")
    assert all(qlora.known_to_trainer(key) for key in config), sorted(key for key in config if not qlora.known_to_trainer(key))
    assert set(made["dataset_info"]["round2"]["tags"]) == {"role_tag", "content_tag", "user_tag", "assistant_tag", "observation_tag",
                                               "system_tag", "function_tag"}                 # a tag left out reads as none
    assert config["mask_history"] is True and config["train_on_prompt"] is False       # a window teaches its last action
    assert config["adapter_name_or_path"] == str(parent) and "create_new_adapter" not in config   # the child continues it
    assert config["upcast_layernorm"] is True
    assert (config["dataset_dir"], config["dataset"]) == (str(tmp_path / "run"), "round2")
    info = made["dataset_info"]["round2"]                                                # the trainer's OpenAI reader, tools included
    assert (info["formatting"], info["columns"], info["file_name"]) == (
        "openai", {"messages": "messages", "tools": "tools"}, str(tmp_path / "mix.json"))
    assert info["tags"] == {"role_tag": "role", "content_tag": "content", "user_tag": "user", "assistant_tag": "assistant",
                           "observation_tag": "tool", "system_tag": "system", "function_tag": "function"}
    assert "upcast_layernorm" not in yaml.safe_load(qlora.training_yaml(request(tmp_path), tmp_path / "run")["yaml"])
    fresh = yaml.safe_load(qlora.training_yaml(request(tmp_path), tmp_path / "run")["yaml"])
    assert "adapter_name_or_path" not in fresh and fresh["num_train_epochs"] == 1.0 and "max_steps" not in fresh
    assert made["effective"] == {key: config[key] for key in ("model_name_or_path", "lora_rank", "cutoff_len", "max_steps")} | {
        "parent_adapter": str(parent), "quantization": "bnb-4bit-nf4"}


def test_pinned_hub_revision_mask_history_and_native_tokenized_path(tmp_path: Path) -> None:
    pinned = f"Qwen/Qwen3.5-4B@{'a' * 40}"
    out_dir = tmp_path / "run_old"
    made = qlora.training_yaml(request(tmp_path, base=pinned, output_dir=str(out_dir), mask_history=False), out_dir)
    config = yaml.safe_load(made["yaml"])
    assert config["model_name_or_path"] == "Qwen/Qwen3.5-4B"
    assert config["model_revision"] == "a" * 40
    assert config["mask_history"] is False
    assert config["tokenized_path"] == str(out_dir / "tokenized")
    assert all(qlora.known_to_trainer(key) for key in config)
    assert qlora.problems(request(tmp_path, base="Qwen/Qwen3.5-4B@")) != []


def test_a_request_that_cannot_run_is_said_before_anything_runs(tmp_path: Path) -> None:
    assert qlora.problems(request(tmp_path)) == []
    broken = request(tmp_path, parent_adapter=str(tmp_path / "absent"), steps=0, gpu="two", lora={"rank": 0}, cutoff_len="long")
    found = qlora.problems(broken)
    assert any("parent_adapter" in problem for problem in found) and any("steps" in problem for problem in found)
    assert any("gpu" in problem for problem in found) and any("lora.rank" in problem for problem in found)
    assert any("cutoff_len" in problem for problem in found)
    assert any("base" in problem for problem in qlora.problems({**request(tmp_path), "base": str(tmp_path / "nowhere")}))
    with pytest.raises(ValueError, match="cannot run"):
        qlora.training_yaml(broken, tmp_path / "run")


def test_the_launcher_s_plan_names_every_step_and_needs_the_card_only_to_run(tmp_path: Path) -> None:
    run = tmp_path / "run"
    request_path = tmp_path / "request.json"
    request_path.write_text(json.dumps(request(tmp_path, output_dir=str(run))))
    env = {**__import__("os").environ, "PATH": f"{tmp_path / 'bin'}:{__import__('os').environ['PATH']}"}
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "nvidia-smi").write_text("#!/bin/sh\necho '1024, 24576'\n")              # MiB used, MiB total
    for name in ("nvidia-smi",):
        (tmp_path / "bin" / name).chmod(0o755)
    (tmp_path / "bin" / "uv").write_text("#!/bin/sh\necho \"uv $*\"\n")
    (tmp_path / "bin" / "uv").chmod(0o755)
    (tmp_path / "lf").mkdir()
    (tmp_path / "lf" / "pyproject.toml").write_text("[project]\nname = 'llamafactory'\n")        # the pinned, read-only trainer
    script = SCRIPTS / "train_qlora.sh"

    def launch(factory: Path = tmp_path / "lf") -> subprocess.CompletedProcess:
        return subprocess.run(["bash", str(script), "--request", str(request_path), "--dry-run", "--env", str(tmp_path / "env"),
                               "--llama-factory", str(factory)], env=env, capture_output=True, text=True, check=False)

    done = launch()
    assert done.returncode == 0, done.stderr + done.stdout
    plan = done.stdout
    for step in ("build", "bitsandbytes", "check_records.py", "llamafactory-cli train", "train.yaml", "peak_vram", "trainer_state"):
        assert step in plan, step
    assert (run / "train.yaml").is_file() and (run / "dataset_info.json").is_file() and not (tmp_path / "env").exists()
    assert not list(run.glob("*.log"))
    absent = launch(factory=tmp_path / "elsewhere")                                               # no trainer there
    assert absent.returncode == 2 and "no LLaMA-Factory at" in absent.stderr
    (tmp_path / "bin" / "nvidia-smi").write_text("#!/bin/sh\necho '23000, 24576'\n")               # the card is taken
    busy = launch()
    assert busy.returncode == 3 and "in use" in busy.stderr
    (tmp_path / "bin" / "nvidia-smi").write_text("#!/bin/sh\necho '[N/A], 24576'\n")              # a card that reports no number
    silent = launch()
    assert silent.returncode == 2 and "not two numbers of MiB" in silent.stderr and "dry run" not in silent.stdout
    assert subprocess.run(["bash", str(script), "--request", str(tmp_path / "absent.json"), "--dry-run"],
                          env=env, capture_output=True, text=True, check=False).returncode == 2


def test_warmup_maps_legacy_ratio_or_steps_to_transformers_v5_warmup_steps(tmp_path: Path) -> None:
    default_cfg = yaml.safe_load(qlora.training_yaml(request(tmp_path, output_dir=str(tmp_path / "r0")), tmp_path / "r0")["yaml"])
    legacy_cfg = yaml.safe_load(qlora.training_yaml(request(tmp_path, warmup_ratio=0.0, output_dir=str(tmp_path / "r1")), tmp_path / "r1")["yaml"])
    steps_cfg = yaml.safe_load(qlora.training_yaml(request(tmp_path, warmup_ratio=0.2, warmup_steps=5, output_dir=str(tmp_path / "r2")), tmp_path / "r2")["yaml"])
    for cfg, expected in ((default_cfg, 0.1), (legacy_cfg, 0.0), (steps_cfg, 5)):
        assert cfg["warmup_steps"] == expected
        assert "warmup_ratio" not in cfg
        assert qlora.known_to_trainer("warmup_steps")
        assert all(qlora.known_to_trainer(key) for key in cfg)


def test_bf16_precision_omits_nf4_fields_and_train_qlora_dry_run_skips_bitsandbytes(tmp_path: Path) -> None:
    import os
    import subprocess
    import sys

    root = Path(__file__).resolve().parents[1]
    ds = tmp_path / "train.jsonl"
    ds.write_text('{"messages": [{"role": "user", "content": "hi"}], "tools": []}\n', encoding="utf-8")
    parent_dir = tmp_path / "parent"
    parent_dir.mkdir()
    (parent_dir / "adapter_config.json").write_text("{}", encoding="utf-8")
    out = tmp_path / "bf16_run"
    req = {
        "base": "Qwen/Qwen3.5-4B@851bf6e806efd8d0a36b00ddf55e13ccb7b8cd0a",
        "dataset_file": str(ds),
        "dataset_name": "r5",
        "output_dir": str(out),
        "cutoff_len": 16384,
        "precision": "bf16",
        "mask_history": False,
        "parent_adapter": str(parent_dir),
    }
    res = qlora.training_yaml(req, out)
    cfg = yaml.safe_load(res["yaml"])
    assert "quantization_bit" not in cfg
    assert "quantization_method" not in cfg
    assert "upcast_layernorm" not in cfg
    assert cfg["bf16"] is True and cfg["adapter_name_or_path"] == str(tmp_path / "parent")
    assert res["effective"]["quantization"] == "bf16-lora"

    bad = qlora.problems({**req, "precision": "fp8"})
    assert any("precision" in item for item in bad)

    # Verify train_qlora.sh --dry-run skips bitsandbytes under bf16 and requests it under nf4.
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_nvsmi = fake_bin / "nvidia-smi"
    fake_nvsmi.write_text("#!/bin/sh\necho '0, 81920'\n", encoding="utf-8")
    fake_nvsmi.chmod(0o755)
    env = {**os.environ, "PATH": f"{fake_bin}:{Path(sys.executable).parent}:{os.environ.get('PATH', '')}"}

    req_bf16 = tmp_path / "req_bf16.json"
    req_bf16.write_text(json.dumps(req), encoding="utf-8")
    p_bf16 = subprocess.run(
        ["bash", str(root / "blocks/trainer/scripts/train_qlora.sh"), "--request", str(req_bf16), "--dry-run"],
        capture_output=True, text=True, env=env, check=False,
    )
    assert p_bf16.returncode == 0, p_bf16.stderr
    assert "one card, bf16" in p_bf16.stdout and "bitsandbytes" not in p_bf16.stdout

    req_nf4 = tmp_path / "req_nf4.json"
    out_nf4 = tmp_path / "nf4_run"
    req_nf4.write_text(json.dumps({**req, "precision": "nf4", "output_dir": str(out_nf4)}), encoding="utf-8")
    p_nf4 = subprocess.run(
        ["bash", str(root / "blocks/trainer/scripts/train_qlora.sh"), "--request", str(req_nf4), "--dry-run"],
        capture_output=True, text=True, env=env, check=False,
    )
    assert p_nf4.returncode == 0, p_nf4.stderr
    assert "bitsandbytes" in p_nf4.stdout

