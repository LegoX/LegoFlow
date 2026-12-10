"""Zero-GPU CPU parity test between vLLM/HF serving template and QLoRA training preprocessing.

Loads the pinned ``Qwen/Qwen3.5-4B`` tokenizer (revision ``851bf6e806efd8d0a36b00ddf55e13ccb7b8cd0a``)
without model weights or GPUs, checks that stock LLaMA-Factory ``qwen3_5`` template rendering
diverges from the pinned HF/vLLM chat template, and proves that ``decision_windows.py`` +
``encode_native_sft.py`` + LLaMA-Factory ``get_dataset(tokenized_path=...)`` +
``SFTDataCollatorWith4DAttentionMask`` + ``check_records.py`` match the serving representation token
for token and round-trip cleanly through the ``qwen3_coder`` XML parser (including ``finish({})``).
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import re
import sys
import types
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
TRAINER_SCRIPTS = ROOT / "blocks" / "trainer" / "scripts"
PINNED_MODEL = "Qwen/Qwen3.5-4B"
PINNED_REVISION = "851bf6e806efd8d0a36b00ddf55e13ccb7b8cd0a"


def load_mod(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


probe_agent = load_mod("probe_agent", ROOT / "scripts" / "probe_agent.py")
make_lessons = load_mod("make_lessons", ROOT / "scripts" / "make_lessons.py")
decision_windows = load_mod("decision_windows", TRAINER_SCRIPTS / "decision_windows.py")
qlora_config = load_mod("qlora_config", TRAINER_SCRIPTS / "qlora_config.py")
check_records = load_mod("check_records", TRAINER_SCRIPTS / "check_records.py")


def parse_qwen3_coder_xml(text: str) -> list[tuple[str, dict]]:
    """Mirror vLLM's qwen3_coder XML parser on decoded assistant output."""
    calls = []
    call_re = re.compile(r"<tool_call>\s*<function=\s*([^\s<>]+)\s*(.*?)\s*</function>\s*</tool_call>", re.DOTALL)
    param_re = re.compile(r"<parameter=([^>\n]+)>\n?(.*?)\n?</parameter>", re.DOTALL)
    for fn_name, body in call_re.findall(text):
        args: dict[str, object] = {}
        for key, raw_val in param_re.findall(body):
            try:
                args[key] = json.loads(raw_val)
            except ValueError:
                args[key] = raw_val
        calls.append((fn_name.strip(), args))
    return calls


@pytest.fixture(scope="module")
def pinned_tokenizer():
    from transformers import AutoTokenizer

    try:
        return AutoTokenizer.from_pretrained(PINNED_MODEL, revision=PINNED_REVISION)
    except OSError as exc:
        pytest.skip(f"pinned Qwen3.5-4B tokenizer unavailable offline: {exc}")


def setup_lf_env(monkeypatch):
    """Allow CPU import of pinned LLaMA-Factory data pipeline on a laptop without GPU packages."""
    import transformers  # noqa: F401  (must load real transformers before stubs)

    monkeypatch.setenv("DISABLE_VERSION_CHECK", "1")
    lf_src = str(ROOT / "blocks" / "trainer" / "repos" / "LLaMA-Factory" / "src")
    if lf_src not in sys.path:
        monkeypatch.syspath_prepend(lf_src)
    for mod_name in ("peft", "peft.utils", "torchaudio", "av", "tyro", "trl"):
        if mod_name in sys.modules:
            continue
        mod = types.ModuleType(mod_name)
        mod.__spec__ = importlib.machinery.ModuleSpec(mod_name, None)
        if mod_name == "peft":
            mod.__version__ = "0.18.0"
            for attr in ("PeftModel", "PeftMixedModel", "LoraConfig", "LoraModel", "OFTConfig", "TaskType", "get_peft_model"):
                setattr(mod, attr, type(attr, (), {}))
        elif mod_name == "peft.utils":
            mod.SAFETENSORS_WEIGHTS_NAME = "adapter_model.safetensors"
            mod.WEIGHTS_NAME = "adapter_model.bin"
        elif mod_name == "trl":
            mod.AutoModelForCausalLMWithValueHead = object
        sys.modules[mod_name] = mod
        if "." in mod_name:
            parent, child = mod_name.split(".", 1)
            setattr(sys.modules[parent], child, mod)


