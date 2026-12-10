#!/usr/bin/env python3
"""Merge a trained BF16 LoRA adapter into its pinned base model and verify logit parity.

Used after S1 BF16 training so downstream DPO (`train_chunked_preferences.py`) attaches a child LoRA on top of
`S1-merged`: calling `disable_adapter()` during DPO then exposes `S1` as the frozen reference policy rather than `S0`.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / f"{name}.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(name, mod)
    spec.loader.exec_module(mod)
    return mod


qlora = _load("qlora_config")
receipt_plant = _load("receipt_plant")

DEFAULT_PROBES = (
    "def solve(xs):\n    return sum(",
    "<|im_start|>user\nInspect a.py cleanly.<|im_end|>\n<|im_start|>assistant\n",
    "import unittest\nclass TestFix(unittest.TestCase):\n    def test_",
    "git diff --stat HEAD~1\n",
)


def merge_adapter_model(base_model, peft_model, probe_inputs: list) -> tuple[object, dict]:
    """Verify logit parity between `peft_model` and `peft_model.merge_and_unload()`, returning `(merged, stats)`."""
    import torch

    peft_model.eval()
    device = next(peft_model.parameters()).device
    before: list[torch.Tensor] = []
    with torch.no_grad():
        for ids in probe_inputs:
            inp = ids.to(device)
            logits = peft_model(input_ids=inp).logits.float().cpu()
            if torch.isnan(logits).any() or torch.isinf(logits).any():
                raise RuntimeError("NaN or Inf logits detected before merge_and_unload()")
            before.append(logits)

    merged = peft_model.merge_and_unload()
    merged.eval()
    mean_diffs: list[float] = []
    max_diff = 0.0
    with torch.no_grad():
        for ids, ref_logits in zip(probe_inputs, before, strict=True):
            inp = ids.to(device)
            logits = merged(input_ids=inp).logits.float().cpu()
            if torch.isnan(logits).any() or torch.isinf(logits).any():
                raise RuntimeError("NaN or Inf logits detected after merge_and_unload()")
            diff = (logits - ref_logits).abs()
            mean_diffs.append(float(diff.mean().item()))
            max_diff = max(max_diff, float(diff.max().item()))
    stats = {
        "mean_abs_logit_diff": sum(mean_diffs) / max(1, len(mean_diffs)),
        "max_abs_logit_diff": max_diff,
        "probes": len(probe_inputs),
    }
    return merged, stats


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Merge a BF16 LoRA adapter cleanly into its base model.")
    p.add_argument("--base", required=True, help="Pinned base model directory or Hub spec (`owner/repo@rev`).")
    p.add_argument("--adapter", type=Path, required=True, help="Trained LoRA adapter directory.")
    p.add_argument("--out", type=Path, required=True, help="Output directory for the merged BF16 checkpoint.")
    p.add_argument("--s1-receipt", type=Path, default=None, help="Optional parent round_receipt.json for provenance.")
    p.add_argument("--dtype", choices=("bf16", "fp32"), default="bf16")
    p.add_argument("--max-logit-diff", type=float, default=0.05)
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    import torch
    from peft import PeftModel
    from transformers import AutoModelForCausalLM, AutoTokenizer

    model_id, revision = qlora.split_model_spec(args.base)
    kw = {"revision": revision} if revision else {}
    dtype = torch.bfloat16 if args.dtype == "bf16" else torch.float32
    tok = AutoTokenizer.from_pretrained(model_id, trust_remote_code=True, **kw)
    base = AutoModelForCausalLM.from_pretrained(
        model_id, torch_dtype=dtype, device_map="auto" if torch.cuda.is_available() else None,
        trust_remote_code=True, **kw,
    )
    peft_model = PeftModel.from_pretrained(base, str(args.adapter))
    probes = [tok(text, return_tensors="pt", add_special_tokens=False)["input_ids"] for text in DEFAULT_PROBES]
    merged, stats = merge_adapter_model(base, peft_model, probes)
    if stats["max_abs_logit_diff"] > args.max_logit_diff:
        raise RuntimeError(
            f"merge_and_unload logit parity check failed: max_abs={stats['max_abs_logit_diff']:.6f} > {args.max_logit_diff}"
        )

    args.out.mkdir(parents=True, exist_ok=True)
    merged.save_pretrained(str(args.out), safe_serialization=True)
    tok.save_pretrained(str(args.out))
    receipt = {
        "schema": "legoflow.merge_lora_bf16.v1",
        "base": str(args.base),
        "model_name_or_path": model_id,
        "model_revision": revision,
        "adapter": str(args.adapter.resolve()),
        "adapter_weights": receipt_plant.weights_of(args.adapter),
        "merged_weights": receipt_plant.weights_of(args.out),
        "s1_receipt": str(args.s1_receipt.resolve()) if args.s1_receipt else None,
        "s1_receipt_sha256": receipt_plant.sha256_file(args.s1_receipt) if (args.s1_receipt and args.s1_receipt.is_file()) else None,
        "dtype": args.dtype,
        **stats,
    }
    (args.out / "merge_receipt.json").write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
    print(f"merged {args.adapter} -> {args.out} (max_abs_diff={stats['max_abs_logit_diff']:.6f})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
