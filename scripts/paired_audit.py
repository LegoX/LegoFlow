#!/usr/bin/env python3
"""The audit's paired verdict: two checkpoints on the same sealed tasks, assignment by assignment.

A fine-tuned model is compared with the model it came from on the same tasks, so that what differs is the model and
not the tasks. From two efficiency reports (`efficiency_metrics.py`, one row an assignment) over the same tasks this
gives:

- who solved what: the tasks only the candidate solved (wins), only the baseline solved (losses), both, neither;
- pass@1 for each, their difference, and an interval from resampling whole repositories with a fixed seed: tasks of
  one repository are not independent drawings, so as many repositories as the audit holds are drawn, each with the
  same chance and with replacement, and the difference is recomputed over the tasks drawn; fewer than 100
  resamplings make no interval; a task either report did not measure withholds the verdict, and so does a report
  that does not cover exactly the sealed audit when that is given (`--audit`);
- the cost per assignment and per solve for each, turns, input and output, and their ratios;
- a verdict fixed before any score: `positive` when the whole interval is above zero, `negative` when it is all
  below, and `inconclusive` otherwise. A point estimate alone never promotes anything.

General knowledge is checked the same way (`retention`): the paired change on fixed items in points, and whether
the lower bound of its interval stays above -3 points. An answer is 1 (right), 0 (wrong) or null (the model could
not be asked); items are paired by their id when the probe's records are given, else by position; more than a
twentieth of the items unanswered refuses the reading.

`--accept` reads a child's verdict and its knowledge verdict and says whether the child meets what was fixed
before any score: a positive verdict on pass@1, turns, input and output per solve each down by their share, no
cost per assignment up, and general knowledge retained.

Usage:
  python3 scripts/paired_audit.py --candidate <metrics.json> --baseline <metrics.json> [--audit <audit_24.txt>] \
      [--runs 2000] [--seed 7] [--out verdict.json]
  python3 scripts/paired_audit.py --knowledge <answers.json> --knowledge-baseline <answers.json>   # per-item answers
  python3 scripts/paired_audit.py --accept <verdict.json> --accept-knowledge <knowledge.json> [--out accepted.json]

Usage:
  python3 scripts/paired_audit.py --candidate <metrics.json> --baseline <metrics.json> [--runs 2000] [--seed 7] [--out verdict.json]
  python3 scripts/paired_audit.py --knowledge <candidate.json> --knowledge-baseline <baseline.json>   # per-item accuracies
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import random
import sys
from pathlib import Path

SCHEMA = "legoflow.paired_audit.v1"
SUMMARY = "Two checkpoints on the same sealed tasks, assignment by assignment, with an interval drawn by repository."
COSTS = ("turns", "input_tokens", "output_tokens")
RETENTION_FLOOR = -3.0        # points: the paired lower bound of the knowledge change must stay above this
MIN_RUNS = 100                # fewer resamplings than these cannot place the 2.5% and 97.5% points of an interval
TARGET_GAIN = 0.10            # +10 pp repository-cluster lower bound target for headline comparisons
UNMEASURED = ("infra", "build")   # as efficiency_metrics names a trial where the model was never at work
TARGETS = {"turns": 0.20, "input_tokens": 0.30, "output_tokens": 0.25}   # less of each per solve; none more per assignment
UNANSWERED = 0.05              # more than this share of items unanswered: no reading of a change in knowledge

_DRAW = importlib.util.spec_from_file_location("seal_draw", Path(__file__).resolve().parent.parent / "blocks" / "evaluator" / "scripts" / "seal_draw.py")
assert _DRAW is not None and _DRAW.loader is not None
draw_tools = importlib.util.module_from_spec(_DRAW)
_DRAW.loader.exec_module(draw_tools)             # the one name for an issue's repository


def wilson(wins: int, of: int, z: float = 1.96) -> tuple[float, float]:
    """The Wilson interval for a proportion."""
    if not of:
        return 0.0, 0.0
    share = wins / of
    spread = z * (share * (1 - share) / of + z * z / (4 * of * of)) ** 0.5 / (1 + z * z / of)
    centre = (share + z * z / (2 * of)) / (1 + z * z / of)
    return (max(0.0, centre - spread), min(1.0, centre + spread))


def mean(rows: list[dict], key: str) -> float | None:
    return sum(float(row.get(key) or 0) for row in rows) / len(rows) if rows else None


def by_task(report: dict) -> dict[str, dict]:
    """The report's rows, one a task. A task held twice is refused: an assignment is one task attempted once, and a
    second row would be counted twice."""
    rows: dict[str, dict] = {}
    for row in report.get("rows") or []:
        if isinstance(row, dict) and row.get("task"):
            if str(row["task"]) in rows:
                raise ValueError(f"the report holds the task {row['task']} more than once")
            rows[str(row["task"])] = row
    return rows


def cost_of(rows: list[dict]) -> dict:
    """Turns, input and output per assignment (the mean over the assignments) and per solve (everything the
    assignments consumed over the number of solves, the failures included). A cost per solve is None when nothing
    was solved: a cost over nothing is undefined, never zero."""
    solved = [row for row in rows if row.get("solved")]

    def mean(group: list[dict], key: str) -> float | None:
        return sum(float(row.get(key) or 0) for row in group) / len(group) if group else None

    return {"assignment": {key: mean(rows, key) for key in COSTS},
            "solve": {key: (mean(rows, key) * len(rows) / len(solved) if rows and solved else None) for key in COSTS}}


def read_names(path: Path) -> list[str]:
    """The names in a text file; `#` starts a comment."""
    return sorted({line.split("#", 1)[0].strip() for line in path.read_text(encoding="utf-8").splitlines()} - {""})


def over(candidate: float | None, baseline: float | None) -> float | None:
    """Candidate over baseline; None where the baseline has no value (nothing solved) or is zero."""
    return candidate / baseline if candidate is not None and baseline else None


def ratio(candidate: dict, baseline: dict) -> dict:
    """Candidate over baseline for each cost."""
    return {key: over(candidate.get(key), baseline.get(key)) for key in candidate}


def _weighted_eval(picked: list[str], left: dict[str, dict], right: dict[str, dict],
                   task_stratum: dict[str, str], norm_weights: dict[str, float]) -> tuple[float, float, float]:
    """Compute stratum-weighted candidate pass@1, baseline pass@1, and paired difference over `picked`."""
    sums_c: dict[str, float] = {}
    sums_b: dict[str, float] = {}
    counts: dict[str, int] = {}
    for task in picked:
        s = task_stratum.get(task)
        if s is None or s not in norm_weights:
            raise ValueError(f"stratum mapping missing task {task!r}")
        counts[s] = counts.get(s, 0) + 1
        sums_c[s] = sums_c.get(s, 0.0) + (1.0 if left[task].get("solved") else 0.0)
        sums_b[s] = sums_b.get(s, 0.0) + (1.0 if right[task].get("solved") else 0.0)
    avail = sum(norm_weights[s] for s in counts)
    cand_p = sum((norm_weights[s] / avail) * (sums_c[s] / counts[s]) for s in counts)
    base_p = sum((norm_weights[s] / avail) * (sums_b[s] / counts[s]) for s in counts)
    return cand_p, base_p, cand_p - base_p


def parse_stratum_weights(spec: str, tasks: list[str]) -> dict:
    """Load stratum weights from a JSON file or `<seal_dir_or_json>:key1=w1,key2=w2` specification."""
    if ":" in spec and not Path(spec).is_file():
        seal_ref, raw_w = spec.rsplit(":", 1)
        seal_path = Path(seal_ref) / "seal.json" if Path(seal_ref).is_dir() else Path(seal_ref)
        sealed = json.loads(seal_path.read_text(encoding="utf-8"))
        req_weights: dict[str, float] = {}
        for part in raw_w.split(","):
            key, val = part.split("=", 1)
            req_weights[key.strip()] = float(val.strip())
        datasets = {str(src["dataset"]) for src in (sealed.get("inputs") or {}).get("sources", []) if src.get("dataset")}
        resolved_weights: dict[str, float] = {}
        for ds in sorted(datasets):
            if ds in req_weights:
                resolved_weights[ds] = req_weights[ds]
            else:
                matches = [val for k, val in req_weights.items() if k in ds]
                if len(matches) != 1:
                    raise ValueError(f"cannot map stratum key to dataset {ds!r} from {sorted(req_weights)}")
                resolved_weights[ds] = matches[0]
        task_stratum = {}
        for task in tasks:
            info = (sealed.get("tasks") or {}).get(task) or {}
            path = str(info.get("path") or "")
            matched_ds = next((ds for ds in datasets if f"/{ds}/" in f"/{path}" or path.startswith(f"{ds}/")), None)
            if matched_ds is None:
                raise ValueError(f"cannot infer stratum dataset for task {task!r} from seal path {path!r}")
            task_stratum[task] = matched_ds
        w_sum = sum(resolved_weights.values())
        return {"task_stratum": task_stratum, "weights": {k: v / w_sum for k, v in resolved_weights.items()}}
    loaded = json.loads(Path(spec).read_text(encoding="utf-8"))
    if isinstance(loaded, dict) and "task_stratum" in loaded and "weights" in loaded:
        w_sum = sum(float(v) for v in loaded["weights"].values())
        return {"task_stratum": {str(k): str(v) for k, v in loaded["task_stratum"].items()},
                "weights": {str(k): float(v) / w_sum for k, v in loaded["weights"].items()}}
    raise ValueError(f"unsupported stratum weights spec {spec!r}")


def compare(candidate: dict, baseline: dict, runs: int = 2000, seed: int = 7, audit: list[str] | None = None, *,
            min_gain: float = TARGET_GAIN, comparator: str | None = None, stratum_weights: dict | None = None) -> dict:
    """The paired comparison of two efficiency reports over the same tasks. The interval resamples whole
    repositories: as many as the audit holds, each with the same chance and with replacement, and the difference
    is recomputed over the tasks drawn. A repository of forty losses is then one draw among the repositories, as
    it is one independent unit in the audit."""
    left, right = by_task(candidate), by_task(baseline)
    if set(left) != set(right):
        raise ValueError("the two reports must be over the same tasks")
    if audit is not None and set(left) != set(audit):
        raise ValueError(f"the reports must cover exactly the sealed audit: {len(set(audit) - set(left))} of its "
                         f"{len(set(audit))} tasks are missing and {len(set(left) - set(audit))} are not of it")
    unmeasured = sorted(task for task in left if left[task].get("state") in UNMEASURED or right[task].get("state") in UNMEASURED)
    if unmeasured:
        raise ValueError(f"{len(unmeasured)} tasks were not measured in both reports (the environment failed, or the "
                         f"agent never worked): the verdict waits until they are, as {unmeasured[:3]}")
    if not left:
        raise ValueError("the reports hold no assignment: these are not efficiency reports")
    if runs < MIN_RUNS:
        raise ValueError(f"runs is a number of resamplings, at least {MIN_RUNS}")
    tasks = sorted(left)
    repositories: dict[str, list[str]] = {}
    for task in tasks:
        repositories.setdefault(draw_tools.repository_of(task), []).append(task)
    net_of = {task: int(bool(left[task].get("solved"))) - int(bool(right[task].get("solved"))) for task in tasks}
    wins = [task for task in tasks if net_of[task] == 1]
    losses = [task for task in tasks if net_of[task] == -1]
    solved = {"candidate": sum(1 for task in tasks if left[task].get("solved")),
              "baseline": sum(1 for task in tasks if right[task].get("solved"))}
    difference = (solved["candidate"] - solved["baseline"]) / len(tasks) if tasks else 0.0
    groups = sorted(repositories)
    chooser = random.Random(seed)
    drawn = []
    weighted_drawn = []
    w_map = (stratum_weights or {}).get("task_stratum") if stratum_weights else None
    w_norm = (stratum_weights or {}).get("weights") if stratum_weights else None
    for _ in range(runs if tasks else 0):
        picked = [task for _ in groups for task in repositories[chooser.choice(groups)]]   # whole repositories, with replacement
        drawn.append(sum(net_of[task] for task in picked) / len(picked))                    # over the tasks drawn
        if w_map is not None and w_norm is not None:
            weighted_drawn.append(_weighted_eval(picked, left, right, w_map, w_norm)[2])
    drawn.sort()
    interval = [drawn[int(0.025 * (runs - 1))], drawn[int(0.975 * (runs - 1))]] if drawn else [0.0, 0.0]
    leq_zero = sum(1 for val in drawn if val <= 0.0)
    p_one_sided = (1 + leq_zero) / (len(drawn) + 1) if drawn else 1.0
    leq_zero_share = leq_zero / len(drawn) if drawn else 1.0
    verdict = "positive" if interval[0] > 0 else "negative" if interval[1] < 0 else "inconclusive"
    weighted_out = None
    if w_map is not None and w_norm is not None:
        w_c, w_b, w_d = _weighted_eval(tasks, left, right, w_map, w_norm)
        weighted_drawn.sort()
        w_int = [weighted_drawn[int(0.025 * (runs - 1))], weighted_drawn[int(0.975 * (runs - 1))]] if weighted_drawn else [0.0, 0.0]
        w_leq = sum(1 for val in weighted_drawn if val <= 0.0)
        weighted_out = {
            "weights": w_norm,
            "pass_at_1": {"candidate": w_c, "baseline": w_b},
            "difference": w_d,
            "interval": w_int,
            "success": "positive" if w_int[0] > 0 else "negative" if w_int[1] < 0 else "inconclusive",
            "p_one_sided": (1 + w_leq) / (len(weighted_drawn) + 1) if weighted_drawn else 1.0,
            "leq_zero_share": w_leq / len(weighted_drawn) if weighted_drawn else 1.0,
        }
    costs = {"candidate": cost_of(list(left.values())), "baseline": cost_of(list(right.values()))}
    both_solved = [task for task in tasks if left[task].get("solved") and right[task].get("solved")]
    joint = {name: {key: mean([rows[task] for task in both_solved], key) for key in COSTS} if both_solved else None
             for name, rows in (("candidate", left), ("baseline", right))}     # on the tasks both solved, each side's own
    rates = {name: {key: over(costs[name]["solve"][key], costs[name]["assignment"][key]) for key in COSTS}
             for name in costs}                # a solve's cost over an assignment's: how much more a solve spends
    return {"schema": SCHEMA, "tasks": len(tasks), "repositories": len(groups), "wins": len(wins), "losses": len(losses),
            "both": sum(1 for task in tasks if left[task].get("solved") and right[task].get("solved")),
            "neither": sum(1 for task in tasks if not left[task].get("solved") and not right[task].get("solved")),
            "pass_at_1": {name: (solved[name] / len(tasks) if tasks else 0.0) for name in ("candidate", "baseline")},
            "pass_at_1_interval": {name: list(wilson(solved[name], len(tasks))) for name in ("candidate", "baseline")},
            "difference": difference, "interval": interval, "success": verdict,
            "p_one_sided": p_one_sided, "leq_zero_share": leq_zero_share,
            **({"weighted": weighted_out} if weighted_out is not None else {}),
            "positive_gain": interval[0] > 0, "target_gain": float(min_gain),
            "met_target": interval[0] >= float(min_gain), "comparator": comparator, "runs": runs, "seed": seed,
            "won_tasks": wins, "lost_tasks": losses, "cost": costs, "on_tasks_both_solved": joint,
            "solve_over_assignment": rates,
            "ratio": {name: ratio(costs["candidate"][name], costs["baseline"][name]) for name in ("assignment", "solve")}}


def answers_of(value: object) -> tuple[dict | list, bool]:
    """Per-item answers as 1 (right), 0 (wrong) or None (the model could not be asked): a list by position, or the
    record the knowledge probe writes beside its list, by item id."""
    if isinstance(value, dict) and isinstance(value.get("answers"), list):
        return {str(row["id"]): (None if row.get("unavailable") else float(bool(row.get("correct"))))
                for row in value["answers"] if isinstance(row, dict)}, True
    if isinstance(value, list):
        return [None if item is None else float(item) for item in value], False
    raise ValueError("knowledge answers are a list with one number an item, or the probe's record of them")


def retention(candidate: object, baseline: object, runs: int = 2000, seed: int = 7) -> dict:
    """The paired change in general knowledge, in points, and whether its lower bound stays above the floor. An item
    is worth a point when it turns from wrong to right and loses one the other way; items are paired by their id
    when the records say it, else by position; an item either model could not be asked is left out, and too many of
    them refuse the reading."""
    (one, by_id), (two, other_by_id) = answers_of(candidate), answers_of(baseline)
    if by_id != other_by_id or len(one) != len(two) or not one or (by_id and set(one) != set(two)):
        raise ValueError("the two answers hold the same items, at least one")
    pairs = [(one[key], two[key]) for key in sorted(one)] if by_id else list(zip(one, two, strict=True))
    unavailable = {"candidate": sum(1 for first, _ in pairs if first is None),
                   "baseline": sum(1 for _, second in pairs if second is None)}
    changes = [100.0 * (first - second) for first, second in pairs if first is not None and second is not None]
    if not changes or max(unavailable.values()) > UNANSWERED * len(pairs):
        raise ValueError(f"the models could not be asked too many items ({unavailable} of {len(pairs)}): "
                         f"the change in knowledge cannot be read")
    if runs < MIN_RUNS:
        raise ValueError(f"runs is a number of resamplings, at least {MIN_RUNS}")
    chooser = random.Random(seed)
    change = sum(changes) / len(changes)
    drawn = sorted(sum(chooser.choice(changes) for _ in changes) / len(changes) for _ in range(runs))
    lower, upper = drawn[int(0.025 * (runs - 1))], drawn[int(0.975 * (runs - 1))]
    return {"schema": SCHEMA, "items": len(pairs), "paired": len(changes), "unavailable": unavailable, "change": change,
            "interval": [lower, upper], "lower_bound": lower, "floor": RETENTION_FLOOR, "retained": lower > RETENTION_FLOOR}


def accept(verdict: dict, knowledge: dict) -> dict:
    """Whether a child meets what was fixed before any score: a positive verdict on pass@1; turns, input and output
    per solve each down by its share; no cost per assignment up; and general knowledge retained."""
    ratio = verdict.get("ratio") or {}
    checks = {"pass_at_1": verdict.get("success") == "positive"}
    for key, share in TARGETS.items():
        per_solve, per_assignment = (ratio.get("solve") or {}).get(key), (ratio.get("assignment") or {}).get(key)
        checks[f"{key}_per_solve"] = per_solve is not None and per_solve <= 1 - share
        checks[f"{key}_per_assignment"] = per_assignment is not None and per_assignment < 1
    checks["knowledge"] = knowledge.get("retained") is True
    return {"schema": SCHEMA, "accepted": all(checks.values()), "checks": checks,
            "met_target": verdict.get("met_target"), "targets": TARGETS, "floor": RETENTION_FLOOR}




def fixed_sequence(primary1: dict, primary2: dict, secondary: dict | None = None, alpha: float = 0.05) -> dict:
    """Hierarchical FWER=0.05 gate: test `primary1` (`S2_active > S2_frozen`), then `primary2` (`S2_active > S1`) iff step 1 holds."""
    p1 = primary1.get("p_one_sided")
    p2 = primary2.get("p_one_sided")
    step1_pass = p1 is not None and float(p1) <= alpha
    step2_pass = bool(step1_pass and p2 is not None and float(p2) <= alpha)
    out = {
        "schema": SCHEMA,
        "alpha": float(alpha),
        "primary1": {"comparator": primary1.get("comparator") or "S2_active vs S2_frozen",
                     "difference": primary1.get("difference"), "interval": primary1.get("interval"),
                     "p_one_sided": p1, "passed": step1_pass},
        "primary2": {"comparator": primary2.get("comparator") or "S2_active vs S1",
                     "difference": primary2.get("difference"), "interval": primary2.get("interval"),
                     "p_one_sided": p2, "tested": step1_pass, "passed": step2_pass},
        "rsi_confirmed": step1_pass and step2_pass,
    }
    if secondary is not None:
        p_sec = secondary.get("p_one_sided")
        out["secondary"] = {"comparator": secondary.get("comparator") or "S1 vs S0",
                            "difference": secondary.get("difference"), "interval": secondary.get("interval"),
                            "p_one_sided": p_sec, "passed": bool(p_sec is not None and float(p_sec) <= alpha)}
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=SUMMARY)
    parser.add_argument("--candidate", type=Path, help="the candidate's efficiency report")
    parser.add_argument("--baseline", type=Path, help="the baseline's efficiency report, over the same tasks")
    parser.add_argument("--knowledge", type=Path, help="the candidate's per-item knowledge answers (a JSON list, or the probe's record)")
    parser.add_argument("--knowledge-baseline", type=Path)
    parser.add_argument("--audit", type=Path, help="the sealed audit's task list: the reports must cover exactly it")
    parser.add_argument("--accept", type=Path, help="a child's verdict, to read against what was fixed before any score")
    parser.add_argument("--accept-knowledge", type=Path, help="that child's knowledge verdict")
    parser.add_argument("--runs", type=int, default=2000)
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--min-gain", type=float, default=TARGET_GAIN, help="target lower-bound gain in pass@1 (default 0.10)")
    parser.add_argument("--comparator", default=None, help="optional label naming the paired comparison")
    parser.add_argument("--stratum-weights", default=None, help="optional `<seal>:ds1=w1,ds2=w2` or JSON weights spec")
    parser.add_argument("--sequence", default=None, help="comma-separated verdict JSON paths: P1,P2[,S1_VS_S0]")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv if argv is not None else sys.argv[1:])
    try:
        if args.sequence:
            paths = [Path(part.strip()) for part in args.sequence.split(",") if part.strip()]
            if len(paths) not in (2, 3):
                raise ValueError("--sequence requires 2 or 3 comma-separated verdict JSON paths")
            loaded = [json.loads(path.read_text(encoding="utf-8")) for path in paths]
            verdict = fixed_sequence(loaded[0], loaded[1], loaded[2] if len(loaded) == 3 else None)
        elif args.knowledge:
            verdict = retention(json.loads(args.knowledge.read_text(encoding="utf-8")),
                                json.loads(args.knowledge_baseline.read_text(encoding="utf-8")), args.runs, args.seed)
        elif args.accept:
            verdict = accept(json.loads(args.accept.read_text(encoding="utf-8")),
                             json.loads(args.accept_knowledge.read_text(encoding="utf-8")))
        elif args.candidate and args.baseline:
            cand_rep = json.loads(args.candidate.read_text(encoding="utf-8"))
            base_rep = json.loads(args.baseline.read_text(encoding="utf-8"))
            audit_names = read_names(args.audit) if args.audit else None
            task_keys = sorted(set(by_task(cand_rep)) | set(by_task(base_rep)))
            s_weights = parse_stratum_weights(args.stratum_weights, task_keys) if args.stratum_weights else None
            verdict = compare(cand_rep, base_rep, args.runs, args.seed, audit_names,
                              min_gain=args.min_gain, comparator=args.comparator, stratum_weights=s_weights)
        else:
            print("ERROR: give --candidate and --baseline, or --knowledge and --knowledge-baseline, or --accept and "
                  "--accept-knowledge, or --sequence", file=sys.stderr)
            return 2
    except (OSError, ValueError, KeyError, TypeError) as failure:
        print(f"ERROR: {failure}", file=sys.stderr)
        return 2
    if args.out:
        args.out.write_text(json.dumps(verdict, indent=1) + "\n", encoding="utf-8")
    if "rsi_confirmed" in verdict:
        print(f"fixed-sequence FWER={verdict['alpha']}: P1={verdict['primary1']['passed']} "
              f"(p={verdict['primary1']['p_one_sided']:.4g}), P2={verdict['primary2']['passed']} "
              f"(p={verdict['primary2']['p_one_sided']:.4g}) -> rsi_confirmed={verdict['rsi_confirmed']}")
        return 0
    if "accepted" in verdict:
        print(f"{'accepted' if verdict['accepted'] else 'NOT accepted'}: " + ", ".join(
            f"{name} {'met' if met else 'not met'}" for name, met in verdict["checks"].items()))
        return 0 if verdict["accepted"] else 1
    if "pass_at_1" in verdict:
        comp = f" [{verdict['comparator']}]" if verdict.get("comparator") else ""
        print(f"{verdict['tasks']} tasks over {verdict['repositories']} repositories{comp}: {verdict['wins']} won, "
              f"{verdict['losses']} lost; pass@1 {verdict['pass_at_1']['candidate']:.3f} against "
              f"{verdict['pass_at_1']['baseline']:.3f}; difference {verdict['difference']:+.3f}, "
              f"interval {verdict['interval']}, p_one={verdict['p_one_sided']:.4g}: {verdict['success']} "
              f"(target +{verdict.get('target_gain', TARGET_GAIN) * 100:.0f}pp "
              f"{'met' if verdict.get('met_target') else 'not met'})")
    else:
        print(f"knowledge over {verdict['items']} items: {verdict['change']:+.2f} points, interval {verdict['interval']}; "
              f"{'retained' if verdict['retained'] else 'NOT retained'} (floor {RETENTION_FLOOR})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
