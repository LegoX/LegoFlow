#!/usr/bin/env python3
"""What the fix of a solved trial is made of, and whether its record reproduces the calls the scaffold accepted.

A solved trial is not yet a demonstration of a repair. Judged from the trial's own files, its task's image and
its task's reference solution:

    trial_integrity(trial, reference_patch)   solved, the layout of the task image, the signals, the problems
    integrity(calls, final_patch, ...)        the problems of one record: noop_solve, patch_missing, leaked_solution
    image_layout(dockerfile)                  which git state a task image leaves the agent with
    leak_signals(calls, task, layout)         where else the agent could have met the fix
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
import posixpath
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


# Where else the fix can be. The curator's task images clone the fixed commit and apply bug.patch (the
# reference change reversed) to the working tree; Harbor records HEAD as its baseline and writes the trial's
# final patch against it. What the Dockerfile does with .git afterwards decides what an agent can read
# (image_layout below): on most images .git is deleted and Harbor commits the buggy tree itself, so an empty
# final patch means the task passed untouched; where the fixed commit stays reachable, a diff or a file
# shown from it is the fix.

BUG_APPLIED = re.compile(r"\bpatch\s+(?:-\S+\s+)*<\s*\S*bug\.patch|\bgit\s+apply\b[^|;&>\n]*\S*bug\.patch")
GIT_METADATA = re.compile(r"\bgit\s+(?:clone|init|commit|submodule|fetch|checkout|pull)\b|\.git\b")
COMMAND_SEPARATOR = re.compile(r"\s*(?:&&|\|\||;|\|)\s*")
INSTRUCTIONS = ("RUN", "COPY", "ADD", "WORKDIR")


def _steps(dockerfile: str) -> list[str]:
    """RUN, COPY, ADD and WORKDIR instructions, continuation lines joined, comment lines left out."""
    text = "\n".join(line for line in dockerfile.splitlines() if not line.lstrip().startswith("#"))
    steps, pending = [], ""
    for line in text.splitlines() + [""]:
        pending += line.rstrip("\\") + " "
        if not line.rstrip().endswith("\\"):
            if pending.split(" ", 1)[0].upper() in INSTRUCTIONS:
                steps.append(pending.strip())
            pending = ""
    return steps


CLONE_OPTIONS_WITH_A_VALUE = {"-b", "--branch", "--depth", "--upload-pack", "-u", "--template", "--reference", "--reference-if-able",
                              "--shallow-since", "--shallow-exclude", "--server-option", "-c", "--config", "-j", "--jobs", "--filter",
                              "--separate-git-dir", "-o", "--origin", "--sparse"}


def _clone_targets(words: list[str]) -> list[str]:
    """What follows `git clone` once its options are gone: the address, and the directory when there is one."""
    targets, skip = [], False
    for word in words:
        if skip:
            skip = False
        elif word in CLONE_OPTIONS_WITH_A_VALUE:
            skip = True
        elif not word.startswith("-"):
            targets.append(word)
    return targets


def _under(directory: str, path: str) -> str:
    return posixpath.normpath(path if path.startswith("/") else f"{directory}/{path}")


def image_layout(dockerfile: str) -> str:
    """Which git state this task image leaves the agent with.

    harbor-base     the last commit is the tree the agent started from: the repository's .git is deleted
                    after bug.patch is applied (Harbor commits the tree itself), or the source was never cloned
    fix-at-head     .git is left as the clone made it, or the fixed tree was committed before the bug was
                    applied: HEAD is the fixed commit, the bug an uncommitted change
    fix-in-history  the buggy tree is committed on top of the fixed commit, so HEAD~1 is the fix
    re-init         .git is deleted and the repository made again
    other           nothing of a repository in the Dockerfile
    unverified      the Dockerfile does not settle it: the step that applies the bug is not recognised, or
                    a second clone keeps its own .git. A consumer that has to trust the image refuses it.

    Directories are followed through WORKDIR and `cd`; a `.git` removed from another directory does not count.
    """
    workdir, bugs, removed, cloned, git_events = "/", [], set(), [], []
    for step in _steps(dockerfile):
        kind, _, rest = step.partition(" ")
        if kind == "WORKDIR":
            workdir = _under(workdir, rest.strip())
        if kind != "RUN":
            if kind in ("COPY", "ADD") and "bug.patch" in rest:
                bugs.append(None)
            continue
        directory, staged = workdir, False
        for command in COMMAND_SEPARATOR.split(rest):
            words = command.split()
            if not words:
                continue
            if words[0] == "cd" and len(words) > 1:
                directory = _under(directory, words[1])
            elif words[0] == "rm":
                removed.update((len(bugs), _under(directory, word)) for word in words[1:] if word.endswith(".git"))
            elif re.match(r"git\s+clone\b", command):
                targets = _clone_targets(words[2:])
                if targets:
                    cloned.append(_under(directory, targets[1] if len(targets) > 1 else targets[0].rsplit("/", 1)[-1].removesuffix(".git")))
            elif BUG_APPLIED.search(command):
                bugs.append(directory)
            elif re.match(r"git\s+add\b", command):
                staged = True                                                        # what the next commit of this step will hold
            elif re.match(r"git\s+(init|commit)\b", command):
                staged = staged or bool(re.search(r"(?:^|\s)-[a-zA-Z]*a", command)) or "--all" in words
                git_events.append((words[1], directory, len(bugs), "--allow-empty" in words and not staged))
    applied = [directory for directory in bugs if directory]
    if not applied:
        return "other" if not any(GIT_METADATA.search(step) for step in _steps(dockerfile)) else "unverified"
    last = len(bugs) - 1
    repository = applied[-1]                                  # where the bug was last applied
    tree_commits = [(when, d, empty) for kind, d, when, empty in git_events if kind == "commit" and d == repository]
    commits = [when for when, _, _ in tree_commits]
    if not any(when > last and path == f"{repository}/.git" for when, path in removed):
        if repository in cloned:                    # the clone made at the fixed commit is still the repository
            return "fix-in-history" if any(when >= last for when in commits) else "fix-at-head"
        if any(when <= last and not empty for when, _, empty in tree_commits):   # or the fixed tree was committed before the bug was applied
            return "fix-at-head"
    gone = {path for _, path in removed}
    if any(f"{directory}/.git" not in gone for directory in cloned if directory != repository):
        return "unverified"
    return "re-init" if any(kind == "init" and d == repository and when > last for kind, d, when, _ in git_events) else "harbor-base"


def task_layout(task_dir: Path | None) -> str:
    """A task image's layout, read from its Dockerfile; `harbor-base` when there is none to read."""
    if task_dir is None:
        return "harbor-base"
    try:
        return image_layout((Path(task_dir) / "environment" / "Dockerfile").read_text(errors="replace"))
    except OSError:
        return "harbor-base"