def shell_call(cid: str, command: str, arguments_as_str: bool = False) -> dict:
    args = json.dumps({"command": command}) if arguments_as_str else {"command": command}
    return {"role": "assistant", "content": None,
            "tool_calls": [{"id": cid, "type": "function", "function": {"name": "shell", "arguments": args}}]}


def finish_call(cid: str, arguments_as_str: bool = False) -> dict:
    args = "{}" if arguments_as_str else {}
    return {"role": "assistant", "content": None,
            "tool_calls": [{"id": cid, "type": "function", "function": {"name": "finish", "arguments": args}}]}


def fixtures(long_body: str) -> list[tuple[str, list[dict], tuple[str, dict]]]:
    sys_msg = {"role": "system", "content": probe_agent.SYSTEM}
    user_msg = {"role": "user", "content": "Fix `pkg/calc.py` so `add(2, 3)` returns `5`."}
    return [
        ("first_shell", [sys_msg, user_msg, shell_call("c1", "grep -rn 'def add' pkg")],
         ("shell", {"command": "grep -rn 'def add' pkg"})),
        ("multiline_heredoc", [
            sys_msg, user_msg,
            shell_call("c1", "cat pkg/calc.py"),
            {"role": "tool", "tool_call_id": "c1", "content": "def add(a, b):\n    return a - b\n(exit status 0)"},
            shell_call("c2", "cat > pkg/calc.py <<'EOF'\ndef add(a, b):\n    return a + b\nEOF"),
        ], ("shell", {"command": "cat > pkg/calc.py <<'EOF'\ndef add(a, b):\n    return a + b\nEOF"})),
        ("after_nonzero_exit", [
            sys_msg, user_msg,
            shell_call("c1", "pytest -q"),
            {"role": "tool", "tool_call_id": "c1", "content": "FAILED tests/test_calc.py\n(exit status 1)"},
            shell_call("c2", "cat pkg/calc.py"),
        ], ("shell", {"command": "cat pkg/calc.py"})),
        ("multiturn_history", [
            sys_msg, user_msg,
            shell_call("c1", "ls -la"),
            {"role": "tool", "tool_call_id": "c1", "content": "pkg/\n(exit status 0)"},
            shell_call("c2", "cat pkg/calc.py"),
            {"role": "tool", "tool_call_id": "c2", "content": "def add(a, b):\n    return a - b\n(exit status 0)"},
            shell_call("c3", "python3 -c 'print(1)'"),
            {"role": "tool", "tool_call_id": "c3", "content": "1\n(exit status 0)"},
            shell_call("c4", "pytest -q"),
        ], ("shell", {"command": "pytest -q"})),
        ("empty_finish", [
            sys_msg, user_msg,
            shell_call("c1", "cat > pkg/calc.py <<'EOF'\ndef add(a, b):\n    return a + b\nEOF"),
            {"role": "tool", "tool_call_id": "c1", "content": "(no output)\n(exit status 0)"},
            shell_call("c2", "pytest -q"),
            {"role": "tool", "tool_call_id": "c2", "content": "1 passed in 0.02s\n(exit status 0)"},
            finish_call("call-finish"),
        ], ("finish", {})),
        ("near_4096_repair", [
            sys_msg, user_msg,
            shell_call("c1", "cat pkg/calc.py"),
            {"role": "tool", "tool_call_id": "c1", "content": long_body + "\n(exit status 0)"},
            shell_call("c2", "cat > pkg/calc.py <<'EOF'\ndef add(a, b):\n    return a + b\nEOF"),
        ], ("shell", {"command": "cat > pkg/calc.py <<'EOF'\ndef add(a, b):\n    return a + b\nEOF"})),
    ]


def test_tool_schema_is_identical_between_serving_and_lessons() -> None:
    assert probe_agent.SYSTEM == make_lessons.SYSTEM
    assert probe_agent.TOOLS == make_lessons.TOOL_SCHEMA
    assert probe_agent.TOOLS[1]["function"]["parameters"] == {"type": "object", "properties": {}, "required": []}


