"""Tests for Round-5 BF16 merge, DPO dataset encoding, and chunked-head sequential DPO trainer."""
from __future__ import annotations

import importlib.util
import json
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest
import torch
import torch.nn.functional as F
from torch import nn

ROOT = Path(__file__).resolve().parents[1]
TRAINER_SCRIPTS = ROOT / "blocks" / "trainer" / "scripts"
sys.path.insert(0, str(ROOT / "tests"))
from test_decision_windows import Chars, call, tool


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, TRAINER_SCRIPTS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


pref = _load("train_chunked_preferences")
dpo_enc = _load("encode_native_dpo")
merger = _load("merge_lora_bf16")


class TinyLoRALinear(nn.Module):
    """Minimal frozen base linear + trainable LoRA `(A, B)` adapter with toggleable `disable_adapter`."""

    def __init__(self, in_features: int, out_features: int, r: int = 4, alpha: float = 8.0, zero_b: bool = False) -> None:
        super().__init__()
        self.base = nn.Linear(in_features, out_features, bias=False)
        for p in self.base.parameters():
            p.requires_grad = False
        self.lora_a = nn.Parameter(torch.randn(r, in_features) * 0.05)
        self.lora_b = nn.Parameter(torch.zeros(out_features, r) if zero_b else torch.randn(out_features, r) * 0.05)
        self.scale = alpha / r
        self.disabled = False

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        out = self.base(x)
        if self.disabled:
            return out
        delta = F.linear(F.linear(x, self.lora_a), self.lora_b) * self.scale
        return out + delta


class TinyBackbone(nn.Module):
    def __init__(self, vocab: int = 512, hidden: int = 64, *, zero_b: bool = False) -> None:
        super().__init__()
        self.emb = nn.Embedding(vocab, hidden)
        self.emb.weight.requires_grad = False
        self.proj1 = TinyLoRALinear(hidden, hidden, r=4, alpha=8.0, zero_b=zero_b)
        self.proj2 = TinyLoRALinear(hidden, hidden, r=4, alpha=8.0, zero_b=zero_b)
        self.norm = nn.LayerNorm(hidden)
        for p in self.norm.parameters():
            p.requires_grad = False

    def forward(self, input_ids: torch.Tensor, attention_mask: torch.Tensor | None = None, use_cache: bool = False):
        h = self.emb(input_ids)
        h = h + F.silu(self.proj1(h))
        h = h + self.proj2(h)
        h = self.norm(h)
        return (h,)


class TinyLoRACausalLM(nn.Module):
    def __init__(self, vocab: int = 512, hidden: int = 64, *, zero_b: bool = False) -> None:
        super().__init__()
        self.model = TinyBackbone(vocab=vocab, hidden=hidden, zero_b=zero_b)
        self.lm_head = nn.Linear(hidden, vocab, bias=False)
        for p in self.lm_head.parameters():
            p.requires_grad = False

    @contextmanager
    def disable_adapter(self):
        mods = [m for m in self.modules() if isinstance(m, TinyLoRALinear)]
        prev = [m.disabled for m in mods]
        try:
            for m in mods:
                m.disabled = True
            yield
        finally:
            for m, p in zip(mods, prev, strict=True):
                m.disabled = p

    def forward(self, input_ids: torch.Tensor, attention_mask: torch.Tensor | None = None):
        hidden = self.model(input_ids=input_ids, attention_mask=attention_mask)[0]
        return type("Out", (), {"logits": self.lm_head(hidden)})()


