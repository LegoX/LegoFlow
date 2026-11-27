#!/usr/bin/env python3
"""The laptop stand-in for the training signal.

Whether one data mix teaches better than another cannot be measured here: nothing is trained.
What can be measured is which mix makes the order of a held-out trajectory's actions more
predictable. Every tool call of a record is put in a family by what it does (inspect, search,
edit, test, other); a count model over adjacent pairs is fitted to a mix; the held-out
trajectory is scored by the mean negative log probability of each of its transitions.

It tests transfer of coarse action order. It says nothing about code correctness, about what a
language model would learn, or about the value of particular patch tokens; a mix that has never
shown an edit cannot predict one, which is exactly the difference it is used for.

    python3 scripts/action_transfer_proxy.py --lf <lf.json> [<lf.json> ...] --cutoff-len 131072
"""

from __future__ import annotations

import argparse
import collections
import importlib.util
import json
import math
import re
import sys
from pathlib import Path

FAMILIES = ("start", "inspect", "search", "edit", "test", "other", "finish")
TEST_RUNNERS = re.compile(
    r"\b(?:pytest|py\.test|go\s+test|cargo\s+test|npm\s+(?:run\s+)?test|yarn\s+test|pnpm\s+test|jest|vitest|mocha|"
    r"make\s+(?:test|check)|mvn\s+(?:test|verify)|gradlew?\s+test|ctest|phpunit|tox|unittest|bazel\s+test|dotnet\s+test)\b"
    r"|run_tests?\.sh|/test[A-Za-z_]*\b")
SEARCH = re.compile(r"\b(?:grep|egrep|fgrep|rg|ag|ack|find|fd|locate|whereis)\b")
INSPECT = re.compile(
    r"^(?:ls|ll|la|cat|less|more|head|tail|wc|tree|stat|file|nl|pwd|cd|echo|printf|du|df|realpath|readlink|basename|dirname|"
    r"env|export|which|sed|awk|git)\b")


