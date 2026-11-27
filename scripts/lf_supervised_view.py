#!/usr/bin/env python3
"""What the Trainer keeps of an SFT record: the part of a solved trajectory the student would see.

LLaMA-Factory encodes a conversation turn by turn from its first turn and stops at
cutoff_len, so a record longer than that loses its ending. In an agent trajectory the ending
is the repair: a 500k-token conversation under a 131,072 cutoff trains on the search and
never on the fix, while its verifier reward still says the task was solved.

This is a port of that preprocessing for text-only sharegpt records under the qwen3_5
template (blocks/trainer/repos/LLaMA-Factory: data/converter.py SharegptDatasetConverter,
data/template.py ReasoningTemplate.encode_multiturn, data/processor/supervised.py
_encode_data_example, data/processor/processor_utils.py infer_seqlen), instrumented to say
per answer how much of it is supervised and which file-editing tool calls survive.

    python3 scripts/lf_supervised_view.py --lf blocks/tracer/artifacts/sft_data/<job>/lf.json \
        --train-yaml blocks/trainer/artifacts/training_config/<run>.yaml --out survival.json

The tokenizer is the Trainer's (Qwen/Qwen3.5-35B-A3B-Base by default); run it where
transformers is installed (the tracer's legoflow-trace-crafter uv env).
"""

from __future__ import annotations

import argparse
import ast
import collections
import hashlib
import json
import os
import re
import sys
from pathlib import Path

IGNORE_INDEX = -100
# The qwen3_5 template's slots (data/template.py, register_template(name="qwen3_5")).
SYSTEM_SLOT = "<|im_start|>system\n{content}<|im_end|>\n"
USER_SLOT = "<|im_start|>user\n{content}<|im_end|>\n<|im_start|>assistant\n"
ASSISTANT_SLOT = "{content}<|im_end|>\n"
THOUGHT_WORDS = ("<think>\n", "\n</think>\n\n")
# Tool names that write a file whenever they are called, and multi-editor tools with the
# commands that do (LegoFlow-Trace-Crafter rule_score.py: _PURE_EDIT_TOOL_NAMES and others).
PURE_EDIT_TOOLS = frozenset({"edit", "write", "multiedit", "notebookedit", "patch"})
MULTI_EDITOR_TOOLS = frozenset({"file_editor", "str_replace_editor"})
EDITOR_WRITE_COMMANDS = frozenset({"str_replace", "create", "insert"})
SHELL_TOOL_NAMES = frozenset({"bash", "terminal", "execute_bash"})
# Shell commands that write a file (rule_score.py: _CAT_WRITE_RE ... _SED_INPLACE_RE).
SHELL_WRITE_PATTERNS = (
    re.compile(r"\bcat\s+(?:>>?)\s*([^\s|&;<>]+)"),
    re.compile(r"\bcat\s+(?!>>?)(?:[^|&;\n]*?)(?<![0-9&])>>?\s*([^\s|&;<>]+)"),
    re.compile(r"\b(?:echo|printf)\b(?:[^|&;\n]*?)(?<![0-9&])>>?\s*([^\s|&;<>]+)"),
    re.compile(r"\btee\s+(?:-[a-zA-Z]+\s+)*([^\s|&;<>]+)"),
    re.compile(r"(?:^|[\n;&|]\s*)patch\s+(?:-\S+\s+)*([^\s|&;<>]+)"),
)
SED_IN_PLACE = re.compile(r"\b(?:g?sed|perl)\s+(?:-\S+\s+)*-[A-Za-z]*i[A-Za-z]*(?:\.[\w.]+)?(?=\s|$)")
# What the scaffold answers a call it refused to run with. The converter leaves such calls out of a record.
REFUSED_CALL_RESULT = ("<tool_use_error>", "The arguments provided to the tool are invalid")
TOOL_CALL = re.compile(r"<tool_call>\s*<function=(?P<name>[^>\s]+)>(?P<body>.*?)</function>\s*</tool_call>", re.DOTALL)
PARAMETER = re.compile(r"<parameter=(?P<name>[^>]+)>\n?(?P<value>.*?)\n?</parameter>", re.DOTALL)
TOOL_RESPONSE = re.compile(r"<tool_response>\n(?P<output>.*?)\n</tool_response>", re.DOTALL)


def infer_seqlen(source_len: int, target_len: int, cutoff_len: int) -> tuple[int, int]:
    """How much of a prompt and its answer fit in what is left (LLaMA-Factory's allocator)."""
    if target_len * 2 < cutoff_len:        # truncate source
        max_target_len = cutoff_len
    elif source_len * 2 < cutoff_len:      # truncate target
        max_target_len = cutoff_len - source_len
    else:                                  # truncate both
        max_target_len = int(cutoff_len * (target_len / (source_len + target_len)))
    new_target_len = min(max_target_len, target_len)
    max_source_len = max(cutoff_len - new_target_len, 0)
    return min(max_source_len, source_len), new_target_len


