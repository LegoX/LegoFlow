#!/usr/bin/env python3
"""Block-owned chunked-head sequential single-branch BF16 LoRA DPO trainer (no LLaMA-Factory changes).

Solves the 30.3 GiB FP32 `(2, L, 248320)` vocab logits OOM in stock `dpo/trainer.py:230` at `L=16384` by:
1. Merging S1 into `S1-merged` first (`merge_lora_bf16.py`) so `model.disable_adapter()` exposes S1 cleanly.
2. Precomputing step-0 S1 reference log-probs via 128-position chunked FP32 `lm_head` and asserting `P - R == 0`.
3. Running sequential single-branch detached backward (`microbatch=1`, free `chosen` graph before `rejected` forward).
"""
from __future__ import annotations

import argparse
import json
import math
import random
import subprocess
import sys
import time
from pathlib import Path

import torch
import torch.nn.functional as F
from torch.utils.checkpoint import checkpoint

IGNORE = -100
ROOT = Path(__file__).resolve().parent


def extract_backbone_and_head(model):
    """Return `(backbone_fn, lm_head)` from a PEFT or plain CausalLM without executing full `(B, L, V)` logits."""
    base = model.get_base_model() if hasattr(model, "get_base_model") else model
    head = getattr(base, "lm_head", None)
    backbone_mod = getattr(base, "model", None) or getattr(base, "transformer", None) or getattr(base, "backbone", None)
    if head is not None and backbone_mod is not None:
        def _run(input_ids: torch.Tensor, attention_mask: torch.Tensor | None = None) -> torch.Tensor:
            try:
                out = backbone_mod(input_ids=input_ids, attention_mask=attention_mask, use_cache=False)
            except TypeError:
                out = backbone_mod(input_ids=input_ids, attention_mask=attention_mask)
            return out.last_hidden_state if hasattr(out, "last_hidden_state") else out[0]
        return _run, head
    raise TypeError(f"cannot extract (backbone, lm_head) from {type(model).__name__}")


def chunked_logps_and_nll(
    backbone_fn,
    lm_head,
    input_ids: torch.Tensor,
    attention_mask: torch.Tensor | None,
    dpo_labels: torch.Tensor,
    nll_labels: torch.Tensor | None = None,
    *,
    length_norm: str = "sum",
    chunk_size: int = 128,
) -> tuple[torch.Tensor, torch.Tensor]:
    """Compute exact FP32 sequence log-prob (for DPO) and mean NLL over 128-token `lm_head` chunks."""
    if length_norm not in ("sum", "mean"):
        raise ValueError(f"unsupported length_norm {length_norm!r}")
    hidden = backbone_fn(input_ids=input_ids, attention_mask=attention_mask)   # [1, L, H]
    seq_len = hidden.size(1)
    if seq_len < 2:
        zero = hidden.float().sum() * 0.0
        return zero, zero

    shift_h = hidden[:, :-1, :]
    shift_ids = input_ids[:, 1:]
    dpo_mask = dpo_labels[:, 1:] != IGNORE
    nll_mask = (nll_labels[:, 1:] != IGNORE) if nll_labels is not None else None

    dpo_chunks: list[torch.Tensor] = []
    nll_chunks: list[torch.Tensor] = []
    dpo_tokens = 0
    nll_tokens = 0
    step = max(1, int(chunk_size))

    for start in range(0, seq_len - 1, step):
        end = min(seq_len - 1, start + step)
        m_dpo = dpo_mask[:, start:end]
        m_nll = nll_mask[:, start:end] if nll_mask is not None else None
        has_d = bool(m_dpo.any().item())
        has_n = bool(m_nll.any().item()) if m_nll is not None else False
        if not has_d and not has_n:
            continue
        targets = shift_ids[:, start:end]
        sub_h = shift_h[:, start:end, :]

        def _chunk_loss(
            h_chunk: torch.Tensor,
            t_chunk: torch.Tensor = targets,
            md: torch.Tensor = m_dpo,
            mn: torch.Tensor | None = m_nll,
            hd: bool = has_d,
            hn: bool = has_n,
        ) -> torch.Tensor:
            logits_f32 = lm_head(h_chunk).float()
            tok_ce = F.cross_entropy(
                logits_f32.reshape(-1, logits_f32.size(-1)),
                t_chunk.reshape(-1),
                reduction="none",
            ).reshape(t_chunk.shape)
            dpo_part = -(tok_ce * md.float()).sum() if hd else (logits_f32.sum() * 0.0)
            nll_part = (tok_ce * mn.float()).sum() if (hn and mn is not None) else (logits_f32.sum() * 0.0)
            return torch.stack([dpo_part, nll_part])

        pair_sums = checkpoint(_chunk_loss, sub_h, use_reentrant=False) if (torch.is_grad_enabled() and sub_h.requires_grad) else _chunk_loss(sub_h)
        if has_d:
            dpo_chunks.append(pair_sums[0])
            dpo_tokens += int(m_dpo.sum().item())
        if has_n and m_nll is not None:
            nll_chunks.append(pair_sums[1])
            nll_tokens += int(m_nll.sum().item())

    zero = hidden.float().sum() * 0.0
    if dpo_tokens > 0:
        dpo_sum = torch.stack(dpo_chunks).sum()
        dpo_score = (dpo_sum / float(dpo_tokens)) if length_norm == "mean" else dpo_sum
    else:
        dpo_score = zero
    nll_loss = (torch.stack(nll_chunks).sum() / float(nll_tokens)) if nll_tokens > 0 else zero
    return dpo_score, nll_loss