def _synthetic_rows(vocab: int = 512, seq_c: int = 96, seq_r: int = 72) -> list[dict]:
    g = torch.Generator().manual_seed(123)

    def make_row(norm: str, has_pair: bool, c_len: int, r_len: int, *, disjoint: bool = False) -> dict:
        c_ids = torch.randint(10, vocab, (c_len,), generator=g).tolist()
        if disjoint:
            c_dpo = [(-100 if i < 48 else c_ids[i]) for i in range(c_len)]
            c_nll = [(-100 if (i < 20 or 40 <= i < 64) else c_ids[i]) for i in range(c_len)]
        else:
            c_dpo = [(-100 if i < 20 else c_ids[i]) for i in range(c_len)]
            c_nll = [(-100 if (i < 20 or 40 <= i < 55) else c_ids[i]) for i in range(c_len)]
        r_ids = torch.randint(10, vocab, (r_len,), generator=g).tolist() if has_pair else [0]
        r_dpo = ([(-100 if i < 20 else r_ids[i]) for i in range(r_len)] if has_pair else [-100])
        return {
            "task": f"t-{norm}-{has_pair}-{c_len}-{disjoint}",
            "has_pair": has_pair,
            "length_norm": norm,
            "chosen_input_ids": c_ids,
            "chosen_attention_mask": [1] * len(c_ids),
            "chosen_labels": c_nll,
            "chosen_dpo_labels": c_dpo,
            "rejected_input_ids": r_ids,
            "rejected_attention_mask": ([1] * len(r_ids) if has_pair else [0]),
            "rejected_dpo_labels": r_dpo,
        }

    return [
        make_row("sum", True, seq_c, seq_r),
        make_row("mean", True, seq_c - 10, seq_r - 18, disjoint=True),
        make_row("sum", False, seq_c - 4, 1),
        make_row("mean", True, seq_c - 6, seq_r),
    ]


def _full_logit_logp_and_nll(model, ids, dpo_l, nll_l, norm: str):
    logits = model(input_ids=ids).logits.float()[:, :-1, :]
    targets = ids[:, 1:]
    ce = F.cross_entropy(logits.reshape(-1, logits.size(-1)), targets.reshape(-1), reduction="none").reshape(targets.shape)
    m_d = (dpo_l[:, 1:] != -100).float()
    logp = -(ce * m_d).sum()
    if norm == "mean":
        logp = logp / m_d.sum().clamp_min(1.0)
    if nll_l is None:
        return logp, logits.sum() * 0.0
    m_n = (nll_l[:, 1:] != -100).float()
    nll = (ce * m_n).sum() / m_n.sum().clamp_min(1.0)
    return logp, nll


def test_p_minus_r_zero_invariant_at_zero_init_and_failure_guard() -> None:
    torch.manual_seed(0)
    model = TinyLoRACausalLM(zero_b=True)
    rows = _synthetic_rows()
    refs, max_diff = pref.compute_ref_cache(model, rows, torch.device("cpu"), chunk_size=16)
    assert max_diff < 1e-6 and len(refs) == len(rows)

    # Non-zero LoRA violates P - R == 0 at init and must abort loudly.
    bad_model = TinyLoRACausalLM(zero_b=False)
    with pytest.raises(RuntimeError, match="P - R"):
        pref.compute_ref_cache(bad_model, rows, torch.device("cpu"), chunk_size=16)