def split_sharegpt(messages: list[dict]) -> tuple[str, list[dict], list[dict]] | None:
    """(system, prompt messages, [last answer]) the way the Trainer splits a record; None for one it drops."""
    messages = list(messages)
    system = ""
    if messages and messages[0].get("role") == "system":
        system, messages = messages[0].get("content") or "", messages[1:]
    roles = [m.get("role") for m in messages]
    if len(messages) % 2 != 0 or roles[::2] != ["user"] * len(roles[::2]) or roles[1::2] != ["assistant"] * len(roles[1::2]):
        return None
    return system, messages[:-1], messages[-1:]


def encode_turns(tokenizer, prompt: list[dict], response: list[dict], system: str) -> list[tuple[list[int], list[int]]]:
    """One (prompt ids, answer ids) pair per turn, in the qwen3_5 format."""
    messages = list(prompt) + list(response)
    encode = lambda text: tokenizer.encode(text, add_special_tokens=False) if text else []  # noqa: E731
    encoded = []
    for index, message in enumerate(messages):
        elements = []
        if index == 0 and system:
            elements.append(SYSTEM_SLOT.format(content=system))
        if message.get("role") == "user":
            elements.append(USER_SLOT.format(content=message.get("content") or ""))
        elif message.get("role") == "assistant":
            elements.append(ASSISTANT_SLOT.format(content=message.get("content") or ""))
        else:
            raise ValueError(f"unexpected role {message.get('role')!r} at message {index}")
        ids: list[int] = []
        for element in elements:
            ids += encode(element)
        encoded.append(ids)
    for index in range(0, len(messages), 2):      # an answer without a thought gets an empty one in front
        content = messages[index + 1].get("content") or ""
        if THOUGHT_WORDS[0].strip() not in content and THOUGHT_WORDS[1].strip() not in content:
            encoded[index + 1] = encode(THOUGHT_WORDS[0] + THOUGHT_WORDS[1]) + encoded[index + 1]
    return [(encoded[index], encoded[index + 1]) for index in range(0, len(messages), 2)]


def cut_turns(pairs: list[tuple[list[int], list[int]]], cutoff_len: int):
    """The Trainer's loop over turns: kept from the start until the cutoff, then dropped."""
    input_ids: list[int] = []
    labels: list[int] = []
    turns = []
    total = 0
    for source_ids, target_ids in pairs:
        turn = {"source_len": len(source_ids), "target_len": len(target_ids), "kept_source": 0, "kept_target": 0}
        turns.append(turn)
        if total >= cutoff_len:
            continue
        source_len, target_len = infer_seqlen(len(source_ids), len(target_ids), cutoff_len - total)
        source_ids, target_ids = source_ids[:source_len], target_ids[:target_len]
        total += source_len + target_len
        turn.update(kept_source=source_len, kept_target=target_len)
        input_ids += source_ids + target_ids
        labels += [IGNORE_INDEX] * source_len + list(target_ids)
    return input_ids, labels, turns


def parse_tool_calls(text: str) -> list[dict]:
    """Every <tool_call> block in an answer's text, with its span and whether it rewrites a file."""
    calls = []
    for match in TOOL_CALL.finditer(text):
        name = match.group("name")
        parameters = {p.group("name"): p.group("value") for p in PARAMETER.finditer(match.group("body"))}
        calls.append({"name": name, "parameters": parameters, "start": match.start(), "end": match.end(),
                      "writes": call_writes_file(name, parameters)})
    return calls


def call_writes_file(name: str, parameters: dict) -> bool:
    lowered = name.lower()
    if lowered in PURE_EDIT_TOOLS:
        return True
    if lowered in MULTI_EDITOR_TOOLS:
        return str(parameters.get("command") or "").strip().lower() in EDITOR_WRITE_COMMANDS
    if lowered in SHELL_TOOL_NAMES:
        return shell_writes_file(str(parameters.get("command") or ""))
    return False


# Applying a patch file changes files, but the content in it was written somewhere else.
PATCH_APPLICATION = re.compile(r"\bgit\s+apply\b|(?:^|[\n;&|]\s*)patch\s+-")


def shell_writes_file(command: str) -> bool:
    """A shell command that rewrites a file: cat/echo/printf/tee/patch into a path, sed or perl in place, a patch applied."""
    if SED_IN_PLACE.search(command) or PATCH_APPLICATION.search(command):
        return True
    for pattern in SHELL_WRITE_PATTERNS:
        for path in pattern.findall(command):
            path = path.strip("'\"")
            if path and not path.startswith("/dev/") and not path.startswith("&") and not path.isdigit():
                return True
    return False