def compute_ref_cache(model, rows: list[dict], device: torch.device, *, chunk_size: int = 128) -> tuple[list[dict], float]:
    """Precompute step-0 S1 reference logps with `disable_adapter()` and verify `P - R == 0` at LoRA init."""
    backbone_fn, lm_head = extract_backbone_and_head(model)
    model.eval()
    ref_scores: list[dict] = []

    with model.disable_adapter(), torch.no_grad():
        for row in rows:
            if not row.get("has_pair", True):
                ref_scores.append({"chosen": 0.0, "rejected": 0.0})
                continue
            norm = str(row.get("length_norm") or "sum")
            c_ids = torch.tensor(row["chosen_input_ids"], dtype=torch.long, device=device).unsqueeze(0)
            c_mask = torch.tensor(row["chosen_attention_mask"], dtype=torch.long, device=device).unsqueeze(0)
            c_dpo = torch.tensor(row["chosen_dpo_labels"], dtype=torch.long, device=device).unsqueeze(0)
            r_ids = torch.tensor(row["rejected_input_ids"], dtype=torch.long, device=device).unsqueeze(0)
            r_mask = torch.tensor(row["rejected_attention_mask"], dtype=torch.long, device=device).unsqueeze(0)
            r_dpo = torch.tensor(row["rejected_dpo_labels"], dtype=torch.long, device=device).unsqueeze(0)
            ref_c, _ = chunked_logps_and_nll(backbone_fn, lm_head, c_ids, c_mask, c_dpo, length_norm=norm, chunk_size=chunk_size)
            ref_r, _ = chunked_logps_and_nll(backbone_fn, lm_head, r_ids, r_mask, r_dpo, length_norm=norm, chunk_size=chunk_size)
            ref_scores.append({"chosen": float(ref_c.item()), "rejected": float(ref_r.item())})

    # Verify policy at zero-init LoRA matches disabled-adapter reference on up to 8 paired rows (including longest).
    paired_idx = [i for i, r in enumerate(rows) if r.get("has_pair", True)]
    probe_idx = list(dict.fromkeys(
        paired_idx[:4] + sorted(paired_idx, key=lambda i: len(rows[i]["chosen_input_ids"]), reverse=True)[:4]
    ))
    max_diff = 0.0
    with torch.no_grad():
        for idx in probe_idx:
            row = rows[idx]
            norm = str(row.get("length_norm") or "sum")
            c_ids = torch.tensor(row["chosen_input_ids"], dtype=torch.long, device=device).unsqueeze(0)
            c_mask = torch.tensor(row["chosen_attention_mask"], dtype=torch.long, device=device).unsqueeze(0)
            c_dpo = torch.tensor(row["chosen_dpo_labels"], dtype=torch.long, device=device).unsqueeze(0)
            r_ids = torch.tensor(row["rejected_input_ids"], dtype=torch.long, device=device).unsqueeze(0)
            r_mask = torch.tensor(row["rejected_attention_mask"], dtype=torch.long, device=device).unsqueeze(0)
            r_dpo = torch.tensor(row["rejected_dpo_labels"], dtype=torch.long, device=device).unsqueeze(0)
            pol_c, _ = chunked_logps_and_nll(backbone_fn, lm_head, c_ids, c_mask, c_dpo, length_norm=norm, chunk_size=chunk_size)
            pol_r, _ = chunked_logps_and_nll(backbone_fn, lm_head, r_ids, r_mask, r_dpo, length_norm=norm, chunk_size=chunk_size)
            max_diff = max(
                max_diff,
                abs(float(pol_c.item()) - ref_scores[idx]["chosen"]),
                abs(float(pol_r.item()) - ref_scores[idx]["rejected"]),
            )
    if max_diff > 1e-3:
        raise RuntimeError(f"DPO reference invariant violated: max |P - R| = {max_diff:.6f} > 1e-3 at initialization")
    return ref_scores, max_diff