@pytest.mark.parametrize("dtype", [torch.float32, torch.bfloat16])
def test_chunked_sequential_dpo_matches_full_logit_loss_and_gradients(dtype) -> None:
    torch.manual_seed(7)
    rows = _synthetic_rows()
    beta, nll_weight, accum = 0.1, 0.2, len(rows)

    # First compute step-0 ref cache on zero-init clone, then load non-zero adapter weights so grads are non-trivial.
    m_ref = TinyLoRACausalLM(zero_b=False).to(dtype=dtype)
    # Build detached reference scores using disabled adapter on identical weights.
    zero_tmp = TinyLoRACausalLM(zero_b=True).to(dtype=dtype)
    zero_tmp.load_state_dict({k: (torch.zeros_like(v) if "lora_b" in k else v) for k, v in m_ref.state_dict().items()})
    ref_scores, _ = pref.compute_ref_cache(zero_tmp, rows, torch.device("cpu"), chunk_size=16)

    m_seq = TinyLoRACausalLM(zero_b=False).to(dtype=dtype)
    m_seq.load_state_dict(m_ref.state_dict())

    # 1. Exact full-logit simultaneous reference loss + gradients.
    m_ref.zero_grad(set_to_none=True)
    full_losses: list[float] = []
    for row, ref in zip(rows, ref_scores, strict=True):
        c_ids = torch.tensor(row["chosen_input_ids"], dtype=torch.long).unsqueeze(0)
        c_nll = torch.tensor(row["chosen_labels"], dtype=torch.long).unsqueeze(0)
        c_dpo = torch.tensor(row["chosen_dpo_labels"], dtype=torch.long).unsqueeze(0)
        p_c, nll_c = _full_logit_logp_and_nll(m_ref, c_ids, c_dpo, c_nll, row["length_norm"])
        if row["has_pair"]:
            r_ids = torch.tensor(row["rejected_input_ids"], dtype=torch.long).unsqueeze(0)
            r_dpo = torch.tensor(row["rejected_dpo_labels"], dtype=torch.long).unsqueeze(0)
            p_r, _ = _full_logit_logp_and_nll(m_ref, r_ids, r_dpo, None, row["length_norm"])
            delta = (p_c - ref["chosen"]) - (p_r - ref["rejected"])
            loss_i = -F.logsigmoid(beta * delta) + nll_weight * nll_c
        else:
            loss_i = nll_weight * nll_c
        full_losses.append(float(loss_i.item()))
        (loss_i / float(accum)).backward()

    # 2. Chunked 16-position sequential single-branch backward.
    m_seq.zero_grad(set_to_none=True)
    seq_losses: list[float] = []
    for row, ref in zip(rows, ref_scores, strict=True):
        out = pref.sequential_preference_step(
            m_seq, row, ref, torch.device("cpu"),
            beta=beta, nll_weight=nll_weight, grad_accum=accum, chunk_size=16,
        )
        seq_losses.append(out["loss"])

    loss_tol = 1e-5 if dtype == torch.float32 else 2e-2
    grad_atol = 1e-4 if dtype == torch.float32 else 5e-3
    grad_rtol = 1e-4 if dtype == torch.float32 else 2e-2
    for lf, ls in zip(full_losses, seq_losses, strict=True):
        assert abs(lf - ls) < loss_tol

    ref_grads = {n: p.grad.detach().float() for n, p in m_ref.named_parameters() if p.requires_grad}
    seq_grads = {n: p.grad.detach().float() for n, p in m_seq.named_parameters() if p.requires_grad}
    assert set(ref_grads) == set(seq_grads) and len(ref_grads) == 4
    for name, ref_g in ref_grads.items():
        assert torch.allclose(ref_g, seq_grads[name], atol=grad_atol, rtol=grad_rtol), name