def authors_content(call: dict) -> bool:
    """The agent wrote file content of its own: an edit tool, or a shell command that writes. Applying a patch file does not."""
    name = str(call.get("name") or "").lower()
    if name in PURE_EDIT_TOOLS:
        return True
    if name in MULTI_EDITOR_TOOLS:
        return str((call.get("parameters") or {}).get("command") or "").strip().lower() in EDITOR_WRITE_COMMANDS
    if name in SHELL_TOOL_NAMES:
        return shell_writes_file(PATCH_APPLICATION.sub("", str((call.get("parameters") or {}).get("command") or "")))
    return False


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def collapse_repeated_tool_outputs(messages: list[dict], min_chars: int = 200) -> tuple[list[dict], int]:
    """Replace a repeated tool output by a reference to its first occurrence.

    Agents re-read the same files and re-run the same commands; the second and later
    byte-identical outputs of at least min_chars carry nothing new, and in a long
    trajectory they are what pushes the repair past the cutoff. Everything else is kept.
    """
    first_at: dict[str, int] = {}
    repaired, collapsed = [], 0
    for index, message in enumerate(messages):
        content = message.get("content")
        if message.get("role") != "user" or not isinstance(content, str) or "<tool_response>" not in content:
            repaired.append(message)
            continue

        def replace(match: re.Match) -> str:
            nonlocal collapsed
            output = match.group("output")
            if len(output.strip()) < min_chars:
                return match.group(0)
            key = digest(output)
            if key not in first_at:
                first_at[key] = index
                return match.group(0)
            collapsed += 1
            return (f"<tool_response>\n[repeated tool output: identical to the tool response in message {first_at[key]}, "
                    f"sha256 {key}; left out here so that the repair below stays within the training cutoff]\n</tool_response>")

        repaired.append({**message, "content": TOOL_RESPONSE.sub(replace, content)})
    return repaired, collapsed


def supervised_view(tokenizer, messages: list[dict], cutoff_len: int) -> dict:
    """What the Trainer would train on, and per answer how much of it and of its edits that is."""
    split = split_sharegpt(messages)
    if split is None:
        return {"valid": False, "reason": "the Trainer drops this record (its turns do not alternate user/assistant, or it does not end with an answer)"}
    system, prompt, response = split
    pairs = encode_turns(tokenizer, prompt, response, system)
    input_ids, labels, turns = cut_turns(pairs, cutoff_len)
    has_system = bool(messages and messages[0].get("role") == "system")
    answers = []
    position = 0
    for index, turn in enumerate(turns):
        position += turn["kept_source"]
        message = messages[(1 if has_system else 0) + 2 * index + 1]
        content = message.get("content") or ""
        thoughtless = THOUGHT_WORDS[0].strip() not in content and THOUGHT_WORDS[1].strip() not in content
        prepend = len(tokenizer.encode(THOUGHT_WORDS[0] + THOUGHT_WORDS[1], add_special_tokens=False)) if thoughtless else 0
        calls = parse_tool_calls(content)
        offsets = None
        if calls or turn["kept_target"] > prepend:
            offsets = tokenizer(ASSISTANT_SLOT.format(content=content), add_special_tokens=False, return_offsets_mapping=True)["offset_mapping"]
        until = 0
        if turn["kept_target"] > prepend:
            until = min(offsets[turn["kept_target"] - 1 - prepend][1], len(content))
        answers.append({
            "index": 2 * index + 1,                 # the answer's turn, counted from the first user message
            "content_chars": len(content),
            "start_token": position + prepend,      # where the answer's own text begins in the kept sequence
            "supervised_chars": until,
            "supervised_until": until,
            # `token`: where in the whole conversation the call begins
            "calls": [{**call, "token": position + prepend + next(i for i, (start, _) in enumerate(offsets) if start >= call["start"]),
                       "survives": call["end"] <= until} for call in calls],
        })
        position += turn["kept_target"]
    edits = [call for answer in answers for call in answer["calls"] if call["writes"]]
    return {
        "valid": True,
        "total_tokens": sum(len(source) + len(target) for source, target in pairs),
        "kept_tokens": len(input_ids),
        "answers": answers,
        "pairs": pairs,
        "input_ids": input_ids,
        "labels": labels,
        "edits": edits,
    }