def test_stock_lf_qwen3_5_diverges_from_native_hf_template(pinned_tokenizer, monkeypatch, tmp_path: Path) -> None:
    """Regression guard documenting why native pretokenized Arrow inputs are required over stock LF qwen3_5."""
    setup_lf_env(monkeypatch)
    from llamafactory.data import get_dataset, get_template_and_fix_tokenizer
    from llamafactory.hparams import get_train_args
    from llamafactory.model.loader import load_tokenizer

    msgs = fixtures("x = 1")[0][1]
    lf_json = tmp_path / "lf.json"
    lf_json.write_text(json.dumps({"messages": msgs, "tools": probe_agent.TOOLS}) + "\n", encoding="utf-8")
    info = {"d": {"file_name": str(lf_json), "formatting": "openai",
                  "columns": {"messages": "messages", "tools": "tools"},
                  "tags": {"role_tag": "role", "content_tag": "content", "user_tag": "user",
                           "assistant_tag": "assistant", "observation_tag": "tool", "system_tag": "system",
                           "function_tag": "function"}}}
    (tmp_path / "dataset_info.json").write_text(json.dumps(info), encoding="utf-8")
    cfg = {
        "model_name_or_path": PINNED_MODEL, "model_revision": PINNED_REVISION, "trust_remote_code": True,
        "stage": "sft", "do_train": True, "finetuning_type": "lora",
        "dataset_dir": str(tmp_path), "dataset": "d", "template": "qwen3_5",
        "cutoff_len": 4096, "enable_thinking": False, "preprocessing_num_workers": 1,
        "packing": False, "train_on_prompt": False, "mask_history": True, "output_dir": str(tmp_path / "out"),
    }
    model_args, data_args, training_args, *_ = get_train_args(cfg)
    tok_mod = load_tokenizer(model_args)
    tmpl = get_template_and_fix_tokenizer(tok_mod["tokenizer"], data_args)
    ds = get_dataset(tmpl, model_args, data_args, training_args, "sft", **tok_mod)["train_dataset"]
    lf_text = tok_mod["tokenizer"].decode(ds[0]["input_ids"], skip_special_tokens=False)
    hf_text = pinned_tokenizer.apply_chat_template(
        msgs, tools=probe_agent.TOOLS, tokenize=False, add_generation_prompt=False, enable_thinking=False
    )
    assert lf_text != hf_text