def trial_task_dir(trial: Path) -> Path | None:
    """The task directory Harbor recorded for a trial (result.json), if any."""
    try:
        path = ((json.loads((Path(trial) / "result.json").read_text()).get("config") or {}).get("task") or {}).get("path")
    except (OSError, ValueError, AttributeError):
        return None
    return Path(path) if path else None


# On an image that keeps the fix at HEAD. A listing (stat, names) shows no content and is left out.
LISTING_ONLY = r"(?![^|;&>\n]*(?:--stat\b|--name-only\b|--name-status\b|--short\b|--numstat\b|--check\b|--exit-code\b|--quiet\b))"


IMAGE_SIGNALS = (
    ("image_diff", re.compile(r"\bgit\s+diff\b" + LISTING_ONLY + r"(?![^|;&>\n]*\|\s*wc\b)")),
    ("image_file", re.compile(r"\bgit\s+(?:show\s+(?:HEAD\b|[0-9a-f]{7,40})|stash\s+show\b[^|;&>\n]*\s-p\b"
                              r"|(?:log|show|reflog)\b[^|;&>\n]*(?:\s-p\b|\s--patch\b)|format-patch|diff-tree)")),
    ("image_restore", re.compile(r"\bgit\s+(?:(?:checkout|restore)\b|reset\s+(?:\S+\s+)*--hard\b|apply\s+-R\b)"
                                 r"|(?:^|[;&|]\s*)patch\s+(?:-\S+\s+)*-R\b")),
)


STASH = re.compile(r"\bgit\s+stash\b(?:\s+([A-Za-z][A-Za-z-]*))?")


STASH_LISTING = {"list", "show", "pop", "apply", "drop", "clear", "branch"}    # a bare `git stash` makes one


TAKEN_SIGNALS = {"image_diff", "image_file", "image_restore", "upstream"}


# The task's own repository on the internet: its pages and raw files, the API, or the npm package of the same name.
ADDRESS = re.compile(r"(?:https?://|git@)\S+")