def strips(tokenizer, messages: list[dict], cutoff_len: int) -> list[dict]:
    """For one record: where its edits sit, as the record is and after the tail window.

    One entry per file-editing call, with the token it begins at and whether the Trainer supervises
    it. `token` counts from the start of the conversation the entry describes: the whole record for
    `before`, the window for `after`. Edits are numbered in the order the record makes them and keep
    their numbers in the window, so the early ones a window drops can be told from the late ones.
    """
    full = supervised_view(tokenizer, messages, cutoff_len=10 ** 9)       # the record uncut: where its edits sit
    if not full["valid"]:
        return []
    cut = supervised_view(tokenizer, messages, cutoff_len)                # what the Trainer makes of it
    repaired, dropped = tail_window(tokenizer, messages, cutoff_len)
    after = supervised_view(tokenizer, repaired, cutoff_len) if dropped else cut
    lost = len(full["edits"]) - len(after["edits"])
    return [{"cutoff": cutoff_len, "total_tokens": full["total_tokens"], "kept_tokens": cut["kept_tokens"],
             "dropped_pairs": dropped, "window_tokens": after["total_tokens"],
             "before": [{"edit": number, "token": call["token"], "survives": cut["edits"][number]["survives"]}
                        for number, call in enumerate(full["edits"])],
             "after": [{"edit": lost + number, "token": call["token"], "survives": call["survives"]}
                       for number, call in enumerate(after["edits"])]}]


def survival_score(edits: list[dict]) -> float | None:
    """Half for the last edit surviving, half for the share of edits that do; None when there is nothing to judge."""
    surviving = [edit for edit in edits if edit["survives"]]
    if not edits:
        return None
    return 0.5 * float(edits[-1]["survives"]) + 0.5 * len(surviving) / len(edits)


def decision(score: float | None, *, build_on: float = 0.8, regenerate: float = 0.5) -> str:
    if score is None:
        return "unknown"
    if score >= build_on:
        return "build_on"
    return "use" if score >= regenerate else "regenerate"


def record_view(tokenizer, record: dict, cutoff_len: int) -> dict:
    """The survival of one SFT record, without the token lists."""
    view = supervised_view(tokenizer, record.get("messages") or [], cutoff_len)
    if not view["valid"]:
        return {"instance": record.get("_instance_id"), "valid": False, "reason": view["reason"]}
    answers = view["answers"]
    supervised_answers = [a for a in answers if a["supervised_chars"] > 0]
    return {
        "instance": record.get("_instance_id"),
        "valid": True,
        "total_tokens": view["total_tokens"],
        "kept_tokens": view["kept_tokens"],
        "kept_share": round(view["kept_tokens"] / view["total_tokens"], 4) if view["total_tokens"] else None,
        "answers": len(answers),
        "answers_supervised": len(supervised_answers),
        "supervised_tokens": sum(a["supervised_chars"] for a in answers),
        "edits": len(view["edits"]),
        "edits_supervised": sum(1 for edit in view["edits"] if edit["survives"]),
        "last_edit_supervised": view["edits"][-1]["survives"] if view["edits"] else None,
        "score": None if survival_score(view["edits"]) is None else round(survival_score(view["edits"]), 4),
        "decision": decision(survival_score(view["edits"])),
    }


# A final patch that changes nothing: the task passes untouched, so the trajectory teaches no repair.
def empty_patch(diff_text: str) -> bool:
    return not (diff_text or "").strip()


# Shell commands through which an agent can take the fix out of the repository's own history
# instead of writing it: a patch between two revisions written to a file, a patch applied, a
# revision's file restored.
HISTORY_SIGNALS = (
    ("history_patch", re.compile(r"\bgit\s+(?:diff|show)\b[^|;&>\n]*?[0-9a-f]{7,40}[^|;&>\n]*>{1,2}\s*[^\s&|;<>]+")),
    ("history_apply", re.compile(r"\bgit\s+apply\b")),
    ("history_checkout", re.compile(r"\bgit\s+(?:checkout|restore)\b[^|;&>\n]*?[0-9a-f]{7,40}")),
)


def leak_signals(calls: list[dict]) -> list[str]:
    """Names of the ways a trajectory's shell commands mine the repository's history."""
    commands = [str(call.get("parameters", {}).get("command") or "") for call in calls
                if str(call.get("name") or "").lower() in SHELL_TOOL_NAMES]
    return [name for name, pattern in HISTORY_SIGNALS if any(pattern.search(command) for command in commands)]


def added_lines(patch: str) -> list[str]:
    return [line[1:].strip() for line in (patch or "").splitlines() if line.startswith("+") and not line.startswith("+++") and line[1:].strip()]


def reference_lines(patch: str) -> list[str]:
    return added_lines(patch)


