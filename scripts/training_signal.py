#!/usr/bin/env python3
"""The signal that only training can give: did one data mix teach more than another?

Nothing is trained on this machine. What is built here is the measurement, so that the first trained
checkpoints can be compared on the day they appear.

Two runs start from the same weights, get a common mix, and differ in a reserved portion: the records
one rule admits (the candidate) in one run, the records another rule admits (the control) in the other.
Whole repositories are held out of both. On their records each model is asked how likely it finds the
actions the agent took, at the positions where the Trainer would have supervised them: the same
encoder the record admission uses, checked token for token against LLaMA-Factory's. Per task the mean
over its records, per repository the mean over its tasks, and

    U = L_control - L_candidate,

averaged over the repositories. Positive means the candidate-trained model predicts held-out
demonstrated actions better. Alongside it, the paired difference in pass rate on other held-out tasks
says whether it solves more.

An identity run (the Trainer's fake_train) trains nothing: its two arms are the same model, and U is
exactly 0. That proves the path works; it is not a finding.

    python3 scripts/training_signal.py --candidate <model or checkpoint dir> --control <model or checkpoint dir> \\
        --lf blocks/tracer/artifacts/sft_data/round_001_admitted/lf.json --holdout owner__repo-1 \\
        --cutoff-len 131072 --out blocks/trainer/artifacts/contrast/round_001.json

--holdout names whole repositories (the part of a task id before its number). Without it a share of
the repositories is drawn at a seed. Either way the split is written with the result, so that the
training runs can leave exactly those repositories out.
"""

from __future__ import annotations

import argparse
import collections
import functools
import hashlib
import importlib.util
import json
import random
import sys
from pathlib import Path


