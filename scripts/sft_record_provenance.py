#!/usr/bin/env python3
"""What the fix of a solved trial is made of, and whether its record reproduces the calls the scaffold accepted.

A solved trial is not yet a demonstration of a repair. Judged from the trial's own files and its task's reference
solution:

    trial_integrity(trial, reference_patch)   solved, the signals, the problems
    integrity(calls, final_patch, ...)        the problems of one record: noop_solve, patch_missing, leaked_solution
    leak_signals(calls)                       where else the agent could have met the fix
    transcript_calls(trial)                   the tool calls of a trial, Claude Code's transcript or Harbor's own record
    fidelity(accepted, recorded)              does the record reproduce the calls the scaffold accepted

The Trainer's view of a record, and the admission table built on both, are in lf_supervised_view.py beside
this file, which imports them from here.
"""

from __future__ import annotations

import ast
import collections
import hashlib
import json
import re
from pathlib import Path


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