def patch_overlap(final_patch: str, reference_patch: str) -> float | None:
    """Share of the reference solution's added lines that the agent's final patch also adds; None when it adds nothing."""
    added = set(added_lines(final_patch))
    if not added:
        return None
    reference = set(reference_lines(reference_patch))
    return len(reference & added) / len(reference) if reference else None


def integrity(calls: list[dict], final_patch: str, reference_patch: str, *, overlap: float = 0.9) -> list[str]:
    """Why a solved record cannot be trusted as a demonstration of a repair; empty when nothing is wrong.

    noop_solve       the task passed with no file changed: nothing was repaired to learn from
    patch_missing    files were edited but the final patch is empty: what changed cannot be checked
    leaked_solution  the fix was taken, not written: a patch between two revisions of the
                     repository was written to a file and applied, or the final patch reproduces
                     the reference solution while the trajectory contains no file-writing action.
                     Matching the reference is not a leak by itself: a task whose tests pin the
                     implementation gets the same code from every model that writes it.
    """
    problems = []
    written = any(call.get("writes") for call in calls)
    if final_patch is not None and empty_patch(final_patch):      # None: the trial's final patch was never captured
        problems.append("patch_missing" if written else "noop_solve")
    signals = set(leak_signals(calls))
    mined_and_applied = bool(signals & {"history_patch", "history_checkout"}) and "history_apply" in signals
    matches_reference = final_patch is not None and bool(added_lines(final_patch)) \
        and (patch_overlap(final_patch, reference_patch) or 0) >= overlap
    if mined_and_applied or (matches_reference and not any(authors_content(call) for call in calls)):
        problems.append("leaked_solution")
    return problems


def transcript_calls(trial: Path) -> list[dict]:
    """The tool calls of a Claude Code trial, read from its transcript (agent/claude-code.txt)."""
    path = Path(trial) / "agent" / "claude-code.txt"
    calls: list[dict] = []
    if not path.is_file():                         # another scaffold: Harbor's own record of the steps
        return neutral_trajectory_calls(Path(trial) / "agent" / "trajectory.json")
    failed: set[str] = set()
    with path.open(errors="replace") as handle:
        for line in handle:
            if '"tool_use' not in line:
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue
            content = event.get("message").get("content") if isinstance(event, dict) and isinstance(event.get("message"), dict) else None
            for block in content if isinstance(content, list) else []:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "tool_use":
                    parameters = block.get("input") if isinstance(block.get("input"), dict) else {}
                    calls.append({"id": block.get("id"), "name": block.get("name"), "parameters": parameters, "failed": False,
                                  "writes": call_writes_file(block.get("name") or "", parameters)})
                elif block.get("type") == "tool_result":       # what the scaffold made of a call: an error, or not
                    result = block.get("content")
                    text = result if isinstance(result, str) else " ".join(str(part.get("text", "")) for part in (result or []) if isinstance(part, dict))
                    # refused by the scaffold (never ran). A command that ran and failed is an ordinary observation.
                    call_id = block.get("tool_use_id") or block.get("tool_call_id")
                    if call_id and text.lstrip().startswith(REFUSED_CALL_RESULT):      # an error that names no call marks nothing
                        failed.add(str(call_id))
    for call in calls:
        call["failed"] = str(call.get("id")) in failed
    return calls


def neutral_trajectory_calls(path: Path) -> list[dict]:
    """Tool calls from Harbor's scaffold-neutral trajectory file (agent/trajectory.json), when there is no transcript."""
    calls: list[dict] = []
    try:
        steps = (json.loads(path.read_text()) or {}).get("steps") or []
    except (OSError, ValueError, AttributeError):
        return calls
    for step in steps if isinstance(steps, list) else []:
        for call in (step.get("tool_calls") if isinstance(step, dict) and isinstance(step.get("tool_calls"), list) else []):
            if isinstance(call, dict):
                parameters = call.get("arguments") if isinstance(call.get("arguments"), dict) else {}
                calls.append({"name": call.get("function_name"), "parameters": parameters,
                              "writes": call_writes_file(call.get("function_name") or "", parameters)})
    return calls


def trial_integrity(trial: Path, reference_patch: str | None) -> dict:
    """Did this trial solve its task by repairing it? Judged from the trial's own files."""
    trial = Path(trial)
    result, patch = trial / "result.json", trial / "artifacts" / "predict_patch.diff"
    try:
        row = json.loads(result.read_text()) if result.is_file() else {}
    except (OSError, ValueError):
        row = {}
    reward = ((row.get("verifier_result") or {}).get("rewards") or {}).get("reward") if isinstance(row, dict) else None
    final_patch = patch.read_text(errors="replace") if patch.is_file() else None
    calls = transcript_calls(trial)
    overlap = patch_overlap(final_patch, reference_patch) if reference_patch is not None and final_patch is not None else None
    return {"task": row.get("task_name") if isinstance(row, dict) else None, "solved": reward == 1.0,
            "final_patch_bytes": None if final_patch is None else len(final_patch), "calls": len(calls),
            "writes": sum(1 for call in calls if call["writes"]),
            "reference_overlap": None if overlap is None else round(overlap, 4), "leak_signals": leak_signals(calls),
            "problems": integrity(calls, final_patch, reference_patch or "") if reward == 1.0 else []}