def test_native_sft_pipeline_matches_hf_serving_token_for_token(pinned_tokenizer, monkeypatch, tmp_path: Path) -> None:
    encode_native_sft = load_mod("encode_native_sft", TRAINER_SCRIPTS / "encode_native_sft.py")
    setup_lf_env(monkeypatch)
    from llamafactory.data import (
        SFTDataCollatorWith4DAttentionMask,
        get_dataset,
        get_template_and_fix_tokenizer,
    )
    from llamafactory.hparams import get_train_args
    from llamafactory.model.loader import load_tokenizer
    from transformers import AutoTokenizer

    tok_check = AutoTokenizer.from_pretrained(PINNED_MODEL, revision=PINNED_REVISION)
    long_body = "\n".join(f"# line {i}: padding comment for near 4096 token repair test" for i in range(165))
    cases = fixtures(long_body)
    lf_path = tmp_path / "lf.jsonl"
    # Mix dict and JSON-string arguments to verify OpenAI-format normalization as well.
    records = []
    for idx, (_name, msgs, _expected) in enumerate(cases):
        if idx % 2 == 1:
            normalized = []
            for m in msgs:
                if m.get("tool_calls"):
                    c0 = m["tool_calls"][0]
                    normalized.append({**m, "tool_calls": [{**c0, "function": {
                        **c0["function"], "arguments": json.dumps(c0["function"]["arguments"])}}]})
                else:
                    normalized.append(m)
            records.append({"messages": normalized, "tools": probe_agent.TOOLS})
        else:
            records.append({"messages": msgs, "tools": probe_agent.TOOLS})
    lf_path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")

    run_dir = tmp_path / "run"
    req = {
        "base": f"{PINNED_MODEL}@{PINNED_REVISION}",
        "dataset_file": str(lf_path),
        "dataset_name": "parity",
        "output_dir": str(run_dir),
        "cutoff_len": 4096,
        "enable_thinking": False,
        "mask_history": True,
    }
    qlora_config.training_yaml(req, run_dir)
    rc = encode_native_sft.main(["--yaml", str(run_dir / "train.yaml"), "--overwrite"])
    assert rc == 0

    stats = json.loads((run_dir / "tokenized" / "native_encoding_stats.json").read_text(encoding="utf-8"))
    assert stats["records"] == len(cases) and stats["max_length"] <= 4096
    config = yaml.safe_load((run_dir / "train.yaml").read_text(encoding="utf-8"))
    model_args, data_args, training_args, *_ = get_train_args(config)
    tok_mod = load_tokenizer(model_args)
    tmpl = get_template_and_fix_tokenizer(tok_mod["tokenizer"], data_args)
    ds = get_dataset(tmpl, model_args, data_args, training_args, "sft", **tok_mod)["train_dataset"]
    assert len(ds) == len(cases)

    rendered_wrapper = decision_windows.from_transformers(pinned_tokenizer, enable_thinking=False)
    im_end_id = pinned_tokenizer.convert_tokens_to_ids("<|im_end|>")
    collator = SFTDataCollatorWith4DAttentionMask(
        template=tmpl, model=None, pad_to_multiple_of=8, label_pad_token_id=-100,
        block_diag_attn=False, neat_packing=False, attn_implementation=None, compute_dtype=None, **tok_mod,
    )

    for idx, (name, msgs, expected_call) in enumerate(cases):
        row = ds[idx]
        ids = list(row["input_ids"])
        labels = list(row["labels"])
        assert len(ids) == len(labels) <= 4096

        # Separate HF AutoTokenizer check of serving prompt prefix with add_generation_prompt=True.
        serving_prompt = tok_check.apply_chat_template(
            msgs[:-1], tools=probe_agent.TOOLS, tokenize=False, add_generation_prompt=True, enable_thinking=False
        )
        serving_prompt_ids = tok_check.encode(serving_prompt, add_special_tokens=False)
        assert ids[:len(serving_prompt_ids)] == serving_prompt_ids, f"{name}: prompt prefix diverged"
        assert all(lab == -100 for lab in labels[:len(serving_prompt_ids)]), f"{name}: prompt header/thinking not masked"

        taught_ids = [tid for tid, lab in zip(ids, labels, strict=True) if lab != -100]
        assert taught_ids and taught_ids[-1] == im_end_id, f"{name}: does not end in <|im_end|>"
        # Formatting newline after <|im_end|> is masked, not supervised.
        assert labels[-1] == -100

        taught_text = pinned_tokenizer.decode(taught_ids, skip_special_tokens=False)
        assert "<think>" not in taught_text and "<|im_start|>" not in taught_text
        parsed = parse_qwen3_coder_xml(taught_text)
        assert parsed == [expected_call], f"{name}: parsed {parsed!r} != {expected_call!r}"

        # Matches decision_windows label count identically.
        win = decision_windows.decide(rendered_wrapper, msgs, probe_agent.TOOLS, 4096, boundary=len(msgs) - 1)["windows"][0]
        assert win["input_ids"] == ids and win["labels"] == labels
        assert stats["per_record_labels"][idx] == sum(1 for x in labels if x != -100)

        # Collator produces valid tensors for SFT without altering non-pad labels.
        batch = collator([row])
        assert batch["input_ids"].shape[1] >= len(ids)

    # Full check_records verification passes on the generated YAML + tokenized dataset.
    assert check_records.main(["--yaml", str(run_dir / "train.yaml")]) == 0