def test_encode_native_dpo_turn_zero_false_finish_positive_only_and_dedup(tmp_path: Path) -> None:
    tok = Chars()
    tools = [{"type": "function", "function": {"name": "view_file", "parameters": {"path": "string"}}},
             {"type": "function", "function": {"name": "str_replace", "parameters": {"path": "string"}}},
             {"type": "function", "function": {"name": "finish", "parameters": {}}}]
    sys_msg = {"role": "system", "content": "Fix."}
    usr_msg = {"role": "user", "content": "Fix bug."}
    prefix_c = [
        sys_msg, usr_msg,
        call("view_file", {"path": "a.py"}, "s1"), tool("s1", "1: x = 1"),
        call("str_replace", {"path": "a.py", "old_str": "1", "new_str": "2"}, "s2"), tool("s2", "updated"),
    ]
    rows = [
        {
            "task": "t__turn_zero",
            "source": "collector",
            "sibling": "active",
            "pair_type": "turn_zero",
            "chosen_messages": [*prefix_c, call("finish", {}, "s3"), tool("s3", "")],
            "chosen_supervised_turns": [2, 4, 6],
            "rejected_messages": [sys_msg, usr_msg, call("finish", {}, "r1"), tool("r1", "")],
            "tools": tools,
        },
        {
            "task": "t__false_finish",
            "source": "handoff",
            "sibling": "active",
            "pair_type": "false_finish",
            "shared_prefix_len": 6,
            "chosen_messages": [
                *prefix_c,
                call("str_replace", {"path": "a.py", "old_str": "2", "new_str": "3"}, "t1"), tool("t1", "ok"),
                call("finish", {}, "t2"), tool("t2", ""),
            ],
            "chosen_supervised_turns": [6, 8],
            "rejected_messages": [*prefix_c, call("finish", {}, "r2"), tool("r2", "")],
            "tools": tools,
        },
        {
            "task": "t__all_win",
            "source": "collector",
            "sibling": "active",
            "pair_type": "positive_only",
            "chosen_messages": [*prefix_c, call("finish", {}, "s3"), tool("s3", "")],
            "chosen_supervised_turns": [2, 4, 6],
            "tools": tools,
        },
    ]
    in_path = tmp_path / "episodes.jsonl"
    in_path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    out_dir = tmp_path / "dpo_arrow"
    stats = dpo_enc.encode_dpo_dataset(in_path, out_dir, "chars", cutoff_len=4096, rendered_tokenizer=tok)
    assert stats["records"] == 3
    assert (stats["turn_zero_pairs"], stats["false_finish_pairs"], stats["positive_only"]) == (1, 1, 1)

    from datasets import load_from_disk
    ds = load_from_disk(str(out_dir))["train"]
    by_task = {row["task"]: row for row in ds}
    assert by_task["t__turn_zero"]["length_norm"] == "sum" and by_task["t__turn_zero"]["has_pair"] is True
    assert by_task["t__false_finish"]["length_norm"] == "mean" and by_task["t__false_finish"]["has_pair"] is True
    # Shared 6-message prefix in false_finish must be completely masked in rejected_dpo_labels.
    ff = by_task["t__false_finish"]
    prefix_tok_len = len(tok.encode(tok.render(dpo_enc.windows.mapping_arguments(prefix_c), tools, add_generation_prompt=False)))
    assert all(lab == -100 for lab in ff["rejected_dpo_labels"][:prefix_tok_len])
    assert any(lab != -100 for lab in ff["rejected_dpo_labels"][prefix_tok_len:])
    assert by_task["t__all_win"]["has_pair"] is False

    # Enforce <= 1 winner/pair per issue.
    dup = tmp_path / "dup.jsonl"
    dup.write_text("".join(json.dumps(r) + "\n" for r in [rows[0], rows[0]]), encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate task"):
        dpo_enc.encode_dpo_dataset(dup, tmp_path / "dup_out", "chars", rendered_tokenizer=tok)


def test_merge_adapter_model_verifies_logit_parity() -> None:
    from peft import LoraConfig, TaskType, get_peft_model
    from transformers import LlamaConfig, LlamaForCausalLM

    torch.manual_seed(4)
    cfg = LlamaConfig(vocab_size=128, hidden_size=32, intermediate_size=64, num_hidden_layers=1, num_attention_heads=4, num_key_value_heads=4)
    base = LlamaForCausalLM(cfg)
    peft_m = get_peft_model(base, LoraConfig(task_type=TaskType.CAUSAL_LM, r=4, lora_alpha=8, target_modules="all-linear"))
    for n, p in peft_m.named_parameters():
        if "lora_B" in n:
            with torch.no_grad():
                p.normal_(0.0, 0.05)
    probes = [torch.randint(0, 128, (1, 16)), torch.randint(0, 128, (1, 24))]
    merged, stats = merger.merge_adapter_model(base, peft_m, probes)
    assert stats["max_abs_logit_diff"] < 1e-5
    assert merged is not None
