"""blocks/evaluator/scripts/serving_profile.py: what a model served for an evaluation is, and the command that serves it.

An evaluation has to know exactly which weights answered it: a base model at a revision, with or without a named
adapter. The profile pins both by hash, fixes the server's limits, and becomes the vLLM arguments, the environment
the server runs in and the `llm_api` values the Evaluator's proxy points at. The key is never in it.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "blocks" / "evaluator" / "scripts" / "serving_profile.py"
spec = importlib.util.spec_from_file_location("serving_profile", SCRIPT)
assert spec is not None and spec.loader is not None
serving = importlib.util.module_from_spec(spec)
spec.loader.exec_module(serving)


def base_at(root: Path, config: str = '{"model_type": "qwen3_5", "hidden_size": 8}\n') -> Path:
    """A base model directory as a download leaves it: a config and two weight files."""
    folder = root / "base"
    folder.mkdir(parents=True)
    (folder / "config.json").write_text(config)
    (folder / "model-00001-of-00002.safetensors").write_bytes(b"0123456789")
    (folder / "model-00002-of-00002.safetensors").write_bytes(b"012345")
    return folder


def adapter_at(root: Path, rank: int = 16) -> Path:
    folder = root / "adapter"
    folder.mkdir(parents=True)
    (folder / "adapter_config.json").write_text(json.dumps({"r": rank, "base_model_name_or_path": "qwen35-4b"}))
    (folder / "adapter_model.safetensors").write_bytes(b"adapter weights")
    return folder


def request(base: Path | str, adapter: Path | None = None, **extra) -> dict:
    return {"base": str(base), "name": "qwen35-4b", "gpu": [2], "cache_root": str(Path(base).parent / "home"),
            "port": 8100, "adapter": {"name": "student", "path": str(adapter)} if adapter else None, **extra}


def test_the_profile_pins_the_base_and_the_adapter_and_becomes_vllm_s_arguments(tmp_path: Path) -> None:
    profile = serving.profile_of(request(base_at(tmp_path), adapter_at(tmp_path)))
    assert profile["schema"] == serving.SCHEMA
    assert profile["base"]["identity"]["kind"] == "directory" and len(profile["base"]["identity"]["weights_sha256"]) == 64
    assert (profile["adapter"]["name"], profile["adapter"]["rank"]) == ("student", 16)
    assert len(profile["adapter"]["sha256"]["adapter_model.safetensors"]) == 64
    assert profile["served_names"] == {"base": "qwen35-4b", "student": "student"}
    args = serving.vllm_arguments(profile)
    for flag, value in (("--lora-modules", f"student={tmp_path / 'adapter'}"), ("--max-lora-rank", "16"),
                        ("--max-model-len", "24576"), ("--gpu-memory-utilization", "0.92"), ("--max-num-seqs", "4"),
                        ("--tool-call-parser", "qwen3_coder"), ("--tensor-parallel-size", "1")):
        assert args[args.index(flag) + 1] == value
    assert "--enable-lora" in args and "--enable-auto-tool-choice" in args
    assert args[args.index("--default-chat-template-kwargs") + 1] == '{"enable_thinking": false}'
    assert args[args.index("--host") + 1] == "127.0.0.1" and args[args.index("--port") + 1] == "8100"
    assert "--quantization" not in args and "--revision" not in args
    assert not any("key" in part.lower() for part in args)                 # the key is never an argument of the profile
    environment = serving.environment_of(profile)
    assert environment["CUDA_VISIBLE_DEVICES"] == "2" and environment["HF_HOME"] == str(tmp_path / "home" / "hf")
    assert environment["VLLM_CACHE_ROOT"] == str(tmp_path / "home" / "cache" / "vllm")
    api = serving.llm_api_of(profile, "http://127.0.0.1:8100/v1")
    assert (api["model"], api["api_base_url"], api["input_cost_per_token"]) == ("openai/student", "http://127.0.0.1:8100/v1", 0.0)
    assert api["chat_template_kwargs"] == {"enable_thinking": False}
    assert "key" not in json.dumps(api).lower()


def test_a_changed_byte_in_either_moves_the_profile(tmp_path: Path) -> None:
    base, adapter = base_at(tmp_path), adapter_at(tmp_path)
    before = serving.profile_of(request(base, adapter))
    (adapter / "adapter_model.safetensors").write_bytes(b"adapter weights, trained")
    after = serving.profile_of(request(base, adapter))
    assert after["adapter"]["sha256"] != before["adapter"]["sha256"] and after["profile_sha256"] != before["profile_sha256"]
    (base / "config.json").write_text('{"model_type": "qwen3_5", "hidden_size": 16}\n')
    moved = serving.profile_of(request(base, adapter))
    assert moved["base"]["identity"]["config_sha256"] != before["base"]["identity"]["config_sha256"]
    (base / "model-00002-of-00002.safetensors").write_bytes(b"543210")                  # other bytes, the same size
    reshard = serving.profile_of(request(base, adapter))
    assert reshard["base"]["identity"]["weights_sha256"] != moved["base"]["identity"]["weights_sha256"]
    assert serving.profile_of(request(base, adapter))["profile_sha256"] == reshard["profile_sha256"]   # and nothing else does


def test_a_base_without_an_adapter_is_served_under_its_own_name_and_can_be_quantized_or_at_a_revision(tmp_path: Path) -> None:
    profile = serving.profile_of(request(base_at(tmp_path)))
    assert profile["adapter"] is None and profile["served_names"] == {"base": "qwen35-4b"}
    assert "--enable-lora" not in serving.vllm_arguments(profile)
    assert serving.llm_api_of(profile, "http://h:8000/v1")["model"] == "openai/qwen35-4b"
    quantized = serving.profile_of(request(base_at(tmp_path / "second"), quantization="awq_marlin",
                                            thinking=True, limits={"max_model_len": 8192}))
    args = serving.vllm_arguments(quantized)
    assert args[args.index("--quantization") + 1] == "awq_marlin" and "--revision" not in args
    assert args[args.index("--max-model-len") + 1] == "8192" and "--default-chat-template-kwargs" not in args
    assert quantized["limits"]["max_num_seqs"] == 4                          # the other limits keep their defaults
    hub = serving.vllm_arguments(serving.profile_of(request("Qwen/Qwen3.5-4B", cache_root=str(tmp_path / "home"),
                                                              revision="abc123", quantization="awq")))
    assert hub[hub.index("--revision") + 1] == "abc123" and hub[hub.index("--quantization") + 1] == "awq"


def test_an_adapter_without_its_files_or_a_base_that_is_nowhere_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="adapter_config.json"):
        serving.profile_of(request(base_at(tmp_path), tmp_path / "absent"))
    with pytest.raises(ValueError, match="revision"):
        serving.profile_of(request("Qwen/Qwen3.5-4B", cache_root=str(tmp_path / "home")))
    pinned = serving.profile_of(request("Qwen/Qwen3.5-4B", cache_root=str(tmp_path / "home"), revision="f" * 40))
    assert (pinned["base"]["identity"]["kind"], pinned["base"]["revision"]) == ("hub", "f" * 40)


def test_the_launcher_prints_the_command_of_a_request_without_starting_anything(tmp_path: Path) -> None:
    """`serve_local_model.sh SERVING_REQUEST=<file> PRINT_COMMAND_ONLY=1` shows the exact vLLM command, with the key
    masked, and writes the profile beside the request. Nothing is started."""
    adapter = adapter_at(tmp_path)
    request_path, config = tmp_path / "student.json", tmp_path / "config.yaml"
    request_path.write_text(json.dumps(request(base_at(tmp_path), adapter)))
    config.write_text("runtime_info:\n  input: {}\n")
    (tmp_path / "vllm").write_text("#!/bin/sh\necho 'the server must not start'\n")
    environment = {**os.environ, "EVAL_CONFIG": str(config), "SERVING_REQUEST": str(request_path),
                   "VLLM_BIN": str(tmp_path / "vllm"), "VLLM_CONDA_ENV": "", "API_KEY": "not-a-key",
                   "PRINT_COMMAND_ONLY": "1", "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}"}
    run = subprocess.run(["bash", str(SCRIPT.with_name("serve_local_model.sh"))], env=environment,
                         capture_output=True, text=True, check=False)
    assert run.returncode == 0, run.stderr
    assert "--lora-modules" in run.stdout and f"student={adapter}" in run.stdout
    assert "--default-chat-template-kwargs" in run.stdout and "--max-lora-rank 16" in run.stdout
    assert "api-key" in run.stdout and "not-a-key" not in run.stdout + run.stderr
    assert "must not start" not in run.stdout
    assert (tmp_path / "student.profile.json").is_file() and (tmp_path / "student.profile.args").is_file()
    traced = subprocess.run(["bash", "-x", str(SCRIPT.with_name("serve_local_model.sh"))], env=environment,
                            capture_output=True, text=True, check=False)
    assert traced.returncode == 1 and "must not run under set -x" in traced.stderr
    assert "not-a-key" not in traced.stdout + traced.stderr                     # refused before the key was ever expanded


def test_an_adapter_without_a_name_a_mistyped_limit_and_another_base_are_caught(tmp_path: Path, capsys) -> None:
    base, adapter = base_at(tmp_path), adapter_at(tmp_path)
    for name in (" ", "a=b", "two words"):
        with pytest.raises(ValueError, match="served name"):
            serving.profile_of({**request(base), "adapter": {"name": name, "path": str(adapter)}})
    with pytest.raises(ValueError, match="max_model_lenx"):
        serving.profile_of(request(base, limits={"max_model_lenx": 4096}))
    with pytest.raises(ValueError, match="positive whole number"):
        serving.profile_of(request(base, limits={"max_model_len": "four thousand"}))
    with pytest.raises(ValueError, match="at most 1"):
        serving.profile_of(request(base, limits={"gpu_memory_utilization": 1.5}))
    foreign = adapter_at(tmp_path / "other")
    (foreign / "adapter_config.json").write_text(json.dumps({"r": 16, "base_model_name_or_path": "Qwen/Qwen3.5-9B"}))
    serving.profile_of({**request(base), "adapter": {"name": "student", "path": str(foreign)}})
    assert "trained on Qwen/Qwen3.5-9B" in capsys.readouterr().err
    cached = tmp_path / "hf" / "hub" / "models--Qwen--Qwen3.5-4B" / "snapshots" / ("f" * 40)
    cached.mkdir(parents=True)                                               # the documented layout: a cache copy
    (cached / "model.safetensors").write_bytes(b"0123456789")
    (cached / "config.json").write_text("{}\n")
    own = serving.profile_of({**request(cached), "adapter": {"name": "student", "path": str(adapter)}})
    assert own["adapter"]["base_model_name_or_path"] == "qwen35-4b" and capsys.readouterr().err == ""
    (adapter / "adapter_config.json").write_text(json.dumps({"r": 16, "base_model_name_or_path": "Qwen/Qwen3.5-4B"}))
    serving.profile_of({**request(cached), "adapter": {"name": "student", "path": str(adapter)}})
    assert capsys.readouterr().err == ""                                          # the Hub id the cache path holds: the same base
    (tmp_path / "empty").mkdir()
    with pytest.raises(ValueError, match="no weight file"):
        serving.profile_of(request(tmp_path / "empty"))                         # a directory with no weights is no base


def test_main_writes_the_profile_the_argument_file_and_what_a_shell_can_read(tmp_path: Path, capsys) -> None:
    adapter = adapter_at(tmp_path)
    path = tmp_path / "request.json"
    path.write_text(json.dumps(request(base_at(tmp_path), adapter)))
    out, args_file = tmp_path / "profile.json", tmp_path / "args.txt"
    assert serving.main(["--request", str(path), "--out", str(out), "--args-file", str(args_file), "--print", "sh"]) == 0
    saved = json.loads(out.read_text())
    assert saved["profile_sha256"] == serving.profile_of(request(tmp_path / "base", adapter))["profile_sha256"]
    assert args_file.read_text().splitlines() == serving.vllm_arguments(saved)
    lines = dict(line.split("=", 1) for line in capsys.readouterr().out.splitlines())
    assert (lines["MODEL_PATH"], lines["MODEL_NAME"], lines["EVAL_MODEL_NAME"]) == (str(tmp_path / "base"), "qwen35-4b", "student")
    assert (lines["CUDA_VISIBLE_DEVICES"], lines["ARGS_FILE"]) == ("2", str(args_file))
    assert "API_KEY" not in lines and "=" not in lines["HF_HOME"]
    assert serving.main(["--request", str(tmp_path / "absent.json")]) == 2
