#!/usr/bin/env python3
"""One fork of the loop: three children of one parent, what each is trained on, and the one that is promoted.

A round trains three children of the same parent on purpose. Active learns from the collector's own solves and from
a teacher's continuations out of the collector's states; Frozen from a collector that never changed; Teacher-only
from the teacher alone. They are comparable only when they come from one parent and their receipts say so. This
plans the three beside each other and, run again after an interrupt, continues:

- The parent is a verified round receipt. A round already planned from another parent is refused.
- Each child gets a directory: `mix.json` (which lessons, in the round's shares: `scripts/select_lessons.py`),
  `lf.json` (one record an action, cut to windows by the Trainer's `decision_windows.py`, so a record teaches its
  last turn), `request.json` and `train.yaml` (the one-card QLoRA profile, `qlora_config.py`), all naming the
  parent's adapter as the parent, and `plant.json`, what the run is made of, for the receipt the Trainer writes
  after it (`round_receipt.py --plant`). What exists is not written again.
- The mix is 25/50/25 (collector, handoff, inherited) until the ledger holds eight distinct repairs by the student
  collectors; then it is 50/25/25.
- A child with a round receipt is `trained` when its receipt verifies and its plant names this round's parent, and
  `refused` otherwise (trained from another parent, or changed since its receipt was written). Only `trained`
  children enter the evaluation queue, each with its receipt and the seal's registry.
- Run again, the same call continues the round: the plan holds the hash of each child's four files, of the lessons
  and of the seal. A child whose files changed after it was planned, or whose lessons touch a task the seal
  protects, is refused; other lessons or another seal refuse the round; two trained children with one set of
  weights (by their bytes: adapters of one shape share the receipt's manifest hash) are refused.
- Nothing here allocates a purchase or trains: the ledger is read, never written, and the plan records its state.
- The child that is propagated is Active, and only it.

Usage:
  python3 scripts/round_fork.py fork --parent-receipt <round_receipt.json> --base <model dir> --seal <seal dir> \\
      --lessons lessons.jsonl --ledger rollouts.jsonl --out <round dir> --round N --tokenizer <name or path> \\
      [--students student-S1,student-S2] [--budget 200000]
  python3 scripts/round_fork.py closing --plan <round dir>/plan.json --closing <evaluator profile> \\
      [--serving <the request that served the parent>]

`closing` writes each trained child what its closing evaluation needs, beside its request, and prints the variables
its `closing-eval` and `report` stages take: the child's own checkpoint and its own receipt.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import itertools
import json
import os
import sys
from pathlib import Path

import yaml

SCHEMA = "legoflow.round_fork.v1"
SUMMARY = "One fork of the loop: three children of one parent, what each is trained on, and the one that is promoted."
CHILDREN = ("active", "frozen", "teacher_only")
SECOND_FORK_AFTER = 8            # distinct repairs by the student collectors before the second mix
SEED, WINDOW, AUDIT = 20261203, 4096, 24      # the lesson draw's seed, the training window, the audit set a checkpoint is scored on
ROOT = Path(__file__).resolve().parent


class Refused(ValueError):
    """A rule of the round, not a broken input, stands in the way."""


def tools(name: str):
    """A script of this repository by its file name, wherever it lives."""
    for folder in (ROOT, ROOT.parent / "blocks" / "trainer" / "scripts", ROOT.parent / "blocks" / "evaluator" / "scripts"):
        if (folder / f"{name}.py").is_file():
            spec = importlib.util.spec_from_file_location(name, folder / f"{name}.py")
            assert spec is not None and spec.loader is not None
            module = importlib.util.module_from_spec(spec)
            sys.modules.setdefault(name, module)
            spec.loader.exec_module(module)
            return module
    raise FileNotFoundError(name)


selector, windows, qlora, plant, seal = (tools(name) for name in ("select_lessons", "decision_windows", "qlora_config",
                                                                    "receipt_plant", "seal_subsets"))
maker = tools("make_lessons")
TOOL_SCHEMA = maker.TOOL_SCHEMA     # the student's two tools when it collects, and when it is scored
messages_of = maker.messages_of


def served_name_of(weights: str | None, checkpoint: str | None) -> str:
    """The name a child's adapter is served under: the student's name and the first characters of its weights' hash,
    so that no other child, and not the parent, answers to it."""
    return f"student-{str(weights or checkpoint or '')[:12]}"


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def named(path: Path) -> str:
    """A path as the repository names it when it is inside the repository, so that a request planned on one machine
    is read on the one that trains; any other path as it is."""
    resolved = path.resolve()
    return os.path.relpath(resolved, ROOT.parent) if resolved.is_relative_to(ROOT.parent) else str(resolved)


def located(name: str) -> Path:
    """A path as `named` wrote it, where this repository stands."""
    path = Path(name)
    return path if path.is_absolute() else ROOT.parent / path


CHILD_FILES = ("request.json", "lf.json", "train.yaml", "mix.json", "plant.json", "dpo_episodes.jsonl")   # what a child's plan is made of


def plant_spec(folder: Path, parent: Path, parent_receipt: Path, parent_plant: dict, chosen: dict, *,
               precision: str = "nf4", objective: str = "sft", merged_base: Path | None = None) -> dict:
    """What a child's training run is made of, as the Trainer's `receipt_plant.py` names it."""
    inherited = parent_plant.get("inputs") or {}

    def near(path) -> str:
        return os.path.relpath(path, folder)

    quant_name = "bnb-nf4-4bit" if precision == "nf4" else ("bf16-lora" if objective == "sft" else "bf16-dpo")
    spec: dict = {
        "parent_receipt": near(parent_receipt),
        "mix": "mix.json",
        "renderer": "decision_windows.v1" if objective == "sft" else "decision_windows.dpo.v1",
        "quantization": quant_name,
        "labels": {"coding": int(chosen.get("labels") or sum(int(window.get("labels") or 0) for window in chosen["selected"]))},
        "steps": None,
    }
    if merged_base is not None:
        spec["s1_receipt"] = near(parent_receipt)
        spec["merged_base"] = near(merged_base)
    else:
        spec["adapter"] = near(parent)
    if objective == "dpo":
        spec["dpo_dataset"] = "dpo_episodes.jsonl"
        spec["config"] = "request.json"
        spec["objective"] = "dpo_nll"
    else:
        spec["records"] = "lf.json"
        spec["config"] = "train.yaml"
    for name in ("base", "tokenizer_template", "anchors"):
        if (inherited.get(name) or {}).get("path"):
            spec[name] = near(inherited[name]["path"])
    return spec


def fresh_repairs(ledger: list[dict], students: set[str]) -> int:
    """The distinct tasks the student collectors solved by themselves: a fresh start of theirs, marked done and
    solved. A continuation a teacher finished is the teacher's repair, not the student's."""
    return len({str(row.get("task")) for row in ledger
                if row.get("state") == "done" and row.get("solved") is True and row.get("collector") in students
                and row.get("kind", "fresh") == "fresh"})


def write_once(path: Path, text: str) -> None:
    """Write a file once: a round resumed keeps what it already wrote."""
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def fingerprints(folder: Path) -> dict:
    """The hashes of what a child's directory holds of its plan; empty before it is planned."""
    return {name: sha256_file(folder / name) for name in CHILD_FILES if (folder / name).is_file()}


