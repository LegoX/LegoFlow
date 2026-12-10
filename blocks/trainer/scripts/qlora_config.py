#!/usr/bin/env python3
"""The one-card training profile: a request into the YAML LLaMA-Factory takes, and what is wrong with a request.

The plan is validated on a single 24 GB card with a quantized model of at most 9B. That is QLoRA: the base loaded
in 4 bits (bitsandbytes, NF4, quantized once more) and a LoRA adapter trained on it, one sequence at a time, 4,096
tokens a sequence, gradient checkpointing on. A child of a round's parent names the parent's adapter, and the
training continues it: the child's adapter starts from the parent's weights. The trainer in use refuses to make a
new adapter over a quantized base, so a child can only continue its parent.

Usage, from blocks/trainer:
  python3 scripts/qlora_config.py --request run.json --out <run dir>          # writes train.yaml and dataset_info.json

A request (JSON) and its defaults:
  {"base": "<model directory or Hub id>", "parent_adapter": null,       # the adapter a child is trained over
   "dataset_file": "<LF json>", "dataset_name": "round2", "output_dir": "<run dir>",
   "template": "qwen3_5", "cutoff_len": 4096, "enable_thinking": false, "flash_attn": "sdpa",
   "lora": {"rank": 16, "alpha": 32, "target": "all", "dropout": 0.0},
   "batch": {"per_device": 1, "accumulation": 16}, "learning_rate": 2e-5, "epochs": 1.0, "steps": null,
   "warmup_steps": 0.1, "max_grad_norm": 1.0, "seed": 42, "double_quantization": true,
   "logging_steps": 5, "save_steps": 100, "gpu": 0}

`steps` set replaces `epochs`. The training sequence is not packed, does not train on the prompt, and trains only
on its last turn (`mask_history`): a lesson's window holds one action to teach, at its end (`decision_windows.py`),
which is why this path is not judged by the admission view that models whole-trajectory records. shortcut: the anchor term of
`anchor_loss.py` is defined and tested there, but nothing adds it to LLaMA-Factory's loss yet; that needs a
trainer whose loss it can change, and is left for the first real run to justify.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import re
import sys
from pathlib import Path

import yaml

SCHEMA = "legoflow.qlora_config.v1"
SUMMARY = "The one-card training profile: a request into LLaMA-Factory's YAML, and what is wrong with a request."
LORA = {"rank": 16, "alpha": 32, "target": "all", "dropout": 0.0}
BATCH = {"per_device": 1, "accumulation": 16}
PRECISIONS = ("nf4", "bf16")
REPO = Path(__file__).resolve().parents[1] / "repos" / "LLaMA-Factory"     # the pinned trainer, read for the settings it names
HUB_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*")
REVISION_RE = re.compile(r"[A-Za-z0-9._-]+")
# Standard Hugging Face TrainingArguments keys used when `transformers` is not installed on the planning host.
TRAINING_ARGS_FALLBACK = frozenset({
    "bf16", "dataloader_num_workers", "do_train", "gradient_accumulation_steps", "gradient_checkpointing",
    "learning_rate", "logging_steps", "lr_scheduler_type", "max_grad_norm", "max_steps", "num_train_epochs",
    "output_dir", "overwrite_output_dir", "per_device_train_batch_size", "report_to", "save_only_model",
    "save_steps", "seed", "warmup_steps",
})


def split_model_spec(spec: object) -> tuple[str, str | None]:
    """Split `owner/repo@revision` into `(owner/repo, revision)`, leaving local directories untouched."""
    raw = str(spec or "").strip()
    if not raw or Path(raw).is_dir():
        return raw, None
    if "@" in raw:
        model_id, revision = raw.rsplit("@", 1)
        return model_id, revision
    return raw, None


def whole(value: object, low: int, high: int | None = None) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= low and (high is None or value <= high)


def problems(request: dict) -> list[str]:
    """Why a request cannot run, each reason in a line; empty when it can."""
    found = []
    raw_base = str(request.get("base") or "").strip()
    model_id, revision = split_model_spec(raw_base)
    base = Path(model_id) if model_id else Path("")
    hub_id = bool(HUB_ID_RE.fullmatch(model_id)) and (revision is None or bool(REVISION_RE.fullmatch(revision)))
    if not raw_base or (not base.is_dir() and not hub_id):
        found.append("base: a model directory that exists, or a Hub id")
    elif base.is_dir() and not any(base.glob("*.safetensors")):
        found.append("base: the directory holds no weight file")
    if request.get("parent_adapter") and not (Path(str(request["parent_adapter"])) / "adapter_config.json").is_file():
        found.append("parent_adapter: no adapter_config.json there")
    if not (Path(str(request.get("dataset_file") or ""))).is_file():
        found.append("dataset_file: no such file")
    if not str(request.get("dataset_name") or "").strip():
        found.append("dataset_name: empty")
    lora, batch = {**LORA, **(request.get("lora") or {})}, {**BATCH, **(request.get("batch") or {})}
    if not whole(lora["rank"], 1, 512):
        found.append(f"lora.rank: a whole number from 1 to 512, not {lora['rank']!r}")
    if not whole(batch["per_device"], 1) or not whole(batch["accumulation"], 1):
        found.append("batch: per_device and accumulation are whole numbers from 1")
    if not whole(request.get("cutoff_len", 4096), 256):
        found.append(f"cutoff_len: a whole number of tokens, not {request.get('cutoff_len')!r}")
    steps, epochs = request.get("steps"), request.get("epochs", 1.0)
    if steps is not None and not whole(steps, 1):
        found.append(f"steps: a whole number from 1, or null to train by epochs, not {steps!r}")
    if steps is None and not (isinstance(epochs, (int, float)) and epochs > 0):
        found.append(f"epochs: a number above 0, not {epochs!r}")
    if not whole(request.get("gpu", 0), 0, 15):
        found.append(f"gpu: the card's index, not {request.get('gpu')!r}")
    if not isinstance(request.get("learning_rate", 2e-5), (int, float)) or request.get("learning_rate", 2e-5) <= 0:
        found.append("learning_rate: a number above 0")
    precision = str(request.get("precision", "nf4")).strip().lower()
    if precision not in PRECISIONS:
        found.append(f"precision: one of {PRECISIONS}, not {precision!r}")
    return found


def known_to_trainer(key: str) -> bool:
    """Whether the pinned LLaMA-Factory names a setting: one of its own argument fields, or of the training
    arguments it inherits from Transformers. The pin refuses any other key of a YAML."""
    fields: set[str] = set()
    for path in sorted((REPO / "src" / "llamafactory" / "hparams").glob("*.py")):
        fields |= set(re.findall(r"^\s{4}([a-z][a-z0-9_]*)\s*:\s*[^=\n]+=", path.read_text(encoding="utf-8"), re.M))
    try:
        from transformers import TrainingArguments  # the trainer's training arguments
        fields |= {field.name for field in dataclasses.fields(TrainingArguments)}
    except ImportError:                                 # a host without Transformers checks the known fields fallback
        fields |= TRAINING_ARGS_FALLBACK
    return key in fields


def training_yaml(request: dict, out: Path) -> dict:
    """LLaMA-Factory's YAML for the request, with the dataset registered beside it, and the settings that count."""
    wrong = problems(request)
    if wrong:
        raise ValueError("the request cannot run: " + "; ".join(wrong))
    out.mkdir(parents=True, exist_ok=True)
    lora, batch = {**LORA, **(request.get("lora") or {})}, {**BATCH, **(request.get("batch") or {})}
    dataset = str(request["dataset_name"]).strip()
    model_id, revision = split_model_spec(request["base"])
    if request.get("revision") is not None and not revision:
        revision = str(request["revision"])
    mask_history = bool(request.get("mask_history", True))
    precision = str(request.get("precision", "nf4")).strip().lower()
    warmup = request["warmup_steps"] if request.get("warmup_steps") is not None else request.get("warmup_ratio", 0.1)
    quant_fields = (
        {"quantization_bit": 4, "quantization_method": "bnb", "double_quantization": bool(request.get("double_quantization", True))}
        if precision == "nf4" else {}
    )
    config = {
        "model_name_or_path": model_id,
        **({"model_revision": revision} if revision else {}),
        "trust_remote_code": True,
        **quant_fields,
        "stage": "sft", "do_train": True, "finetuning_type": "lora",
        "lora_rank": lora["rank"], "lora_alpha": lora["alpha"], "lora_target": lora["target"], "lora_dropout": lora["dropout"],
        "dataset_dir": str(out), "dataset": dataset, "template": request.get("template", "qwen3_5"),
        "cutoff_len": request.get("cutoff_len", 4096), "enable_thinking": request.get("enable_thinking", False),
        "preprocessing_num_workers": 8, "dataloader_num_workers": 0, "packing": False, "train_on_prompt": False,
        "mask_history": mask_history,
        **({"tokenized_path": str(Path(str(request["output_dir"])) / "tokenized")} if request.get("native_template", True) else {}),
        "output_dir": str(request["output_dir"]), "logging_steps": request.get("logging_steps", 5),
        "save_steps": request.get("save_steps", 100), "save_only_model": True, "overwrite_output_dir": False,
        "plot_loss": True, "report_to": "none",
        "per_device_train_batch_size": batch["per_device"], "gradient_accumulation_steps": batch["accumulation"],
        "gradient_checkpointing": True, "learning_rate": request.get("learning_rate", 2e-5),
        "lr_scheduler_type": "cosine", "warmup_steps": warmup,
        "max_grad_norm": request.get("max_grad_norm", 1.0), "bf16": True,
        "flash_attn": request.get("flash_attn", "sdpa"),      # the block's own default; a hybrid model needs no flash build
        "seed": request.get("seed", 42),
    }
    unknown = sorted(key for key in config if not known_to_trainer(key))
    if unknown:
        raise ValueError(f"the pinned trainer refuses these settings: {', '.join(unknown)}")
    if request.get("steps") is not None:
        config["max_steps"] = int(request["steps"])
    else:
        config["num_train_epochs"] = float(request.get("epochs", 1.0))
    if request.get("parent_adapter"):
        config["adapter_name_or_path"] = str(request["parent_adapter"])
        if precision == "nf4":
            config["upcast_layernorm"] = True         # the trainer asks for it with bf16 on a quantized base
    (out / "train.yaml").write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    # The trainer's OpenAI reader: a record is {"messages": [{role, content, tool_calls}], "tools": [...]}.
    info = {dataset: {"file_name": str(Path(str(request["dataset_file"])).resolve()), "formatting": "openai",
                      "columns": {"messages": "messages", "tools": "tools"},
                      "tags": {"role_tag": "role", "content_tag": "content", "user_tag": "user",
                               "assistant_tag": "assistant", "observation_tag": "tool", "system_tag": "system",
                               "function_tag": "function"}}}    # a tag left out reads as none, and a system turn is lost
    (out / "dataset_info.json").write_text(json.dumps(info, indent=1) + "\n", encoding="utf-8")
    effective = {key: config[key] for key in ("model_name_or_path", "lora_rank", "cutoff_len")} | {
        "max_steps": config.get("max_steps"), "parent_adapter": config.get("adapter_name_or_path"),
        "quantization": "bnb-4bit-nf4" if precision == "nf4" else "bf16-lora"}
    (out / "effective.json").write_text(json.dumps({"schema": SCHEMA, **effective}, indent=1) + "\n", encoding="utf-8")
    return {"schema": SCHEMA, "yaml": (out / "train.yaml").read_text(encoding="utf-8"), "dataset_info": info, "effective": effective}


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=SUMMARY)
    parser.add_argument("--request", type=Path, required=True)
    parser.add_argument("--out", type=Path, help="the run directory: train.yaml and dataset_info.json go here")
    parser.add_argument("--check", action="store_true", help="only say what is wrong with the request")
    args = parser.parse_args(argv)
    if not args.check and args.out is None:
        parser.error("--out is needed unless --check is given")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv if argv is not None else sys.argv[1:])
    try:
        request = json.loads(args.request.read_text(encoding="utf-8"))
        if not isinstance(request, dict):
            raise ValueError(f"{args.request} is not a request")
    except (OSError, ValueError) as failure:
        print(f"ERROR: {failure}", file=sys.stderr)
        return 2
    wrong = problems(request)
    if wrong:
        print("ERROR: the request cannot run: " + "; ".join(wrong), file=sys.stderr)
        return 2
    if args.check:
        print("the request can run")
        return 0
    made = training_yaml(request, args.out)
    print(f"wrote {args.out / 'train.yaml'}: {made['effective']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