def kept_messages(tokenizer, messages: list[dict], cutoff_len: int) -> list[dict]:
    """The record as the Trainer keeps it: whole turns, then the answer cut where the cutoff falls, then nothing."""
    view = supervised_view(tokenizer, messages, cutoff_len)
    if not view["valid"]:
        return list(messages)
    has_system = messages[0].get("role") == "system"
    kept = list(messages[:1]) if has_system else []
    for index, answer in enumerate(view["answers"]):
        question = messages[(1 if has_system else 0) + 2 * index]
        if answer["supervised_chars"] <= 0 and index > 0:
            break
        kept.append(question)
        kept.append({**messages[answer["index"] + (1 if has_system else 0)], "content": messages[answer["index"] + (1 if has_system else 0)]["content"][:answer["supervised_chars"]]})
    return kept


def record_calls(record: dict) -> list[dict]:
    """The tool calls written in a record's answers."""
    return [call for message in record.get("messages") or [] if message.get("role") == "assistant"
            for call in parse_tool_calls(message.get("content") or "")]


def _canonical_call(call: dict) -> tuple:
    """A tool call as the scaffold accepted it and as a record writes it down, compared by what it says."""
    parameters = call.get("parameters") or {}
    return (str(call.get("name") or "").lower(), tuple(sorted((str(key), _canonical_value(value)) for key, value in parameters.items())))


def _canonical_value(value) -> str:
    """A parameter's value as text: whitespace collapsed; a list or mapping written out in one canonical way,
    since a transcript shows it as Python prints it and a record as JSON does."""
    text = str(value).strip()
    if text[:1] in "[{":
        try:
            return json.dumps(ast.literal_eval(text), sort_keys=True)
        except (ValueError, SyntaxError, TypeError):
            pass
    return re.sub(r"\s+", " ", text)


def fidelity(accepted: list[dict], recorded: list[dict]) -> dict:
    """Does the record reproduce the tool calls the scaffold accepted?

    Calls are compared as a multiset, by name and by parameters with their whitespace normalised.
    A file-writing call of the agent that is missing from the record is the serious case: the
    record is then not what the agent did. `incomplete` and `extra` are lesser mismatches.
    """
    expected = [call for call in accepted if not call.get("failed")]     # a call that failed is not expected in a record
    left, right = collections.Counter(map(_canonical_call, expected)), collections.Counter(map(_canonical_call, recorded))
    common = sum((left & right).values())
    total_left, total_right = sum(left.values()), sum(right.values())
    missing = list((left - right).elements())
    missing_writes = sum(1 for name, parameters in missing if call_writes_file(name, dict(parameters)))
    recall = round(common / total_left, 4) if total_left else None
    precision = round(common / total_right, 4) if total_right else None
    verdict = ("lost_edits" if missing_writes else "incomplete" if recall is not None and recall < 0.98
               else "extra" if precision is not None and precision < 0.98 else "exact")
    return {"recall": recall, "precision": precision, "missing": len(missing), "extra": sum((right - left).values()),
            "missing_writes": missing_writes, "failed_not_expected": len(accepted) - len(expected), "verdict": verdict}




def tail_window(tokenizer, messages: list[dict], cutoff_len: int) -> tuple[list[dict], int]:
    """Drop the earliest turns, after the task, until what is left fits; the repair is at the end.

    The first answer kept was written after an output that is now gone, so that output is
    appended to the task in front of it. Returns the record and how many answer+output pairs
    were dropped (0 when the record already fits).
    """
    split = split_sharegpt(messages)
    if split is None:
        return list(messages), 0
    system, prompt, response = split
    if sum(len(source) + len(target) for source, target in encode_turns(tokenizer, prompt, response, system)) <= cutoff_len:
        return list(messages), 0
    head = messages[:1] if messages[0].get("role") == "system" else []
    task, units, last = messages[len(head)], messages[len(head) + 1:-1], messages[-1]

    def fits(candidate: list[dict]) -> bool:
        system, prompt, response = split_sharegpt(candidate)
        return sum(len(source) + len(target) for source, target in encode_turns(tokenizer, prompt, response, system)) <= cutoff_len

    for kept in range(0, len(units), 2):              # `kept` is where the kept part of `units` starts: the largest window that fits
        opening = [{**task, "content": task["content"] + "\n\n" + units[kept - 1]["content"]}] if kept else [task]
        candidate = head + opening + units[kept:] + [last]
        if fits(candidate):
            return candidate, kept // 2
    return head + [task] + [last], len(units) // 2