@functools.cache
def load_view():
    """The Trainer's view of a record (scripts/lf_supervised_view.py beside this file): what it supervises."""
    spec = importlib.util.spec_from_file_location("training_signal_view", Path(__file__).resolve().parent / "lf_supervised_view.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def repository_of(task: str) -> str:
    """owner__repo-123 -> owner__repo"""
    return task.rsplit("-", 1)[0]


def digest(text: str) -> str:
    """The hash the record admission writes for a record's messages (scripts/lf_supervised_view.py)."""
    return load_view().digest(text)


def split_development(records: list[dict], *, holdout: list[str] | None = None, share: float = 0.25, seed: int = 1) -> dict:
    """Whole repositories held out of a round's records, so that no run trains on anything it is scored on."""
    repositories = sorted({repository_of(str(record.get("_instance_id"))) for record in records})
    if holdout:
        chosen = sorted(set(repositories) & set(holdout))
    elif repositories:
        chosen = sorted(random.Random(seed).sample(repositories, max(1, round(share * len(repositories)))))
    else:
        chosen = []
    in_development = lambda record: repository_of(str(record.get("_instance_id"))) in chosen  # noqa: E731
    return {"development": [record for record in records if in_development(record)],
            "training": [record for record in records if not in_development(record)], "repositories": chosen}


def mean_nll(log_probs, labels: list[int]) -> float | None:
    """Mean negative log-likelihood over the supervised positions. Row i of `log_probs` is the model's
    distribution for the token at position i, given everything before it; a label of -100 is not supervised.
    None when nothing is."""
    positions = [index for index, label in enumerate(labels) if label != -100]
    if not positions:
        return None
    return -sum(float(log_probs[index][labels[index]]) for index in positions) / len(positions)


def model_log_probs(model, input_ids: list[int]):
    """The model's log-probabilities for every token of a record, each from the tokens before it."""
    import torch  # noqa: PLC0415 (only the measurement needs it)

    with torch.no_grad():
        logits = model(input_ids=torch.tensor([input_ids], dtype=torch.long)).logits[0]
        log_probs = torch.log_softmax(logits.float(), dim=-1)
    return torch.cat([torch.full_like(log_probs[:1], float("-inf")), log_probs[:-1]])


def record_loss(model, tokenizer, record: dict, cutoff_len: int) -> dict | None:
    """One held-out record's loss under a model, counted where the Trainer would have supervised it.
    None for a record with nothing supervised in it."""
    seen = load_view().supervised_view(tokenizer, record.get("messages") or [], cutoff_len)
    if not seen["valid"]:
        return None
    nll = mean_nll(model_log_probs(model, seen["input_ids"]), seen["labels"])
    if nll is None:
        return None
    task = str(record.get("_instance_id") or "")
    return {"task": task, "repo": repository_of(task), "nll": nll, "tokens": sum(label != -100 for label in seen["labels"])}


def _per_repository(losses: list[dict]) -> dict[str, float]:
    by_task: dict[str, list[float]] = collections.defaultdict(list)
    for row in losses:
        by_task[row["task"]].append(row["nll"])
    by_repository: dict[str, list[float]] = collections.defaultdict(list)
    for task, values in by_task.items():
        by_repository[repository_of(task)].append(sum(values) / len(values))
    return {repository: sum(values) / len(values) for repository, values in by_repository.items()}


def contrast(candidate: list[dict], control: list[dict]) -> dict | None:
    """U over the repositories both runs scored: positive where the candidate-trained model predicts the
    held-out demonstrations better. None when there is nothing to compare."""
    scored, baseline = _per_repository(candidate), _per_repository(control)
    repositories = sorted(scored.keys() & baseline.keys())
    if not repositories:
        return None
    per_repository = {repository: baseline[repository] - scored[repository] for repository in repositories}
    return {"U": sum(per_repository.values()) / len(per_repository), "repositories": per_repository,
            "repositories_candidate_better": sum(value > 0 for value in per_repository.values()),
            "tasks": len({row["task"] for row in candidate} & {row["task"] for row in control})}


def evaluate(model, tokenizer, records: list[dict], cutoff_len: int) -> list[dict]:
    return [loss for loss in (record_loss(model, tokenizer, record, cutoff_len) for record in records) if loss]


def load_development(path: Path, manifest: dict) -> list[dict]:
    """The frozen development rows of a prepared contrast (scripts/prepare_quality_contrast.py), by task.

    Refuses a file that is not the one the manifest froze: a row removed or added changes what is measured.
    """
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != manifest["development"]["sha256"]:
        raise ValueError(f"{path} is not the development rows the manifest froze: its sha256 differs")
    return sorted((json.loads(line) for line in data.decode("utf-8").splitlines() if line.strip()), key=lambda row: str(row.get("task")))


def arm_of(receipt: dict, manifest: dict, expected: str | None = None) -> str:
    """Which arm of a prepared contrast a run trained on, read from its receipt (`mix_manifest_sha256`).

    Refuses a receipt that names neither arm, or one of another arm than the one expected.
    """
    arms = [arm for arm, info in manifest["arms"].items() if info["sha256"] == receipt.get("mix_manifest_sha256")]
    if not arms:
        raise ValueError("the receipt names neither arm of this contrast")
    if expected and arms[0] != expected:
        raise ValueError(f"the receipt is of the {arms[0]} arm, another mix than {expected}")
    return arms[0]


def score_rows(model, rows: list[dict]) -> list[dict]:
    """Each tokenized row's loss under a model, where its labels are set."""
    scored = []
    for row in rows:
        nll = mean_nll(model_log_probs(model, row["input_ids"]), row["labels"])
        if nll is not None:
            task = str(row.get("task") or "")
            scored.append({"task": task, "repo": repository_of(task), "nll": nll, "tokens": sum(label != -100 for label in row["labels"])})
    return scored


def contrast_of(candidate_receipt: dict, control_receipt: dict, manifest: dict, candidate: list[dict] | None = None,
               control: list[dict] | None = None) -> dict:
    """U between the runs two receipts name, scored on the same development rows. Two runs of one arm say nothing."""
    arms = {"candidate": arm_of(candidate_receipt, manifest), "control": arm_of(control_receipt, manifest)}
    if arms["candidate"] == arms["control"]:
        raise ValueError(f"both receipts are of the same arm ({arms['candidate']}): there is no contrast to read")
    return {"candidate_arm": arms["candidate"], "control_arm": arms["control"],
            **(contrast(candidate, control) if candidate is not None and control is not None else {})}


def load_model(name: str):
    from transformers import AutoModelForCausalLM  # noqa: PLC0415

    return AutoModelForCausalLM.from_pretrained(name).eval()


def main() -> int:
    parser = argparse.ArgumentParser(description="U between two training runs, on demonstrations neither trained on.")
    parser.add_argument("--candidate", required=True, help="model name or checkpoint directory of the run trained on the candidate mix")
    parser.add_argument("--control", required=True, help="the same for the control mix")
    parser.add_argument("--manifest", type=Path, help="contrast.json written by scripts/prepare_quality_contrast.py: score the runs on its frozen rows")
    parser.add_argument("--candidate-receipt", type=Path, help="with --manifest: the receipt of the run trained on the candidate arm")
    parser.add_argument("--control-receipt", type=Path, help="with --manifest: the receipt of the run trained on the control arm")
    parser.add_argument("--lf", nargs="+", type=Path, help="admitted LF files (the round's records)")
    parser.add_argument("--holdout", default="", help="comma-separated repositories to score on: whole ones, held out of both runs")
    parser.add_argument("--share", type=float, default=0.25, help="share of the repositories to draw when --holdout is not given")
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--tokenizer", default="Qwen/Qwen3.5-35B-A3B-Base")
    parser.add_argument("--cutoff-len", type=int, default=131072)
    parser.add_argument("--out", type=Path, help="also write the split and the per-record losses here")
    args = parser.parse_args()
    if args.manifest:
        if not (args.candidate_receipt and args.control_receipt):
            parser.error("--manifest needs --candidate-receipt and --control-receipt")
        return score_manifest(args)
    if not args.lf:
        parser.error("--lf is required unless --manifest is given")
    view = load_view()
    tokenizer = view.load_tokenizer(args.tokenizer)
    records = [record for path in args.lf for record in json.loads(path.read_text())]
    split = split_development(records, holdout=args.holdout.split(",") if args.holdout else None, share=args.share, seed=args.seed)
    if not split["development"]:
        sys.exit("ERROR: no record to score: name repositories that are in the records with --holdout")
    model = load_model(args.candidate)
    losses = {"candidate": evaluate(model, tokenizer, split["development"], args.cutoff_len)}
    if args.control != args.candidate:
        model = load_model(args.control)
    losses["control"] = evaluate(model, tokenizer, split["development"], args.cutoff_len)
    result = {**{key: getattr(args, key) for key in ("candidate", "control", "cutoff_len", "tokenizer")},
              "lf": [str(path) for path in args.lf], "development_repositories": split["repositories"],
              "training_tasks": sorted(str(record.get("_instance_id")) for record in split["training"]),
              "records": losses, "contrast": contrast(losses["candidate"], losses["control"])}
    print(json.dumps(result["contrast"], sort_keys=True))
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(result, indent=1) + "\n")
    return 0