def view():
    spec = importlib.util.spec_from_file_location("action_transfer_provenance", Path(__file__).resolve().parent / "sft_record_provenance.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


VIEW = view()
GUARD = Path(__file__).resolve().parent / "legoflow_proxy_guard.py"


def is_preamble(text: str) -> bool:
    """The proxy guard's rule: a short announcement of the next step is not a final answer."""
    spec = importlib.util.spec_from_file_location("action_transfer_guard", GUARD)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.is_preamble(text)


def repository_of(task: str) -> str:
    return task.rsplit("-", 1)[0]
INSPECT_TOOLS = {"read", "view", "open", "cat", "notebookread", "list", "ls"}
SEARCH_TOOLS = {"grep", "glob", "find", "search", "websearch", "webfetch", "listcodeusages", "listcodenodes"}


def action_family(call: dict) -> str:
    """What a tool call does: inspect, search, edit, test or other."""
    name = str(call.get("name") or "").lower()
    if name in INSPECT_TOOLS:
        return "inspect"
    if name in SEARCH_TOOLS:
        return "search"
    command = str((call.get("parameters") or {}).get("command") or "").strip()
    if name in VIEW.SHELL_TOOL_NAMES:
        if VIEW.call_writes_file(name, call.get("parameters") or {}):
            return "edit"
        if TEST_RUNNERS.search(command):
            return "test"
        if SEARCH.search(command):
            return "search"
        if INSPECT.search(command):
            return "inspect"
        return "other"
    return "edit" if VIEW.call_writes_file(name, call.get("parameters") or {}) else "other"


def action_sequence(messages: list[dict]) -> list[str]:
    """start, one family per tool call in order, and finish only where the agent gave a final answer."""
    sequence = ["start"]
    answers = [message for message in messages if message.get("role") == "assistant"]
    for index, message in enumerate(answers):
        calls = VIEW.parse_tool_calls(message.get("content") or "")
        sequence += [action_family(call) for call in calls]
        last = index == len(answers) - 1
        if last and not calls and not is_preamble((message.get("content") or "").split("</think>")[-1].strip()):
            sequence.append("finish")
    return sequence


def fit(sequences: list[list[str]]) -> dict:
    """Adjacent-pair counts of a mix, to score another trajectory with."""
    counts, out_of = collections.Counter(), collections.Counter()
    for sequence in sequences:
        for previous, following in zip(sequence, sequence[1:]):
            counts[(previous, following)] += 1
            out_of[previous] += 1
    return {"counts": counts, "out_of": out_of, "families": list(FAMILIES), "sequences": len(sequences)}


def probability(model: dict, previous: str, following: str) -> float:
    """With one count for every pair, so that nothing a held-out trajectory does is impossible."""
    return (model["counts"][(previous, following)] + 1) / (model["out_of"][previous] + len(model["families"]))


def log_loss(model: dict, sequence: list[str]) -> float:
    pairs = list(zip(sequence, sequence[1:]))
    return -sum(math.log(probability(model, previous, following)) for previous, following in pairs) / len(pairs)


def _held(held_out: list) -> list[dict]:
    return [{"repo": None, "sequence": item} for item in held_out] if held_out and not isinstance(held_out[0], dict) else held_out


def mean_log_loss(model: dict, held_out: list) -> float | None:
    """Per repository first, then across repositories: one repository cannot dominate by having more records."""
    by_repo: dict[str, list[float]] = collections.defaultdict(list)
    for item in _held(held_out):
        by_repo[str(item.get("repo"))].append(log_loss(model, item["sequence"]))
    return sum(sum(values) / len(values) for values in by_repo.values()) / len(by_repo) if by_repo else None


def contrast(candidate: list, control: list, held_out: list) -> dict:
    """Log loss of the held-out trajectories under each mix's model; positive difference favours the candidate."""
    items = _held(held_out)
    candidate_loss, control_loss = mean_log_loss(fit(candidate), items), mean_log_loss(fit(control), items)
    return {"candidate": candidate_loss, "control": control_loss, "difference": control_loss - candidate_loss, "sequences": len(items)}


def main() -> int:
    parser = argparse.ArgumentParser(description="Score data mixes by how well each predicts a held-out trajectory's action order.")
    parser.add_argument("--lf", required=True, nargs="+", type=Path, help="converted LF files (artifacts/sft_data/<job>/lf.json)")
    parser.add_argument("--tokenizer", default="Qwen/Qwen3.5-35B-A3B-Base")
    parser.add_argument("--cutoff-len", type=int, default=131072)
    parser.add_argument("--tasks-dir", type=Path, help="the task pool, for the integrity checks of the records")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    tokenizer = VIEW.load_tokenizer(args.tokenizer)
    rows, rejected = [], 0
    for path in args.lf:
        records = json.loads(path.read_text())
        sft_root = path.resolve().parent.parent
        job_dir = sft_root.parent / "jobs" / path.resolve().parent.name        # the job whose trials were converted
        table = VIEW.admission_table(tokenizer, records, cutoff_len=args.cutoff_len,
                                     job_dir=job_dir if sft_root.name == "sft_data" and job_dir.is_dir() else None, tasks_dir=args.tasks_dir)
        for record, verdict in zip(records, table):
            messages = record.get("messages") or []
            rejected += verdict["action"] == "reject"
            if verdict["action"] == "reject" or not VIEW.split_sharegpt(messages):
                continue
            rows.append({"repo": repository_of(str(record.get("_instance_id"))), "task": record.get("_instance_id"),
                         "scaffold": (record.get("_score") or {}).get("scaffold"),
                         "full": action_sequence(messages),
                         "head": action_sequence(VIEW.kept_messages(tokenizer, messages, args.cutoff_len)),
                         "tail": action_sequence(VIEW.tail_window(tokenizer, messages, args.cutoff_len)[0])})
    out = {"records": len(rows), "rejected": rejected, "cutoff_len": args.cutoff_len, "leave_one_repository_out": {}}
    totals = collections.defaultdict(list)
    for held in rows:
        rest = [row for row in rows if row["repo"] != held["repo"]]
        if not rest:
            continue
        target = [{"repo": held["repo"], "sequence": held["full"]}]       # the whole held-out trajectory is what must be predicted
        scored = {name: mean_log_loss(fit([row[name] for row in rest]), target) for name in ("full", "head", "tail")}
        out["leave_one_repository_out"][held["repo"]] = scored
        for name, value in scored.items():
            totals[name].append(value)
    out["mean"] = {name: sum(values) / len(values) for name, values in totals.items()}
    out["tail_mix_better_repositories"] = sum(1 for scored in out["leave_one_repository_out"].values() if scored["tail"] < scored["head"])
    print(json.dumps({key: out[key] for key in ("records", "rejected", "mean", "tail_mix_better_repositories")}, indent=1))
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(out, indent=1) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