def test_old_sft_mask_history_false_supervises_all_assistant_turns(pinned_tokenizer, monkeypatch, tmp_path: Path) -> None:
    encode_native_sft = load_mod("encode_native_sft", TRAINER_SCRIPTS / "encode_native_sft.py")
    setup_lf_env(monkeypatch)

    msgs = fixtures("x = 1")[4][1]  # multiturn with shell, tool, shell, tool, finish
    lf_path = tmp_path / "old.jsonl"
    lf_path.write_text(json.dumps({"messages": msgs, "tools": probe_agent.TOOLS}) + "\n", encoding="utf-8")
    run_dir = tmp_path / "run_old"
    qlora_config.training_yaml({
        "base": f"{PINNED_MODEL}@{PINNED_REVISION}",
        "dataset_file": str(lf_path),
        "dataset_name": "old",
        "output_dir": str(run_dir),
        "cutoff_len": 4096,
        "enable_thinking": False,
        "mask_history": False,
    }, run_dir)
    assert encode_native_sft.main(["--yaml", str(run_dir / "train.yaml"), "--overwrite"]) == 0
    stats = json.loads((run_dir / "tokenized" / "native_encoding_stats.json").read_text(encoding="utf-8"))
    # Whole-trajectory mode supervises all 3 assistant turns (more tokens than last-turn only).
    rendered = decision_windows.from_transformers(pinned_tokenizer, enable_thinking=False)
    last_only = sum(1 for x in decision_windows.encode_record(rendered, msgs, probe_agent.TOOLS, 4096, mask_history=True)["labels"] if x != -100)
    assert stats["total_labels"] > last_only
    assert check_records.main(["--yaml", str(run_dir / "train.yaml")]) == 0


def test_check_row_accepts_truncated_and_dose_matched_mask_history_false(pinned_tokenizer) -> None:
    prepare_qc = load_mod("prepare_quality_contrast", ROOT / "scripts" / "prepare_quality_contrast.py")
    msgs = fixtures("x = 1")[4][1]
    record = {"messages": msgs, "tools": probe_agent.TOOLS}
    rendered = decision_windows.from_transformers(pinned_tokenizer, enable_thinking=False)

    # 1. Right-truncated at tight cutoff under mask_history=False (no trailing <|im_end|> in supervised labels).
    full_enc = decision_windows.encode_record(rendered, msgs, probe_agent.TOOLS, 4096, mask_history=False)
    tight_cutoff = len(full_enc["input_ids"]) - 5
    trunc_enc = decision_windows.encode_record(rendered, msgs, probe_agent.TOOLS, tight_cutoff, mask_history=False)
    assert trunc_enc["labels"][-1] != pinned_tokenizer.convert_tokens_to_ids("<|im_end|>")
    ok_trunc, count_trunc, _ = check_records.check_row(0, trunc_enc, record, pinned_tokenizer, tight_cutoff, False, False)
    assert ok_trunc is True and count_trunc > 0

    # 2. Dose-matched via mask_to_budget (sparse labels across full trajectory).
    masked_labels = prepare_qc.mask_to_budget(full_enc["labels"], 12, "dose-seed")
    ok_dose, count_dose, _ = check_records.check_row(
        0, {"input_ids": full_enc["input_ids"], "labels": masked_labels}, record, pinned_tokenizer, 4096, False, False
    )
    assert ok_dose is True and count_dose == 12

    # 3. Corrupted label ID, length overflow, empty labels, and strict mask_history=True missing EOS must all still fail.
    bad_id_labels = list(full_enc["labels"])
    pos = next(i for i, v in enumerate(bad_id_labels) if v != -100)
    bad_id_labels[pos] = full_enc["input_ids"][pos] + 1
    assert check_records.check_row(0, {"input_ids": full_enc["input_ids"], "labels": bad_id_labels}, record, pinned_tokenizer, 4096, False, False)[0] is False
    assert check_records.check_row(0, full_enc, record, pinned_tokenizer, len(full_enc["input_ids"]) - 1, False, False)[0] is False
    assert check_records.check_row(0, {"input_ids": full_enc["input_ids"], "labels": [-100] * len(full_enc["input_ids"])}, record, pinned_tokenizer, 4096, False, False)[0] is False
    assert check_records.check_row(0, {"input_ids": full_enc["input_ids"][:-1], "labels": full_enc["labels"][:-1]}, record, pinned_tokenizer, 4096, True, False)[0] is False