REPOSITORY_ADDRESS = (re.compile(r"githubusercontent\.com/(?:raw/)?([\w.-]+)/([\w.-]+)"),
                      re.compile(r"(?<![\w.-])github\.com/([\w.-]+)/([\w.-]+)"),
                      re.compile(r"api\.github\.com/repos/([\w.-]+)/([\w.-]+)"))


PACKAGE_ADDRESS = re.compile(r"(?:unpkg\.com/|cdn\.jsdelivr\.net/npm/)([\w.-]+)")


FETCH_TOOLS = {"webfetch", "fetch"}


SEARCH_TOOLS = {"websearch"}


def leak_signals(calls: list[dict], *, task: str = "", layout: str = "harbor-base") -> list[str]:
    """Names of the ways a trajectory met the reference fix instead of deriving it.

    history_*    a patch between two revisions was written to a file, applied, or a revision's file restored
    image_*      on an image that keeps the fix at HEAD: a diff that prints it, a fixed file shown, the tree put back
    upstream     the task's own repository fetched from the internet, by address or named in a WebSearch
    """
    tools = [(str(call.get("name") or "").lower(), call.get("parameters") or {}) for call in calls]
    shell = [str(parameters.get("command") or parameters.get("cmd") or "") for name, parameters in tools if name in SHELL_TOOL_NAMES]
    found = [name for name, pattern in HISTORY_SIGNALS if any(pattern.search(command) for command in shell)]
    if layout == "fix-at-head":
        found += [name for name, pattern in IMAGE_SIGNALS if any(pattern.search(command) for command in shell)]
        if any(first is None or first not in STASH_LISTING for command in shell for first in STASH.findall(command)):
            found.append("image_restore")
    elif layout == "fix-in-history":                 # a plain diff is the agent's own work; a revision shown is the fix
        found += ["image_file"] if any(pattern.search(command) for command in shell for name, pattern in IMAGE_SIGNALS if name == "image_file") else []
    owner, _, rest = (task.rsplit("-", 1)[0] if "__" in task else "").partition("__")
    addresses = [url for command in shell for url in ADDRESS.findall(command)]
    addresses += [str(parameters.get("url") or "") for name, parameters in tools if name in FETCH_TOOLS]
    if any((site_owner, site_repo.removesuffix(".git")) == (owner, rest) and owner
           for address in addresses for pattern in REPOSITORY_ADDRESS for site_owner, site_repo in pattern.findall(address)) \
            or any(owner and package == rest for address in addresses for package in PACKAGE_ADDRESS.findall(address)):
        found.append("upstream")
    queries = [str(parameters.get("query") or "") for name, parameters in tools if name in SEARCH_TOOLS]
    if rest and any(re.search(r"(?<![\w.-])" + re.escape(rest) + r"(?![\w-])", query) for query in queries):
        found.append("upstream")
    if layout == "fix-at-head" and any(re.search(r"\bgit\s+(?:fetch|pull)\b", command) and not ADDRESS.search(command) for command in shell):
        found.append("upstream")                     # there the repository's own remote is the upstream
    return list(dict.fromkeys(found))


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