def decide(tokenizer, messages: list[dict], cutoff_len: int) -> dict:
    """What to do with one solved record before it is merged: use it, repair how it is written, or ask for a new rollout."""
    view = supervised_view(tokenizer, messages, cutoff_len)
    if not view["valid"]:
        return {"action": "reject", "reason": view["reason"]}
    if view["kept_tokens"] == view["total_tokens"]:
        return {"action": "use", "reason": "every edit survives the Trainer's preprocessing", "score": survival_score(view["edits"]),
                "before": summarize(view)}
    repaired, dropped = tail_window(tokenizer, messages, cutoff_len)
    after = supervised_view(tokenizer, repaired, cutoff_len)
    if after["kept_tokens"] == after["total_tokens"]:
        return {"action": "repair", "repair": "tail_window", "reason": "the Trainer cut off the end of the record; its earliest turns are dropped so that the repair fits",
                "score": survival_score(view["edits"]), "repaired_score": survival_score(after["edits"]), "dropped": dropped,
                "before": summarize(view), "after": summarize(after)}
    return {"action": "regenerate", "reason": "even the last turns of the record do not fit the Trainer's cutoff",
            "score": survival_score(view["edits"]), "before": summarize(view)}


def summarize(view: dict) -> dict:
    answers = view["answers"]
    return {"total_tokens": view["total_tokens"], "kept_tokens": view["kept_tokens"], "answers": len(answers),
            "answers_supervised": sum(1 for a in answers if a["supervised_chars"] > 0), "edits": len(view["edits"]),
            "edits_supervised": sum(1 for edit in view["edits"] if edit["survives"])}


RULE_SCORE_KEYS = ("composite_score", "fec_score", "dpi_score", "scp_score", "tvr_score")


def admission_table(tokenizer, records: list[dict], cutoff_len: int, *, job_dir: Path | None = None,
                    tasks_dir: Path | None = None, overlap: float = 0.9) -> list[dict]:
    """One row per solved record: the existing rule score, what is wrong with it, and what to do with it."""
    solved_by_task: dict[str, list[Path]] = {}
    if job_dir is not None:             # Harbor truncates a trial directory's name, so join on the recorded task name
        for path in sorted(job_dir.glob("*/result.json")):
            try:
                result = json.loads(path.read_text())
            except (OSError, ValueError):
                continue
            if ((result.get("verifier_result") or {}).get("rewards") or {}).get("reward") == 1.0:
                solved_by_task.setdefault(str(result.get("task_name")), []).append(path.parent)
    rows = []
    for record in records:
        instance = str(record.get("_instance_id") or "")
        row = {"instance": instance, "agent_type": record.get("_agent_type"),
               "rule_score": {key: (record.get("_score") or {}).get(key) for key in RULE_SCORE_KEYS}}
        calls = [call for message in record.get("messages") or [] if message.get("role") == "assistant"
                 for call in parse_tool_calls(message.get("content") or "")]
        row["edits_detected"] = sum(1 for call in calls if call["writes"])
        solved = solved_by_task.get(instance, [])
        if solved:                                  # with the trial's own patch: is the record a repair at all?
            patch = solved[-1] / "artifacts" / "predict_patch.diff"
            final_patch = patch.read_text(errors="replace") if patch.is_file() else None
            reference = tasks_dir / instance / "solution" / "fix.patch" if tasks_dir else None
            reference_patch = reference.read_text(errors="replace") if reference and reference.is_file() else ""
            overlap_with_reference = patch_overlap(final_patch, reference_patch)
            row["integrity"] = integrity(calls, final_patch, reference_patch, overlap=overlap)
            row["final_patch_bytes"] = None if final_patch is None else len(final_patch)
            row["reference_overlap"] = None if overlap_with_reference is None else round(overlap_with_reference, 4)
            row["leak_signals"] = leak_signals(calls)
            # The record against what the scaffold accepted. A task solved by more than one trial
            # was converted from one of them: the trial it matches best is the one it came from.
            matches = [(fidelity(transcript_calls(trial), calls), trial) for trial in solved]
            if matches:
                row["fidelity"], trial = max(matches, key=lambda pair: pair[0]["recall"] or 0)
                row["trial"] = str(trial)
        verdict = decide(tokenizer, record.get("messages") or [], cutoff_len)
        row.update({key: value for key, value in verdict.items() if key not in ("action", "reason")})
        if row.get("integrity"):
            row.update(action="reject", reason=row["integrity"][0])
        elif (row.get("fidelity") or {}).get("verdict") == "lost_edits":
            row.update(action="reject", reason="lost_edits")
        else:
            row.update(action=verdict["action"], reason=verdict["reason"])
        rows.append(row)
    return rows