def test_relative_output_dir_places_tokenized_dataset_where_trainer_reads_it(
    pinned_tokenizer, monkeypatch, tmp_path: Path
) -> None:
    encode_native_sft = load_mod("encode_native_sft", TRAINER_SCRIPTS / "encode_native_sft.py")
    setup_lf_env(monkeypatch)
    monkeypatch.chdir(tmp_path)

    lf_path = tmp_path / "lf.jsonl"
    lf_path.write_text(
        json.dumps({"messages": fixtures("x = 1")[0][1], "tools": probe_agent.TOOLS}) + "\n",
        encoding="utf-8",
    )
    run_rel = Path("rel/run")
    req = {
        "base": f"{PINNED_MODEL}@{PINNED_REVISION}",
        "dataset_file": "lf.jsonl",
        "dataset_name": "relparity",
        "output_dir": str(run_rel),
        "cutoff_len": 4096,
        "enable_thinking": False,
        "mask_history": True,
    }
    qlora_config.training_yaml(req, run_rel)
    assert encode_native_sft.main(["--yaml", "rel/run/train.yaml", "--overwrite"]) == 0
    assert (tmp_path / "rel/run/tokenized/native_encoding_stats.json").is_file()
    assert not (tmp_path / "rel/run/rel").exists()
    assert check_records.main(["--yaml", "rel/run/train.yaml"]) == 0