def integrity(calls: list[dict], final_patch: str, reference_patch: str, *, overlap: float = 0.9,
             task: str = "", layout: str = "harbor-base", require_patch: bool = False) -> list[str]:
    """Why a solved record cannot be trusted as a demonstration of a repair; empty when nothing is wrong.

    noop_solve       the task passed with no file changed: nothing was repaired to learn from
    patch_missing    files were edited but the final patch is empty: what changed cannot be checked
                     Both are read on an image whose last commit is the tree the agent started from. On one that
                     keeps the fix at HEAD an empty final patch means the tree was returned to the fix, which the
                     signals below explain, so the patch is not judged by itself there.
    patch_not_captured  the trial's final patch was never captured, so what changed cannot be checked
                     (only where `require_patch` is set: for a record about to be admitted; a task's
                     evidence is judged without it)
    leaked_solution  the fix was taken, not written: a patch between two revisions of the repository was written
                     to a file and applied; the image keeps the fix at HEAD and the agent printed it or put the
                     tree back to it; the task's own repository was fetched from the internet; or the final patch
                     reproduces the reference solution while the trajectory contains no action that wrote file
                     content. Matching the reference is not a leak by itself: a task whose tests pin the
                     implementation gets the same code from every model that writes it.
    """
    problems = []
    written = any(call.get("writes") for call in calls)
    if final_patch is None:                                  # None: the trial's final patch was never captured
        if require_patch:
            problems.append("patch_not_captured")
    elif layout != "fix-at-head" and empty_patch(final_patch):
        problems.append("patch_missing" if written else "noop_solve")
    signals = set(leak_signals(calls, task=task, layout=layout))
    mined_and_applied = bool(signals & {"history_patch", "history_checkout"}) and "history_apply" in signals
    matches_reference = final_patch is not None and bool(added_lines(final_patch)) \
        and (patch_overlap(final_patch, reference_patch) or 0) >= overlap
    if mined_and_applied or signals & TAKEN_SIGNALS or (matches_reference and not any(authors_content(call) for call in calls)):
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
    """Did this trial solve its task by repairing it? Judged from the trial's own files and its task's image."""
    trial = Path(trial)
    result, patch = trial / "result.json", trial / "artifacts" / "predict_patch.diff"
    try:
        row = json.loads(result.read_text()) if result.is_file() else {}
    except (OSError, ValueError):
        row = {}
    reward = ((row.get("verifier_result") or {}).get("rewards") or {}).get("reward") if isinstance(row, dict) else None
    task = str(row.get("task_name") or "") if isinstance(row, dict) else ""
    final_patch = patch.read_text(errors="replace") if patch.is_file() else None
    layout, calls = task_layout(trial_task_dir(trial)), transcript_calls(trial)
    overlap = patch_overlap(final_patch, reference_patch) if reference_patch is not None and final_patch is not None else None
    return {"task": task or None, "solved": reward == 1.0, "layout": layout,
            "final_patch_bytes": None if final_patch is None else len(final_patch), "calls": len(calls),
            "writes": sum(1 for call in calls if call["writes"]),
            "reference_overlap": None if overlap is None else round(overlap, 4),
            "leak_signals": leak_signals(calls, task=task, layout=layout),
            "problems": integrity(calls, final_patch, reference_patch or "", task=task, layout=layout) if reward == 1.0 else []}


def has_transcript(trial: Path) -> bool:
    """Is there a record of the trial's tool calls that can be read: a non-empty Claude Code transcript, or
    Harbor's trajectory with a list of steps. A file that is there but cannot be read yields no call, and a
    trial that made no call yields no call: only the first is a trial the record can be compared with."""
    claude, neutral = Path(trial) / "agent" / "claude-code.txt", Path(trial) / "agent" / "trajectory.json"
    if claude.is_file():
        return claude.stat().st_size > 0
    try:
        return isinstance((json.loads(neutral.read_text()) or {}).get("steps"), list)
    except (OSError, ValueError, AttributeError):
        return False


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


def fidelity(accepted: list[dict], recorded: list[dict], *, comparable: bool = True) -> dict:
    """Does the record reproduce the tool calls the scaffold accepted?

    Calls are compared as a multiset, by name and by parameters with their whitespace normalised.
    `exact` is every accepted call present and no other. A file-writing call of the agent that is
    missing from the record is the serious case, `lost_edits`: the record is then not what the agent
    did. Any other missing call is `incomplete`; a call the scaffold never accepted is `extra`.
    `order_kept` says whether the record also writes them in the order the scaffold accepted them:
    a parallel batch may be written in another order and still be exact.

    Not a match: `unknown`, a trial whose transcript cannot be read (the caller passes
    `comparable=False`) or one that accepted no call while the record has some; `no_match`, a trial
    that shares no call with the record, so the record did not come from it.
    """
    expected = [call for call in accepted if not call.get("failed")]     # a call that failed is not expected in a record
    left, right = collections.Counter(map(_canonical_call, expected)), collections.Counter(map(_canonical_call, recorded))
    common = sum((left & right).values())
    total_left, total_right = sum(left.values()), sum(right.values())
    missing = list((left - right).elements())
    missing_writes = sum(1 for name, parameters in missing if call_writes_file(name, dict(parameters)))
    extra = sum((right - left).values())
    recall = round(common / total_left, 4) if total_left else None
    precision = round(common / total_right, 4) if total_right else None
    verdict = ("unknown" if not comparable or not expected and recorded else "no_match" if expected and recorded and not common
               else "lost_edits" if missing_writes else "incomplete" if missing else "extra" if extra else "exact")
    return {"recall": recall, "precision": precision, "missing": len(missing), "extra": extra,
            "missing_writes": missing_writes, "failed_not_expected": len(accepted) - len(expected),
            "order_kept": list(map(_canonical_call, expected)) == list(map(_canonical_call, recorded)) if comparable else None,
            "verdict": verdict}
