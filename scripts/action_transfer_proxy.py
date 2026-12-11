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

Each repository is left out once, whatever its number of records, every mix is judged on the
whole trajectory of the held-out repository, and each is also scored
with a control that ignores order (how often each kind of action occurs in the mix): an advantage
of action order has to show beyond that. The `tail` mix is the record the admission let through
(lf.admitted.json beside an LF file, with the admission's own verdicts from admission.json), and
only when that file derives from the record beside it. Where no admission has run there is no tail
mix to score; such records, and the ones a table built here rejects, are counted and left out.

    python3 scripts/action_transfer_proxy.py --lf <lf.json> [<lf.json> ...] --cutoff-len 131072
"""

from __future__ import annotations

import argparse
import collections
import hashlib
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


def load(name: str):
    """A module beside this script: the Trainer's view of a record, or the checks on what a fix is made of."""
    spec = importlib.util.spec_from_file_location(f"action_transfer_{name}", Path(__file__).resolve().parent / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


VIEW = load("lf_supervised_view")                # what the Trainer keeps of a record
PROVENANCE = load("sft_record_provenance")      # how a record's tool calls are read and told apart
GUARD = Path(__file__).resolve().parent / "legoflow_proxy_guard.py"


def is_preamble(text: str) -> bool:
    """The proxy guard's rule: a short announcement of the next step is not a final answer."""
    spec = importlib.util.spec_from_file_location("action_transfer_guard", GUARD)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.is_preamble(text)


def repository_of(task: str) -> str:
    return task.rsplit("-", 1)[0]


def digest(text: str) -> str:
    """The admission's own hash of a record's messages (scripts/lf_supervised_view.py)."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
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
    if name in PROVENANCE.SHELL_TOOL_NAMES:
        if PROVENANCE.call_writes_file(name, call.get("parameters") or {}):
            return "edit"
        if TEST_RUNNERS.search(command):
            return "test"
        if SEARCH.search(command):
            return "search"
        if INSPECT.search(command):
            return "inspect"
        return "other"
    return "edit" if PROVENANCE.call_writes_file(name, call.get("parameters") or {}) else "other"


def action_sequence(messages: list[dict]) -> list[str]:
    """start, one family per tool call in order, and finish only where the agent gave a final answer."""
    sequence = ["start"]
    answers = [message for message in messages if message.get("role") == "assistant"]
    for index, message in enumerate(answers):
        calls = PROVENANCE.parse_tool_calls(message.get("content") or "")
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


def fit_unigram(sequences: list[list[str]]) -> dict:
    """How often each family occurs in a mix, whatever came before it: the control that ignores order."""
    counts = collections.Counter(action for sequence in sequences for action in sequence)
    return {"counts": counts, "total": sum(counts.values()), "families": list(FAMILIES)}


def unigram_log_loss(model: dict, sequence: list[str]) -> float:
    return -sum(math.log((model["counts"][following] + 1) / (model["total"] + len(model["families"]))) for following in sequence[1:]) / (len(sequence) - 1)


def mean_log_loss(model: dict, held_out: list, loss=log_loss) -> float | None:
    """Per repository first, then across repositories: one repository cannot dominate by having more records."""
    by_repo: dict[str, list[float]] = collections.defaultdict(list)
    for item in _held(held_out):
        by_repo[str(item.get("repo"))].append(loss(model, item["sequence"]))
    return sum(sum(values) / len(values) for values in by_repo.values()) / len(by_repo) if by_repo else None


def contrast(candidate: list, control: list, held_out: list) -> dict:
    """Log loss of the held-out trajectories under each mix's model; positive difference favours the candidate."""
    items = _held(held_out)
    candidate_loss, control_loss = mean_log_loss(fit(candidate), items), mean_log_loss(fit(control), items)
    return {"candidate": candidate_loss, "control": control_loss, "difference": control_loss - candidate_loss, "sequences": len(items)}


def leave_one_repository_out(rows: list[dict], mixes: tuple[str, ...] = ("full", "head", "tail")) -> dict:
    """Each repository in turn is predicted from the other repositories' records, for every mix: with the model
    over pairs of actions and with the control that ignores their order. Every mix is judged on the same
    thing, the whole trajectory of the held-out repository: a mix judged on a target of its own kind would
    only be compared with itself."""
    by_repo: dict[str, list[dict]] = collections.defaultdict(list)
    for row in rows:
        by_repo[str(row["repo"])].append(row)
    per_repository = {}
    for repo, held in sorted(by_repo.items()):
        rest = [row for other, group in by_repo.items() if other != repo for row in group]
        if rest:
            whole = [{"repo": repo, "sequence": row["full"]} for row in held]       # the same target for every mix
            per_repository[repo] = {name: {
                "bigram": mean_log_loss(fit([row[name] for row in rest]), whole), "unigram": mean_log_loss(fit_unigram([row[name] for row in rest]), whole, loss=unigram_log_loss)}
                for name in mixes}
    out = {"per_repository": per_repository, "mean": {}, "tail_mix_better_repositories": {}}
    for name in mixes:
        out["mean"][name] = {model: sum(repo[name][model] for repo in per_repository.values()) / len(per_repository) for model in ("bigram", "unigram")}
    for model in ("bigram", "unigram"):
        out["tail_mix_better_repositories"][model] = sum(1 for repo in per_repository.values() if repo["tail"][model] < repo["head"][model])
    return out


def admitted_records(path: Path) -> dict[tuple[str, str], dict]:
    """The records the admission let through for an LF file (lf.admitted.json beside it), by task and scaffold.

    Each is checked against the record it was made from: one repaired by the tail window carries the hash of
    its parent's messages (for one converted again, the hash of the record that was converted again), one
    used as it is has the same messages. A sidecar that matches neither is not used.
    """
    sidecar = path.parent / "lf.admitted.json"            # what admit_sft_records.py writes beside a job's lf.json
    try:
        originals = {(str(record.get("_instance_id")), str(record.get("_agent_type"))): record for record in json.loads(path.read_text())}
        admitted = json.loads(sidecar.read_text()) if sidecar.is_file() else []
    except (OSError, ValueError, AttributeError):
        return {}
    matched = {}
    for record in admitted:
        if not isinstance(record, dict):
            continue
        key = (str(record.get("_instance_id")), str(record.get("_agent_type")))
        original, repair = originals.get(key), record.get("_admission") or {}
        if original is None:
            continue
        parent = digest(json.dumps(original.get("messages"), sort_keys=True))
        if repair and repair.get("parent_sha256") != parent and not (repair.get("reconverted") and repair.get("original_sha256") == parent):
            continue                                    # repaired from this record, or converted again from this record and then repaired
        if not repair and record.get("messages") != original.get("messages"):
            continue
        matched[key] = record
    return matched


def admission_rows(path: Path) -> dict[tuple[str, str], dict]:
    """What admit_sft_records.py decided for each record of an LF file (admission.json beside it), by task and scaffold."""
    sidecar = path.parent / "admission.json"
    try:
        rows = (json.loads(sidecar.read_text()).get("records") or []) if sidecar.is_file() else []
    except (OSError, ValueError, AttributeError):
        return {}
    return {(str(row.get("instance")), str(row.get("agent_type"))): row for row in rows if isinstance(row, dict)}


def representations(record: dict, admitted: dict | None, tokenizer, cutoff_len: int) -> dict:
    """full: the record as it is; head: what the Trainer keeps of it; tail: the record the admission let through."""
    messages = record.get("messages") or []
    return {"full": action_sequence(messages), "head": action_sequence(VIEW.kept_messages(tokenizer, messages, cutoff_len)),
            "tail": action_sequence(admitted["messages"])}


def main() -> int:
    parser = argparse.ArgumentParser(description="Score data mixes by how well each predicts a held-out trajectory's action order.")
    parser.add_argument("--lf", required=True, nargs="+", type=Path, help="converted LF files (artifacts/sft_data/<job>/lf.json)")
    parser.add_argument("--tokenizer", default="Qwen/Qwen3.5-35B-A3B-Base")
    parser.add_argument("--cutoff-len", type=int, default=131072)
    parser.add_argument("--tasks-dir", type=Path, help="the task pool, for the integrity checks of the records")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    tokenizer = VIEW.load_tokenizer(args.tokenizer)
    rows, rejected, unadmitted, inputs = [], 0, 0, []
    for path in args.lf:
        records = json.loads(path.read_text())
        inputs.append({"lf": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()[:16]})
        sft_root = path.resolve().parent.parent
        job_dir = sft_root.parent / "jobs" / path.resolve().parent.name        # the job whose trials were converted
        decided, admitted = admission_rows(path), admitted_records(path)

        def key(record: dict) -> tuple[str, str]:
            return str(record.get("_instance_id")), str(record.get("_agent_type"))

        if all(key(record) in decided for record in records):
            table = [decided[key(record)] for record in records]        # the admission's own verdicts, as it wrote them
        else:
            table = VIEW.admission_table(tokenizer, records, cutoff_len=args.cutoff_len,
                                         job_dir=job_dir if sft_root.name == "sft_data" and job_dir.is_dir() else None, tasks_dir=args.tasks_dir)
        for record, verdict in zip(records, table):
            messages = record.get("messages") or []
            rejected += verdict["action"] == "reject"
            if verdict["action"] == "reject" or not VIEW.split_sharegpt(messages):
                continue
            task, scaffold = key(record)
            if (task, scaffold) not in admitted:         # no record the admission let through that derives from this one
                unadmitted += 1
                continue
            rows.append({"repo": repository_of(task), "task": task, "scaffold": (record.get("_score") or {}).get("scaffold"),
                         **representations(record, admitted[(task, scaffold)], tokenizer, args.cutoff_len)})
    out = {"records": len(rows), "rejected": rejected, "without_admitted_record": unadmitted, "cutoff_len": args.cutoff_len, "inputs": inputs,
           **leave_one_repository_out(rows)}
    print(json.dumps({key: out[key] for key in ("records", "rejected", "without_admitted_record", "mean", "tail_mix_better_repositories")}, indent=1))
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(out, indent=1) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