def tasks_of(folder: Path) -> list[str]:
    """The tasks a child's lessons come from, read from its mix."""
    path = folder / "mix.json"
    if not path.is_file():
        return []
    try:
        mix = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return sorted({str(lesson.get("task")) for lesson in (mix.get("selected") or []) if isinstance(lesson, dict)})


def _exposure_stats(selected: list[dict], target_shares: dict[str, float], budget: int) -> dict:
    """Recompute per-source label shares, budget shortfalls, and counts from a kept lesson list."""
    by_source = {}
    for source in selector.SOURCES:
        rows = [row for row in selected if row.get("source") == source]
        by_source[source] = {
            "tasks": len({str(row["task"]) for row in rows}),
            "records": len(rows),
            "labels": sum(int(row.get("labels", 0)) for row in rows),
        }
    total = sum(item["labels"] for item in by_source.values())
    shares = {source: (by_source[source]["labels"] / total if total > 0 else 0.0) for source in selector.SOURCES}
    shortfall = {
        source: delta
        for source, target in target_shares.items()
        if (delta := int(budget * target - by_source.get(source, {}).get("labels", 0))) > 0
    }
    return {"total_labels": total, "shares": shares, "shortfall": shortfall, "by_source": by_source}


def prepare(out: Path, name: str, parent: Path, base: Path, chosen: dict, tokenizer, round_: int, gpu: int = 0,
            parent_receipt: Path | None = None, parent_plant: dict | None = None, *, window: int = WINDOW,
            precision: str = "nf4", objective: str = "sft", merged_base: Path | None = None) -> dict:
    """One child's directory: its chosen lessons/episodes, mix, request, trainer YAML (SFT) or DPO dataset, and plant."""
    folder = out / name
    if objective == "dpo":
        folder.mkdir(parents=True, exist_ok=True)
        dpo_enc = tools("encode_native_dpo")
        ep_path = folder / "dpo_episodes.jsonl"
        rows = chosen["selected"]
        write_once(ep_path, "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))
        stats = dpo_enc.encode_dpo_dataset(
            ep_path, folder / "dpo_arrow", str(merged_base or base), cutoff_len=int(window),
            overwrite=False, rendered_tokenizer=tokenizer,
        )
        encoded_exposure = {
            "records": stats["records"],
            "labels": stats["chosen_nll_labels"],
            "turn_zero_pairs": stats["turn_zero_pairs"],
            "false_finish_pairs": stats["false_finish_pairs"],
            "positive_only": stats["positive_only"],
            "chosen_dpo_labels": stats["chosen_dpo_labels"],
            "rejected_dpo_labels": stats["rejected_dpo_labels"],
        }
        chosen = {**chosen, "encoded_exposure": encoded_exposure, "records": stats["records"], "labels": stats["chosen_nll_labels"]}
        write_once(folder / "mix.json", json.dumps(chosen, indent=1) + "\n")
        request = {
            "base": named(merged_base) if merged_base is not None else str(base),
            "objective": "dpo_nll",
            "precision": precision,
            "cutoff_len": int(window),
            "dpo_arrow": named(folder / "dpo_arrow"),
            "dataset_file": named(ep_path),
            "dataset_name": f"{name}-round-{round_}",
            "output_dir": named(folder / "training"),
            "learning_rate": 5e-6,
            "gpu": int(gpu),
        }
        write_once(folder / "request.json", json.dumps(request, indent=1) + "\n")
        if parent_receipt is not None:
            write_once(folder / "plant.json", json.dumps(
                plant_spec(folder, parent, parent_receipt, parent_plant or {}, chosen,
                           precision=precision, objective=objective, merged_base=merged_base), indent=1) + "\n")
        return {"status": "pending", "parent": named(merged_base) if merged_base else str(parent),
                "receipt": None, "plant_sha256": None, "checkpoint_sha256": None,
                "weights_sha256": None, "reason": None, "records": stats["records"],
                "request": str(folder / "request.json"), "files": fingerprints(folder)}

    try:
        written = maker.write_training_records(
            chosen["selected"], folder / "lf.json", tokenizer, cutoff=int(window), default_tools=TOOL_SCHEMA, overwrite=False,
        )
    except ValueError as failure:
        raise Refused(str(failure).replace("no lesson fits", f"no lesson of the sibling {name!r} fits")) from failure
    rejected_ids = {item["lesson"] for item in written["rejected"] if isinstance(item, dict) and item.get("lesson")}
    kept = [row for row in chosen["selected"] if row.get("id") not in rejected_ids]
    post_cut = _exposure_stats(kept, chosen["target_shares"], chosen["budget"])
    encoded_exposure = {
        "records": written["records"],
        "labels": written["labels"],
        "estimated_labels": post_cut["total_labels"],
        "shares": post_cut["shares"],
        "shortfall": post_cut["shortfall"],
        "by_source": post_cut["by_source"],
        "windows_rejected_count": len(written["rejected"]),
    }
    chosen = {
        **chosen,
        "shares": post_cut["shares"],
        "shortfall": post_cut["shortfall"],
        "encoded_exposure": encoded_exposure,
        "windows_rejected": written["rejected"],
        "records": written["records"],
        "labels": written["labels"],
    }   # what the child really trains on
    write_once(folder / "mix.json", json.dumps(chosen, indent=1) + "\n")
    request: dict = {
        "base": named(merged_base) if merged_base is not None else str(base),
        **({} if merged_base is not None else {"parent_adapter": named(parent)}),
        "dataset_file": named(folder / "lf.json"),
        "dataset_name": f"{name}-round-{round_}",
        "output_dir": named(folder / "training"),
        "learning_rate": 2e-5,
        "gpu": int(gpu),
        **({"cutoff_len": int(window)} if int(window) != WINDOW else {}),
        **({"precision": precision} if precision != "nf4" else {}),
    }
    write_once(folder / "request.json", json.dumps(request, indent=1) + "\n")
    if parent_receipt is not None:
        write_once(folder / "plant.json", json.dumps(
            plant_spec(folder, parent, parent_receipt, parent_plant or {}, chosen,
                       precision=precision, objective=objective, merged_base=merged_base), indent=1) + "\n")
    if not (folder / "train.yaml").exists():
        qlora.training_yaml(request, folder)
    return {"status": "pending", "parent": str(merged_base or parent), "receipt": None, "plant_sha256": None,
            "checkpoint_sha256": None, "weights_sha256": None, "reason": None, "records": written["records"],
            "request": str(folder / "request.json"), "files": fingerprints(folder)}


def child_status(folder: Path, parent: str, *, parent_receipt_path: Path | None = None, merged_base: Path | None = None) -> dict:
    """`trained`, `refused` or `pending`, from the child's round receipt when it has one: where the Trainer
    writes it, in the request's output directory."""
    request = folder / "request.json"
    receipt_path = folder / "training" / "round_receipt.json"
    if request.is_file():
        receipt_path = located(str(json.loads(request.read_text(encoding="utf-8")).get("output_dir") or folder / "training")) / "round_receipt.json"
    if not receipt_path.is_file():
        return {"status": "pending", "receipt": None, "plant_sha256": None, "checkpoint_sha256": None,
                "weights_sha256": None, "reason": None}
    shown = {"receipt": str(receipt_path), "reason": None}
    try:
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        problems = plant.verify(receipt, receipt_path.resolve())
    except (OSError, ValueError, KeyError, TypeError) as failure:
        return {**shown, "status": "refused", "plant_sha256": None, "checkpoint_sha256": None, "weights_sha256": None,
                "reason": f"its receipt cannot be read: {failure}"}
    shown |= {"plant_sha256": receipt.get("plant_sha256"), "checkpoint_sha256": receipt.get("checkpoint_sha256"),
              "weights_sha256": (receipt.get("weights") or {}).get("sha256")}
    inputs = (receipt.get("plant") or {}).get("inputs") or {}
    trained_from = (inputs.get("adapter") or {}).get("path")
    if merged_base is not None:
        got_mb = (inputs.get("merged_base") or {}).get("path")
        got_s1 = (inputs.get("s1_receipt") or inputs.get("parent_receipt") or {}).get("path")
        if got_mb is None or located(str(got_mb)).resolve() != merged_base.resolve():
            return {**shown, "status": "refused",
                    "reason": f"it was trained from merged_base {got_mb}, which is not {merged_base}"}
        if parent_receipt_path is not None and (got_s1 is None or located(str(got_s1)).resolve() != parent_receipt_path.resolve()):
            return {**shown, "status": "refused",
                    "reason": f"its s1_receipt {got_s1} does not match {parent_receipt_path}"}
    elif trained_from is None or located(str(trained_from)).resolve() != Path(located(str(parent))).resolve():
        return {**shown, "status": "refused",
                "reason": f"it was trained from {trained_from}, which is not this round's parent {parent}"}
    return {**shown, "status": "refused" if problems else "trained", "reason": "; ".join(problems) or None}


def planned_status(folder: Path, sealed: dict, recorded: dict | None) -> str | None:
    """Why a child planned earlier is refused when the fork is continued, or None: a file of its plan changed
    after planning, or its lessons touch a task the seal protects."""
    for name, pinned in (recorded or {}).items():
        current = folder / name
        if not current.is_file() or sha256_file(current) != pinned:
            return f"its {name} changed after the round was planned"
    refused = seal.check_training(sealed, tasks_of(folder))
    if refused:
        return f"its lessons touch a task the seal protects ({refused[0][0]}{', among others' if len(refused) > 1 else ''})"
    return None


def fork(out: Path, parent_receipt: Path, base: Path, seal_dir: Path, lessons_path: Path, ledger_path: Path, tokenizer,
         round_: int = 2, students: set[str] | None = None, budget: int = 200000, gpu: int = 0,
         audit_size: int = AUDIT, *, match_mode: str = "matched", window: int = WINDOW, precision: str = "nf4",
         objective: str = "sft", merged_base: Path | None = None, children_names: tuple[str, ...] | None = None) -> dict:
    """Plan the fork, or continue one already planned: the same call does both."""
    if match_mode not in ("matched", "equal_budget"):
        raise ValueError(f"unsupported match_mode {match_mode!r}")
    if precision not in ("nf4", "bf16") or objective not in ("sft", "dpo"):
        raise ValueError(f"unsupported precision={precision!r} or objective={objective!r}")
    merged_base = merged_base.resolve() if merged_base is not None else None
    parent_receipt = parent_receipt.resolve()
    active_children = tuple(children_names or CHILDREN)
    if not active_children or any(name not in CHILDREN for name in active_children):
        raise ValueError(f"children must be a non-empty subset of {CHILDREN}, got {active_children!r}")
    students = students or set()
    receipt = json.loads(parent_receipt.read_text(encoding="utf-8"))
    problems = plant.verify(receipt, parent_receipt.resolve())
    if problems:
        raise Refused(f"the parent's receipt does not hold: {'; '.join(problems)}")
    parent = located(str(receipt["checkpoint_path"]))
    sealed = seal.intact(json.loads((seal_dir / "seal.json").read_text(encoding="utf-8")), seal_dir)
    protected, repositories = set(sealed["protected"]["ids"]), set(sealed["protected"]["repositories"])
    lessons = selector.load(lessons_path)
    ledger = [json.loads(line) for line in ledger_path.read_text(encoding="utf-8").splitlines() if line.strip()] if ledger_path.is_file() else []
    mix = "equal_budget" if match_mode == "equal_budget" else (
        "second_fork" if fresh_repairs(ledger, students) >= SECOND_FORK_AFTER else "first_fork"
    )
    # Each child draws from its own collector's lessons in the round's shares; Teacher-only from the teacher's alone.
    try:
        own = {name: selector.select(lessons, name, selector.MIXES["teacher_only" if name == "teacher_only" else mix], budget,
                                     protected, repositories, SEED + round_) for name in active_children}
        matched = (
            selector.compare({"active": own["active"], "frozen": own["frozen"]}, mode=match_mode)
            if ("active" in own and "frozen" in own) else None
        )
    except ValueError as failure:                    # a child with nothing to train on is a round that cannot be planned
        raise Refused(f"the round cannot be planned: {failure}") from failure
    chosen = {"teacher_only": own["teacher_only"]} if "teacher_only" in own else {}
    for name in ("active", "frozen"):
        if name not in own:
            continue
        if matched is None:
            chosen[name] = own[name]
            continue
        post_match = _exposure_stats(matched["selected"][name], own[name]["target_shares"], own[name]["budget"])
        pre_match = {
            "selected_count": len(own[name]["selected"]),
            "labels": sum(int(row.get("labels", 0)) for row in own[name]["selected"]),
            "shares": own[name]["shares"],
            "shortfall": own[name]["shortfall"],
            "by_source": _exposure_stats(
                own[name]["selected"], own[name]["target_shares"], own[name]["budget"]
            )["by_source"],
        }
        chosen[name] = {
            **own[name],
            "selected": matched["selected"][name],
            "unique": matched["unique"][name],
            "shares": post_match["shares"],
            "shortfall": post_match["shortfall"],
            "pre_match_selection": pre_match,
            "common_support": {"mode": matched["mode"], "fresh_tasks": matched["fresh_tasks"]},
            "unused_supply": matched["unused_supply"],
        }
    identity = {"receipt": str(parent_receipt.resolve()), "checkpoint": str(parent), "checkpoint_sha256": receipt["checkpoint_sha256"],
                "plant_sha256": receipt.get("plant_sha256")}
    inputs = {"lessons_sha256": sha256_file(lessons_path), "seal_sha256": sha256_file(seal_dir / "seal.json")}
    plan_path = out / "plan.json"
    previous = json.loads(plan_path.read_text(encoding="utf-8")) if plan_path.is_file() else None
    if previous is not None and previous["parent"]["plant_sha256"] != identity["plant_sha256"]:
        raise Refused(f"{out} was forked from another parent ({previous['parent']['checkpoint']}); give a new --out")
    if previous is not None and previous.get("inputs") != inputs:
        named = {"lessons_sha256": "lessons", "seal_sha256": "seal"}
        changed = [named[key] for key, value in inputs.items() if (previous.get("inputs") or {}).get(key) != value]
        raise Refused(f"the {' and the '.join(changed)} changed since {out} was planned; the children would no longer "
                     f"be comparable. Give a new --out")
    children: dict[str, dict] = {}
    for name in active_children:
        folder = out / name
        if not (folder / "request.json").is_file():
            children[name] = prepare(out, name, parent, base, chosen[name], tokenizer, round_, gpu, parent_receipt.resolve(),
                                      receipt.get("plant") or {}, window=window, precision=precision,
                                      objective=objective, merged_base=merged_base)
            continue
        recorded = ((previous or {}).get("children") or {}).get(name) or {}
        reason = planned_status(folder, sealed, recorded.get("files"))
        children[name] = {"status": "pending", "receipt": None, "plant_sha256": None, "checkpoint_sha256": None,
                          "weights_sha256": None, "reason": None, **prepare_shown(folder),
                          "files": recorded.get("files") or fingerprints(folder)}
        children[name].update(
            {"status": "refused", "reason": reason}
            if reason else child_status(folder, str(parent), parent_receipt_path=parent_receipt, merged_base=merged_base)
        )
    for first, second in itertools.combinations(active_children, 2):     # two children with one set of weights
        one, two = children[first], children[second]
        if one["status"] == two["status"] == "trained" and one["weights_sha256"] and one["weights_sha256"] == two["weights_sha256"]:
            for name, other in ((first, second), (second, first)):
                children[name].update(status="refused", reason=f"its checkpoint has {other}'s weights: two children of one "
                                                              f"round cannot be the same checkpoint")
    for name in active_children:                             # the name each child's adapter will be served under
        children[name]["served_name"] = served_name_of(children[name].get("weights_sha256"), children[name].get("checkpoint_sha256"))
    plan = {"schema": SCHEMA, "round": round_, "mix": mix, "fresh_repairs": fresh_repairs(ledger, students), "parent": identity,
            "inputs": inputs, "audit_size": int(audit_size), "children": children, "promote": "active",
            "evaluation": [{"child": name, "receipt": children[name]["receipt"],
                            "checkpoint": str(Path(children[name]["receipt"]).parent) if children[name]["receipt"] else None,
                            "served_name": children[name]["served_name"],
                            "registry": str(seal_dir / f"registry_{int(audit_size)}.json")}
                           for name in active_children if children[name]["status"] == "trained"],
            "allocation": {"ledger": str(ledger_path), "lines": len(ledger), "sha256": sha256_file(ledger_path) if ledger_path.is_file() else None}}
    out.mkdir(parents=True, exist_ok=True)
    plan_path.write_text(json.dumps(plan, indent=1) + "\n", encoding="utf-8")
    return plan


def prepare_shown(folder: Path) -> dict:
    """What an already prepared child's directory says."""
    request = folder / "request.json"
    shown = json.loads(request.read_text(encoding="utf-8")) if request.is_file() else {}
    mix = folder / "mix.json"
    return {"parent": shown.get("parent_adapter"), "request": str(request) if request.is_file() else None,
            "records": json.loads(mix.read_text(encoding="utf-8")).get("records") if mix.is_file() else None,
            "files": fingerprints(folder)}


def closing(plan: dict, profile_path: Path, serving_path: Path | None = None, serving_root: str | None = None) -> list[dict]:
    """Each trained child's closing evaluation. Its profile is written beside its request, never inside the
    checkpoint: a file added there changes what its receipt hashed. The profile names the child's checkpoint and,
    when the round's profile names a job prefix, a prefix of the child's own, so that the jobs of three children
    are never read as one; and its model is the name the child's adapter is served under, which carries the first
    characters of the weights' hash, so that the audit asks for that child and for nothing else. From the request
    that served the parent comes the request that serves the child, its adapter under that name and at the
    child's checkpoint under `serving_root`, the place the repository has on the machine that serves (the
    checkpoint's own path when that is not given)."""
    profile = yaml.safe_load(profile_path.read_text(encoding="utf-8")) or {}
    inputs = (profile.get("runtime_info") or {}).get("input") or {}
    prefix = (inputs.get("harbor_job") or {}).get("job_name_prefix")
    written = []
    for item in plan["evaluation"]:
        folder = Path(plan["children"][item["child"]]["request"]).parent
        own = json.loads(json.dumps(profile))                 # a copy at every level: the round's profile stays as it is
        own_inputs = own.setdefault("runtime_info", {}).setdefault("input", {})
        served = str(item.get("served_name") or plan["children"][item["child"]].get("served_name") or served_name_of(None, None))
        own_inputs["local_model_serving"] = {**(inputs.get("local_model_serving") or {}),
                                             "from_trainer_checkpoint": item["checkpoint"]}
        own_inputs["llm_api"] = {**(inputs.get("llm_api") or {}), "model": f"openai/{served}"}   # the route is the model's name
        agent_cfg = own_inputs.get("agent")
        if isinstance(agent_cfg, dict) and isinstance(agent_cfg.get("kwargs"), dict) and "probe_model" in agent_cfg["kwargs"]:
            agent_cfg["kwargs"]["probe_model"] = served
        if prefix:
            own_inputs["harbor_job"] = {**inputs["harbor_job"], "job_name_prefix": f"{prefix}-{item['child']}"}
        (folder / "closing.yaml").write_text(yaml.safe_dump(own, sort_keys=False), encoding="utf-8")
        row = {"child": item["child"], "checkpoint": item["checkpoint"], "receipt": item["receipt"],
               "closing": str(folder / "closing.yaml")}
        if serving_path is not None:
            request = json.loads(serving_path.read_text(encoding="utf-8"))
            relative = named(Path(item["checkpoint"]))
            checkpoint = f"{serving_root}/{relative}" if serving_root and not relative.startswith("/") else item["checkpoint"]
            request["adapter"] = {"name": served, "path": checkpoint}
            (folder / "serving.json").write_text(json.dumps(request, indent=1) + "\n", encoding="utf-8")
            row.update(serving=str(folder / "serving.json"), served_name=served)
        written.append(row)
    return written


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=SUMMARY)
    sub = parser.add_subparsers(dest="command", required=True)
    planning = sub.add_parser("fork", help="plan the three children, or continue a planned round")
    planning.add_argument("--parent-receipt", type=Path, required=True)
    planning.add_argument("--base", type=Path, required=True, help="the parent's base model, for the children's requests")
    planning.add_argument("--seal", type=Path, required=True)
    planning.add_argument("--lessons", type=Path, required=True)
    planning.add_argument("--ledger", type=Path, required=True, help="the rollouts ledger; read, never written")
    planning.add_argument("--out", type=Path, required=True, help="the round's directory")
    planning.add_argument("--round", type=int, required=True)
    planning.add_argument("--tokenizer", help="the student's tokenizer, by name or path (the windows are cut with it)")
    planning.add_argument("--students", default="", help="comma-separated names of the student collectors in the ledger")
    planning.add_argument("--budget", type=int, default=200000, help="coding labels a child trains on")
    planning.add_argument("--gpu", type=int, default=0, help="the card every child trains on, as the host numbers it")
    planning.add_argument("--audit-size", type=int, default=AUDIT, help="number of sealed tasks in each closing evaluation")
    planning.add_argument("--match-mode", choices=("matched", "equal_budget"), default="matched")
    planning.add_argument("--window", type=int, default=WINDOW, help="cutoff length in tokens for training records")
    planning.add_argument("--precision", choices=("nf4", "bf16"), default="nf4")
    planning.add_argument("--objective", choices=("sft", "dpo"), default="sft")
    planning.add_argument("--merged-base", type=Path, help="merged BF16 base model directory (for S1-merged -> S2 DPO)")
    planning.add_argument("--children", default="active,frozen,teacher_only", help="comma-separated child arms")
    queuing = sub.add_parser("closing", help="each trained child's closing profile, and the stages that follow")
    queuing.add_argument("--plan", type=Path, required=True, help="the round's plan.json")
    queuing.add_argument("--closing", type=Path, required=True, help="the round's evaluator profile")
    queuing.add_argument("--serving", type=Path, help="the request that served the parent")
    queuing.add_argument("--serving-root", default="", help="where the repository stands on the machine that serves the models")
    return parser.parse_args(argv)