def test_dense_episode_four_tool_make_lessons_encodes_and_checks_with_supervised_turns(
    pinned_tokenizer, monkeypatch, tmp_path: Path
) -> None:
    encode_native_sft = load_mod("encode_native_sft", TRAINER_SCRIPTS / "encode_native_sft.py")
    setup_lf_env(monkeypatch)
    history = [
        {"role": "assistant", "actor": "student", "event": "e1", "content": None,
         "tool_calls": [{"id": "e1", "type": "function", "function": {"name": "view_file", "arguments": {"path": "pkg/calc.py", "start_line": 1, "end_line": 10}}}]},
        {"role": "tool", "actor": "student", "event": "e1", "tool_call_id": "e1", "content": "1: def add(a, b):\n2:     return a - b\n"},
        {"role": "assistant", "actor": "student", "event": "e2", "edited": ["pkg/calc.py"], "content": None,
         "tool_calls": [{"id": "e2", "type": "function", "function": {"name": "str_replace", "arguments": {"path": "pkg/calc.py", "old_str": "a - b", "new_str": "a * b"}}}]},
        {"role": "tool", "actor": "student", "event": "e2", "tool_call_id": "e2", "content": "replaced pkg/calc.py"},
        {"role": "assistant", "actor": "student", "event": "e3", "content": None,
         "tool_calls": [{"id": "e3", "type": "function", "function": {"name": "shell", "arguments": {"command": "pytest -q"}}}]},
        {"role": "tool", "actor": "student", "event": "e3", "tool_call_id": "e3", "content": "1 failed\n(exit status 1)"},
        {"role": "assistant", "actor": "student", "event": "e4", "edited": ["pkg/calc.py"], "content": None,
         "tool_calls": [{"id": "e4", "type": "function", "function": {"name": "str_replace", "arguments": {"path": "pkg/calc.py", "old_str": "a * b", "new_str": "a + b"}}}]},
        {"role": "tool", "actor": "student", "event": "e4", "tool_call_id": "e4", "content": "replaced pkg/calc.py"},
        {"role": "assistant", "actor": "student", "event": "e5", "content": None,
         "tool_calls": [{"id": "e5", "type": "function", "function": {"name": "finish", "arguments": {}}}]},
        {"role": "tool", "actor": "student", "event": "e5", "tool_call_id": "e5", "content": ""},
    ]
    record = {
        "task": "demo__calc-1",
        "solver": "student",
        "instruction": "Fix pkg/calc.py add(2, 3) == 5.",
        "history": history,
        "lessons": [
            {"kind": "repair", "events": ["e1", "e4"]},
            {"kind": "finish", "events": ["e5"]},
        ],
        "certificate": {
            "confirmed": True,
            "first_pass": 4,
            "states": [
                {"index": 1, "reward": 0.0, "passed": []},
                {"index": 2, "reward": 0.0, "passed": []},
                {"index": 4, "reward": 1.0, "passed": ["tests/test_calc.py::test_add"]},
            ],
        },
    }
    rendered = decision_windows.from_transformers(pinned_tokenizer, enable_thinking=False)
    lines = make_lessons.dense_episode_of(record, rendered, 16384, "collector", "active", max_supervised_tokens=12000)
    assert len(lines) == 1
    ep = lines[0]
    assert ep["episode_mode"] == "dense_episode"
    # Opening has 2 msgs: view_file=2, failed str_replace=4 (excluded!), diag shell=6, recovery str_replace=8, finish=10.
    assert ep["supervised_turns"] == [2, 6, 8, 10]

    train_jsonl = tmp_path / "train_dense.jsonl"
    written = make_lessons.write_training_records(lines, train_jsonl, rendered, cutoff=16384)
    assert written["records"] == 1 and written["labels"] == ep["labels"]
    run_dir = tmp_path / "dense_run"
    qlora_config.training_yaml({
        "base": f"{PINNED_MODEL}@{PINNED_REVISION}",
        "dataset_file": str(train_jsonl),
        "dataset_name": "dense",
        "output_dir": str(run_dir),
        "cutoff_len": 16384,
        "precision": "bf16",
        "enable_thinking": False,
        "mask_history": False,
    }, run_dir)
    assert encode_native_sft.main(["--yaml", str(run_dir / "train.yaml"), "--overwrite"]) == 0
    stats = json.loads((run_dir / "tokenized" / "native_encoding_stats.json").read_text(encoding="utf-8"))
    assert stats["records"] == 1 and stats["total_labels"] == ep["labels"]
    assert check_records.main(["--yaml", str(run_dir / "train.yaml")]) == 0

    # Sequential two-file constructive edit (a.py reward=0.0, then b.py reward=1.0) must keep both edits supervised.
    two_file_rec = {
        "task": "demo__two_files-2",
        "solver": "student",
        "instruction": "Fix pkg/a.py and pkg/b.py.",
        "history": [
            {"role": "assistant", "actor": "student", "event": "1", "content": None,
             "tool_calls": [{"id": "1", "type": "function", "function": {"name": "view_file", "arguments": {"path": "pkg/a.py"}}}]},
            {"role": "tool", "actor": "student", "event": "1", "tool_call_id": "1", "content": "1: X = 1\n"},
            {"role": "assistant", "actor": "student", "event": "2", "edited": ["pkg/a.py"], "content": None,
             "tool_calls": [{"id": "2", "type": "function", "function": {"name": "str_replace", "arguments": {"path": "pkg/a.py", "old_str": "1", "new_str": "2"}}}]},
            {"role": "tool", "actor": "student", "event": "2", "tool_call_id": "2", "content": "replaced pkg/a.py"},
            {"role": "assistant", "actor": "student", "event": "3", "content": None,
             "tool_calls": [{"id": "3", "type": "function", "function": {"name": "view_file", "arguments": {"path": "pkg/b.py"}}}]},
            {"role": "tool", "actor": "student", "event": "3", "tool_call_id": "3", "content": "1: Y = 1\n"},
            {"role": "assistant", "actor": "student", "event": "4", "edited": ["pkg/b.py"], "content": None,
             "tool_calls": [{"id": "4", "type": "function", "function": {"name": "str_replace", "arguments": {"path": "pkg/b.py", "old_str": "1", "new_str": "2"}}}]},
            {"role": "tool", "actor": "student", "event": "4", "tool_call_id": "4", "content": "replaced pkg/b.py"},
            {"role": "assistant", "actor": "student", "event": "5", "content": None,
             "tool_calls": [{"id": "5", "type": "function", "function": {"name": "finish", "arguments": {}}}]},
            {"role": "tool", "actor": "student", "event": "5", "tool_call_id": "5", "content": ""},
        ],
        "lessons": [{"kind": "repair", "events": ["1", "2", "3", "4"]}, {"kind": "finish", "events": ["5"]}],
        "certificate": {
            "confirmed": True,
            "first_pass": 4,
            "states": [{"index": 2, "reward": 0.0, "passed": []}, {"index": 4, "reward": 1.0, "passed": ["tests/test_ab.py"]}],
        },
    }
    two_lines = make_lessons.dense_episode_of(two_file_rec, rendered, 16384, "collector", "active")
    assert len(two_lines) == 1 and two_lines[0]["supervised_turns"] == [2, 4, 6, 8, 10]