def sequential_preference_step(
    model,
    row: dict,
    ref_row: dict,
    device: torch.device,
    *,
    beta: float = 0.1,
    nll_weight: float = 0.2,
    grad_accum: int = 4,
    chunk_size: int = 128,
) -> dict:
    """Execute one microbatch=1 sequential single-branch DPO+NLL backward step."""
    backbone_fn, lm_head = extract_backbone_and_head(model)
    norm = str(row.get("length_norm") or "sum")
    c_ids = torch.tensor(row["chosen_input_ids"], dtype=torch.long, device=device).unsqueeze(0)
    c_mask = torch.tensor(row["chosen_attention_mask"], dtype=torch.long, device=device).unsqueeze(0)
    c_nll_l = torch.tensor(row["chosen_labels"], dtype=torch.long, device=device).unsqueeze(0)
    c_dpo_l = torch.tensor(row["chosen_dpo_labels"], dtype=torch.long, device=device).unsqueeze(0)

    logp_c, nll_c = chunked_logps_and_nll(
        backbone_fn, lm_head, c_ids, c_mask, c_dpo_l, nll_labels=c_nll_l,
        length_norm=norm, chunk_size=chunk_size,
    )
    if not row.get("has_pair", True):
        loss_only = (nll_weight * nll_c) / float(grad_accum)
        loss_only.backward()
        nll_val = float(nll_c.detach().item())
        return {"loss": nll_weight * nll_val, "dpo_loss": 0.0, "nll_loss": nll_val, "margin": 0.0, "weight": 0.0}

    r_ids = torch.tensor(row["rejected_input_ids"], dtype=torch.long, device=device).unsqueeze(0)
    r_mask = torch.tensor(row["rejected_attention_mask"], dtype=torch.long, device=device).unsqueeze(0)
    r_dpo_l = torch.tensor(row["rejected_dpo_labels"], dtype=torch.long, device=device).unsqueeze(0)
    with torch.no_grad():
        logp_r_ng, _ = chunked_logps_and_nll(
            backbone_fn, lm_head, r_ids, r_mask, r_dpo_l, length_norm=norm, chunk_size=chunk_size,
        )

    delta_val = (float(logp_c.detach().item()) - float(ref_row["chosen"])) - (
        float(logp_r_ng.item()) - float(ref_row["rejected"])
    )
    delta_t = torch.tensor(delta_val, dtype=torch.float32, device=device)
    dpo_loss_val = float((-F.logsigmoid(beta * delta_t)).item())
    w = float((beta * torch.sigmoid(-beta * delta_t)).item())

    ((-w * logp_c + nll_weight * nll_c) / float(grad_accum)).backward()

    logp_r, _ = chunked_logps_and_nll(
        backbone_fn, lm_head, r_ids, r_mask, r_dpo_l, length_norm=norm, chunk_size=chunk_size,
    )
    ((w * logp_r) / float(grad_accum)).backward()

    nll_val = float(nll_c.detach().item())
    return {
        "loss": dpo_loss_val + nll_weight * nll_val,
        "dpo_loss": dpo_loss_val,
        "nll_loss": nll_val,
        "margin": float(beta * delta_val),
        "weight": w,
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Chunked-head sequential BF16 LoRA DPO trainer.")
    p.add_argument("--base-merged", required=True, help="S1-merged BF16 model directory (or HF id).")
    p.add_argument("--dataset-dir", type=Path, required=True, help="Arrow dataset directory from encode_native_dpo.py.")
    p.add_argument("--output-dir", type=Path, required=True, help="Where adapter weights & logs are written.")
    p.add_argument("--plant", type=Path, default=None, help="Optional plant.json to write round_receipt.json.")
    p.add_argument("--lora-rank", type=int, default=32)
    p.add_argument("--lora-alpha", type=int, default=64)
    p.add_argument("--beta", type=float, default=0.1)
    p.add_argument("--nll-weight", type=float, default=0.2)
    p.add_argument("--lr", type=float, default=5e-6)
    p.add_argument("--epochs", type=float, default=2.0)
    p.add_argument("--grad-accum", type=int, default=4)
    p.add_argument("--chunk-size", type=int, default=128)
    p.add_argument("--max-steps", type=int, default=0)
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--dtype", choices=("bf16", "fp32"), default="bf16")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    from datasets import load_from_disk
    from peft import LoraConfig, TaskType, get_peft_model
    from transformers import AutoModelForCausalLM, AutoTokenizer

    torch.manual_seed(args.seed)
    rng = random.Random(args.seed)
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    dtype = torch.bfloat16 if (args.dtype == "bf16" and torch.cuda.is_available()) else torch.float32

    ds = load_from_disk(str(args.dataset_dir))["train"]
    rows = [dict(ds[i]) for i in range(len(ds))]
    if not rows:
        raise ValueError(f"{args.dataset_dir} holds 0 training episodes")

    tok = AutoTokenizer.from_pretrained(args.base_merged, trust_remote_code=True)
    model = AutoModelForCausalLM.from_pretrained(args.base_merged, torch_dtype=dtype, trust_remote_code=True).to(device)
    model.config.use_cache = False
    if hasattr(model, "gradient_checkpointing_enable"):
        model.gradient_checkpointing_enable()
        if hasattr(model, "enable_input_require_grads"):
            model.enable_input_require_grads()

    peft_cfg = LoraConfig(
        task_type=TaskType.CAUSAL_LM, r=args.lora_rank, lora_alpha=args.lora_alpha,
        lora_dropout=0.0, bias="none", target_modules="all-linear",
    )
    model = get_peft_model(model, peft_cfg)

    ref_scores, max_init_diff = compute_ref_cache(model, rows, device, chunk_size=args.chunk_size)
    model.train()

    n_epochs = max(1, math.ceil(args.epochs))
    total_micro = n_epochs * len(rows)
    total_steps = args.max_steps if args.max_steps > 0 else max(1, math.ceil(total_micro / args.grad_accum))
    warmup = max(1, int(0.1 * total_steps))

    trainable = [p for p in model.parameters() if p.requires_grad]
    optimizer = torch.optim.AdamW(trainable, lr=args.lr, betas=(0.9, 0.999), weight_decay=0.0)
    scheduler = torch.optim.lr_scheduler.LambdaLR(
        optimizer,
        lambda s: (s + 1) / warmup if s < warmup else 0.5 * (1.0 + math.cos(math.pi * min(1.0, (s - warmup) / max(1, total_steps - warmup)))),
    )

    args.output_dir.mkdir(parents=True, exist_ok=True)
    if torch.cuda.is_available():
        torch.cuda.reset_peak_memory_stats(device)

    order = list(range(len(rows)))
    step, micro, accum_metrics, logs = 0, 0, [], []
    optimizer.zero_grad(set_to_none=True)
    started = time.monotonic()

    while step < total_steps:
        rng.shuffle(order)
        for idx in order:
            metrics = sequential_preference_step(
                model, rows[idx], ref_scores[idx], device,
                beta=args.beta, nll_weight=args.nll_weight, grad_accum=args.grad_accum, chunk_size=args.chunk_size,
            )
            accum_metrics.append(metrics)
            micro += 1
            if micro % args.grad_accum == 0 or (step + 1 == total_steps and idx == order[-1]):
                torch.nn.utils.clip_grad_norm_(trainable, 1.0)
                optimizer.step()
                scheduler.step()
                optimizer.zero_grad(set_to_none=True)
                step += 1
                row_log = {
                    "step": step,
                    "loss": sum(m["loss"] for m in accum_metrics) / len(accum_metrics),
                    "dpo_loss": sum(m["dpo_loss"] for m in accum_metrics) / len(accum_metrics),
                    "nll_loss": sum(m["nll_loss"] for m in accum_metrics) / len(accum_metrics),
                    "margin": sum(m["margin"] for m in accum_metrics) / len(accum_metrics),
                    "lr": float(scheduler.get_last_lr()[0]),
                }
                logs.append(row_log)
                accum_metrics.clear()
                if step >= total_steps:
                    break

    peak_mib = int(torch.cuda.max_memory_allocated(device) // (1024 * 1024)) if torch.cuda.is_available() else 0
    (args.output_dir / "peak_vram.txt").write_text(f"{peak_mib}\n", encoding="utf-8")
    (args.output_dir / "trainer_log.jsonl").write_text("".join(json.dumps(r) + "\n" for r in logs), encoding="utf-8")
    final_loss = logs[-1]["loss"] if logs else 0.0
    train_loss = sum(r["loss"] for r in logs) / len(logs) if logs else 0.0
    summary = {
        "schema": "legoflow.chunked_dpo_results.v1",
        "steps": step,
        "train_loss": train_loss,
        "final_loss": final_loss,
        "max_init_ref_diff": max_init_diff,
        "peak_vram_mib": peak_mib,
        "wall_seconds": round(time.monotonic() - started, 2),
        "records": len(rows),
    }
    (args.output_dir / "train_results.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    model.save_pretrained(str(args.output_dir))
    tok.save_pretrained(str(args.output_dir))

    if args.plant is not None:
        cmd = [
            sys.executable, str(ROOT / "round_receipt.py"),
            "--checkpoint-path", str(args.output_dir),
            "--out", str(args.output_dir / "round_receipt.json"),
            "--plant", str(args.plant),
        ]
        subprocess.run(cmd, check=True)
    print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