def plan_round(args: argparse.Namespace) -> int:
    if not args.tokenizer:
        raise ValueError("--tokenizer is needed: without the student's tokenizer no window can be cut to what fits")
    tokenizer = windows.from_transformers(maker.load_hf_tokenizer(args.tokenizer))
    children_names = tuple(name.strip() for name in args.children.split(",") if name.strip())
    plan = fork(args.out, args.parent_receipt, args.base, args.seal, args.lessons, args.ledger, tokenizer, args.round,
                {name.strip() for name in args.students.split(",") if name.strip()}, args.budget, args.gpu,
                audit_size=args.audit_size, match_mode=args.match_mode, window=args.window, precision=args.precision,
                objective=args.objective, merged_base=args.merged_base, children_names=children_names)
    states = {name: child["status"] for name, child in plan["children"].items()}
    print(f"round {plan['round']} ({plan['mix']}) of {plan['parent']['checkpoint']}: {states}; to evaluate "
          f"{[item['child'] for item in plan['evaluation']]}; promoted: {plan['promote']}; plan {args.out / 'plan.json'}")
    return 0


def queue_closing(args: argparse.Namespace) -> int:
    for row in closing(json.loads(args.plan.read_text(encoding="utf-8")), args.closing, args.serving, args.serving_root or None):
        variables = (f"RSI_EVAL_CLOSING_PROFILE={row['closing']} RSI_EVAL_EXPECTED_CHECKPOINT={row['checkpoint']} "
                     f"RSI_ROUND_RECEIPT={row['receipt']}")
        print(f"{row['child']}: EVAL_CONFIG={row['closing']}" + (f"  SERVED_AS={row['served_name']}" if row.get("served_name") else ""))
        if row.get("serving"):
            print(f"  ON THE GPU HOST: SERVING_REQUEST={row['serving']} bash blocks/evaluator/scripts/serve_local_model.sh")
        print(f"  THEN: {variables} bash scripts/rsi_round.sh closing-eval")
        print(f"  THEN: {variables} bash scripts/rsi_round.sh report")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv if argv is not None else sys.argv[1:])
    try:
        return plan_round(args) if args.command == "fork" else queue_closing(args)
    except Refused as failure:
        print(f"ERROR: {failure}", file=sys.stderr)
        return 3
    except ImportError as failure:
        print(f"ERROR: no tokenizer here ({failure}); run where transformers is installed", file=sys.stderr)
        return 2
    except (OSError, ValueError, KeyError, TypeError) as failure:
        print(f"ERROR: {failure}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