def admit(records: list[dict], table: list[dict], tokenizer, cutoff_len: int) -> tuple[list[dict], dict]:
    """The records the table lets through, repaired where it says so; each repaired one says what was done to it."""
    summary = {"input": len(records), "use": 0, "repair": 0, "reject": 0, "regenerate": 0}
    admitted = []
    for record, row in zip(records, table):
        summary[row["action"]] += 1
        if row["action"] == "use":
            admitted.append(record)
        elif row["action"] == "repair":
            repaired, dropped = tail_window(tokenizer, record.get("messages") or [], cutoff_len)
            admitted.append({**record, "messages": repaired,
                             "_admission": {"repair": row.get("repair"), "dropped_pairs": dropped, "reason": row["reason"],
                                            "parent_sha256": digest(json.dumps(record.get("messages"), sort_keys=True)),
                                            "before": row.get("before"), "after": row.get("after")}})
    return admitted, summary


def load_tokenizer(name: str):
    os.environ.setdefault("HF_HUB_OFFLINE", "1")      # the tokenizer is cached; never wait on the network
    from transformers import AutoTokenizer  # noqa: PLC0415 (only the command needs transformers)
    return AutoTokenizer.from_pretrained(name)


def contract_from_train_yaml(path: Path) -> dict:
    """The preprocessing contract the Trainer would apply: template, cutoff, history handling."""
    import yaml  # noqa: PLC0415
    with path.open() as handle:
        config = yaml.safe_load(handle) or {}
    return {"template": config.get("template"), "cutoff_len": config.get("cutoff_len"), "mask_history": bool(config.get("mask_history"))}


def main() -> int:
    parser = argparse.ArgumentParser(description="What the Trainer keeps of each SFT record, and what to do with it.")
    parser.add_argument("--lf", required=True, type=Path, help="an LF json file (a list of records with messages)")
    parser.add_argument("--tokenizer", default="Qwen/Qwen3.5-35B-A3B-Base")
    parser.add_argument("--train-yaml", type=Path, help="the Trainer's generated YAML: template and cutoff_len come from it")
    parser.add_argument("--cutoff-len", type=int, default=131072)
    parser.add_argument("--job-dir", type=Path, help="the Harbor job the records were converted from: enables the integrity checks")
    parser.add_argument("--tasks-dir", type=Path, help="the task pool, for each task's reference solution")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--strips", type=Path, help="also write, per record, where its edits sit before and after the tail window")
    args = parser.parse_args()
    cutoff_len, template = args.cutoff_len, "qwen3_5"
    if args.train_yaml:
        contract = contract_from_train_yaml(args.train_yaml)
        cutoff_len, template = contract["cutoff_len"] or cutoff_len, contract["template"] or template
    if template != "qwen3_5":
        print(f"ERROR: only the qwen3_5 template is ported, the Trainer YAML says {template!r}", file=sys.stderr)
        return 2
    tokenizer = load_tokenizer(args.tokenizer)
    records = json.loads(args.lf.read_text())
    job_dir = args.job_dir or (args.lf.parent.parent.parent / "jobs" / args.lf.parent.name if args.lf.parent.parent.name == "sft_data" else None)
    rows = admission_table(tokenizer, records, cutoff_len, job_dir=job_dir if job_dir and job_dir.is_dir() else None, tasks_dir=args.tasks_dir)
    for row in rows:
        brief = {key: row.get(key) for key in ("action", "reason", "integrity", "total_tokens", "kept_share", "edits", "edits_supervised", "dropped", "reference_overlap")}
        after = "" if "after" not in row else f" | after the tail window: {row['after']['kept_tokens']} tokens, {row['after']['edits_supervised']}/{row['after']['edits']} edits"
        print(f"{row['instance'][:44]:44s} {json.dumps({k: v for k, v in brief.items() if v is not None}, sort_keys=True)}{after}")
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps({"lf": str(args.lf), "tokenizer": args.tokenizer, "template": template, "cutoff_len": cutoff_len,
                                        "records": rows}, indent=1) + "\n")
    if args.strips:
        args.strips.parent.mkdir(parents=True, exist_ok=True)
        args.strips.write_text(json.dumps({"cutoff_len": cutoff_len, "strips": {
            str(record.get("_instance_id")): strips(tokenizer, record.get("messages") or [], cutoff_len)
            for record in records}}, indent=1) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
