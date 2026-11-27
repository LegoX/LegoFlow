"""scripts/training_signal.py: the contrast between two training runs on demonstrations neither trained on.

Nothing can be trained here. What can be built and proven is the path: whole repositories held out of a
round's records, each held-out record scored where the Trainer would have supervised it, and the two runs
compared per repository. On an identity run the two runs are the same model, so the contrast is exactly 0.
"""

from __future__ import annotations

import importlib.util
import math
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
from test_lf_supervised_view import CharTokenizer, a_record  # noqa: E402,F401  (the Trainer's view on a tokenizer of one token per character)

spec = importlib.util.spec_from_file_location("training_signal", ROOT / "scripts" / "training_signal.py")
signal = importlib.util.module_from_spec(spec)
sys.modules.setdefault(spec.name, signal)
spec.loader.exec_module(signal)


def loss(task: str, nll: float) -> dict:
    return {"task": task, "repo": task.rsplit("-", 1)[0], "nll": nll, "tokens": 10}


def test_whole_repositories_are_held_out_of_a_round_s_records():
    records = [{"_instance_id": task} for task in ("o__a-1", "o__a-2", "o__b-1", "o__c-1")]
    split = signal.split_development(records, holdout=["o__b", "o__c"])
    assert [r["_instance_id"] for r in split["development"]] == ["o__b-1", "o__c-1"] and [r["_instance_id"] for r in split["training"]] == ["o__a-1", "o__a-2"]
    draws = {tuple(signal.split_development(records, share=0.25, seed=seed)["repositories"]) for seed in range(12)}
    assert len(draws) > 1 and all(len(drawn) == 1 for drawn in draws)          # one repository, and not always the same one
    drawn = signal.split_development(records, share=0.25, seed=5)
    assert drawn == signal.split_development(records, share=0.25, seed=5)       # and the same one at the same seed
    assert not {r["_instance_id"] for r in drawn["development"]} & {r["_instance_id"] for r in drawn["training"]}
    # every repository is held out whole, and one is always held out when there is any record at all
    small = signal.split_development([{"_instance_id": "o__a-1"}, {"_instance_id": "o__b-1"}], share=0.25, seed=3)
    assert len(small["development"]) == 1 and len(small["training"]) == 1
    assert signal.split_development([], share=0.25) == {"development": [], "training": [], "repositories": []}


def test_u_is_averaged_per_task_then_per_repository_and_is_exactly_zero_for_an_identity_run():
    losses = [loss("o__a-1", 2.0), loss("o__a-1", 4.0), loss("o__a-2", 3.0), loss("o__b-1", 6.0)]     # task o__a-1: 3.0
    same = signal.contrast(losses, losses)
    assert same == {"U": 0.0, "repositories": {"o__a": 0.0, "o__b": 0.0}, "repositories_candidate_better": 0, "tasks": 3}
    control = [loss("o__a-1", 3.0), loss("o__a-1", 3.0), loss("o__a-2", 5.0), loss("o__b-1", 6.0)]    # o__a: 4.0 against 3.0
    assert signal.contrast(losses, control) == {"U": 0.5, "repositories": {"o__a": 1.0, "o__b": 0.0}, "repositories_candidate_better": 1, "tasks": 3}
    # a repository with three records does not outweigh one with a single record
    many = [loss("o__a-1", 1.0)] + [loss("o__b-1", 1.0 + i / 100) for i in range(3)]          # three records of o__b, one of o__a
    control = [dict(row, nll=row["nll"] + (2.0 if row["repo"] == "o__b" else 0.0)) for row in many]
    assert signal.contrast(many, control)["U"] == pytest.approx(1.0)                             # (0 + 2) / 2, not 6 / 4
    one_side = signal.contrast(many, [row for row in control if row["repo"] == "o__a"])
    assert one_side["repositories"] == {"o__a": 0.0} and one_side["U"] == 0.0                    # only repositories both runs scored
    assert signal.contrast([], []) is None


def test_the_loss_is_taken_only_where_the_trainer_would_have_supervised():
    """The model's row i is its prediction of the token at position i from everything before it."""
    vocab, labels = 10, [-100, 5, -100, 7]
    perfect = [[-math.inf] * vocab for _ in labels]
    uniform = [[-math.log(vocab)] * vocab for _ in labels]
    for row, target in ((1, 5), (3, 7)):
        perfect[row][target] = 0.0
    assert signal.mean_nll(perfect, labels) == pytest.approx(0.0, abs=1e-9) and signal.mean_nll(uniform, labels) == pytest.approx(math.log(vocab))
    for surprise in (0.0, 3.0):                                           # what it says at masked positions changes nothing
        masked = [list(row) for row in uniform]
        masked[0][0], masked[2][9] = -surprise, -surprise
        assert signal.mean_nll(masked, labels) == pytest.approx(math.log(vocab))
    assert signal.mean_nll(uniform, [-100, -100]) is None


def test_a_tiny_model_scores_the_records_and_an_identity_run_is_zero():
    torch = pytest.importorskip("torch")
    pytest.importorskip("transformers")
    from transformers import GPT2Config, GPT2LMHeadModel

    torch.manual_seed(0)
    model = GPT2LMHeadModel(GPT2Config(vocab_size=256, n_positions=512, n_embd=16, n_layer=1, n_head=2, bos_token_id=1, eos_token_id=2)).eval()
    tokenizer = CharTokenizer()                                           # one token per character: every id is below 256
    records = [{"_instance_id": task, "messages": a_record(units=1)} for task in ("owner__repo-1", "owner__repo-2")]
    candidate = [signal.record_loss(model, tokenizer, record, cutoff_len=512) for record in records]
    assert all(row["tokens"] > 0 and math.isfinite(row["nll"]) for row in candidate)
    assert [(row["task"], row["repo"]) for row in candidate] == [("owner__repo-1", "owner__repo"), ("owner__repo-2", "owner__repo")]
    assert signal.contrast(candidate, candidate)["U"] == 0.0
    # the same positions the Trainer's encoder supervises, and no other
    view = signal.load_view()
    seen = view.supervised_view(tokenizer, records[0]["messages"], 512)
    assert candidate[0]["tokens"] == sum(label != -100 for label in seen["labels"])
    # a record with nothing supervised in it has no loss to report
    nothing = {"_instance_id": "owner__repo-3", "messages": [{"role": "system", "content": "S"}, {"role": "user", "content": "q"}]}
    assert signal.record_loss(model, tokenizer, nothing, cutoff_len=512) is None
    with torch.no_grad():                                                 # another model: another loss
        model.transformer.h[0].attn.c_attn.weight.add_(1.0)
    control = [signal.record_loss(model, tokenizer, record, cutoff_len=512) for record in records]
    result = signal.contrast(candidate, control)
    assert result["U"] != 0.0 and math.isfinite(result["U"]) and result["repositories_candidate_better"] in (0, 1)