def score_manifest(args) -> int:
    """U for a prepared contrast: both runs are scored on the frozen development rows, never on a tokenizer's output made here."""
    manifest = json.loads(args.manifest.read_text())
    try:
        development = load_development(args.manifest.parent / manifest["development"]["file"], manifest)
        receipts = {"candidate": json.loads(args.candidate_receipt.read_text()), "control": json.loads(args.control_receipt.read_text())}
        arms = {"candidate": arm_of(receipts["candidate"], manifest), "control": arm_of(receipts["control"], manifest)}
        if arms["candidate"] == arms["control"]:
            raise ValueError(f"both receipts are of the same arm ({arms['candidate']}): there is no contrast to read")
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    model = load_model(args.candidate)
    losses = {"candidate": score_rows(model, development)}
    if args.control != args.candidate:
        model = load_model(args.control)
    losses["control"] = score_rows(model, development)
    result = {**{key: getattr(args, key) for key in ("candidate", "control")},
              "manifest": str(args.manifest), "development": manifest["development"], "arms": arms,
              "checkpoints": {name: receipt.get("checkpoint_sha256") for name, receipt in receipts.items()},
              "records": losses, "contrast": contrast(losses["candidate"], losses["control"])}
    print(json.dumps(result["contrast"], sort_keys=True))
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(result, indent=1) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
