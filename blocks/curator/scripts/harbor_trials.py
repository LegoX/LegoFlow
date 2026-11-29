"""Harbor's trial records, read: what a trial's `result.json` and the files beside it establish, and Harbor's
own checksum of a task directory.

A validation of task images with Harbor leaves, under a job directory, one directory per trial holding
`result.json` (the task, the agent, Harbor's checksum of the task, the verifier's reward, an exception if one
was raised). These functions read that record strictly: what does not establish a number establishes nothing.
"""
from __future__ import annotations

import functools
import importlib.util
import json
import re
import subprocess
from pathlib import Path
from types import ModuleType

HERE = Path(__file__).resolve().parent
CHECKSUM = "import sys\nfrom pathlib import Path\nfrom harbor.models.task.task import Task\nprint(Task(Path(sys.argv[1])).checksum)\n"


@functools.cache
def _listing_reader() -> ModuleType:
    """image_inventory_agent.py beside this file: how a listing made inside an image is read back."""
    spec = importlib.util.spec_from_file_location("curator_image_inventory_agent", HERE / "image_inventory_agent.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _results(jobs: Path, task: str, agent: str | None = None):
    """Every trial record below `jobs` of one task, and of one agent when one is named: its directory and the record.

    Every `result.json` below `jobs` is read, so a directory may hold several runs of one agent: Harbor refuses
    to reuse a job directory with another configuration, and a pass that was stopped and resumed has more than one.
    """
    for path in sorted(jobs.rglob("result.json")):
        try:
            row = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue                                   # a result that could not be read establishes nothing
        info = row.get("agent_info") if isinstance(row, dict) else None
        if isinstance(row, dict) and row.get("task_name") == task and (agent is None or (isinstance(info, dict) and info.get("name") == agent)):
            yield path.parent, row


def trial(jobs: Path, task: str, agent: str | None = None) -> dict:
    """What Harbor's trials under `jobs` say about one task: its reward, and why that cannot be trusted when it cannot.

    Args:
        jobs: the directory holding the trials.
        task: the task's id, as Harbor records it.
        agent: `oracle` or `nop`: only that agent's trials are read, and the Oracle's must have exited with 0.

    A reward that is not a number, a second trial of the same task, a Harbor trial exception and a reference
    solution that exited nonzero each establish nothing.
    """
    found = []
    for trial_dir, row in _results(jobs, task, agent):
        verifier = row.get("verifier_result")
        verifier = verifier.get("rewards") if isinstance(verifier, dict) else None
        reward = verifier.get("reward") if isinstance(verifier, dict) else None
        reward = None if isinstance(reward, bool) or not isinstance(reward, (int, float)) else reward
        exit_code = trial_dir / "agent" / "exit-code.txt"
        try:
            exited = exit_code.read_text(encoding="utf-8").strip() if agent == "oracle" and exit_code.is_file() else "0"
        except OSError:
            exited = ""
        found.append((bool(row.get("exception_info")), reward, exited not in ("", "0")))
    if not found:
        return {"reward": None, "problem": ""}
    if len(found) > 1:
        return {"reward": None, "problem": "duplicate trial results"}
    exception, reward, failed = found[0]
    return {"reward": reward, "problem": "Harbor trial exception" if exception else "reference solution exited nonzero" if failed else ""}


def verdict(result: dict, agent: str, expected: float) -> str:
    """Why a trial does not show `expected`; empty when it does."""
    if result["problem"]:
        return result["problem"]
    if result["reward"] is None:
        return f"{agent} trial missing"
    return "" if result["reward"] == expected else f"{agent} reward {result['reward']}"


def trial_checksum(jobs: Path, task: str, agent: str) -> str | None:
    """The Harbor task checksum as the agent's trials of the task recorded it; None when there is none, or they disagree."""
    found = {row["task_checksum"] for _, row in _results(jobs, task, agent) if isinstance(row.get("task_checksum"), str)}
    return found.pop() if len(found) == 1 else None


def harbor_checksum(harbor: Path, task_dir: Path) -> str:
    """Harbor's own checksum of a task directory, computed by the Python that sits beside the given Harbor executable.

    Raises:
        ValueError: when Harbor's checksum cannot be computed.
    """
    done = subprocess.run([str(Path(harbor).parent / "python"), "-c", CHECKSUM, str(task_dir)], capture_output=True, text=True, timeout=600)
    value = done.stdout.strip()
    if done.returncode != 0 or not re.fullmatch(r"[0-9a-f]{64}", value):
        raise ValueError(f"Harbor's checksum of {task_dir} could not be computed: {(done.stderr.strip() or value)[-300:]}")
    return value


def inventory(jobs: Path, task: str, checksum: str | None = None) -> dict | None:
    """What the inventory agent's trials of one task found, from the last listing that finished.

    Args:
        jobs: the directory holding the inventory agent's trials (image_inventory_agent.py beside this file).
        task: the task's id, as Harbor records it.
        checksum: Harbor's checksum of the task as it stands; only listings of that task are read.

    Returns:
        None when no listing of the task finished (its scan exited with 0); otherwise what the image holds,
        counted by kind: `holds_fixed_commit`, `own_history`, `remnants` and `unchecked` are what a repair of
        the image's git state was meant to remove, or could not be shown removed; `no_repository` is a listing
        that holds no repository at all, not even the one Harbor makes at the start of a trial, against which it
        captures an agent's patch; the rest are signs of other channels or of repositories that are not the
        task's (`other_stores`).
    """
    found = None
    for trial_dir, row in _results(jobs, task, "inventory"):
        if checksum is not None and row.get("task_checksum") != checksum:
            continue
        try:
            text = (trial_dir / "agent" / "inventory.txt").read_text(encoding="utf-8")
        except OSError:
            continue
        listing = _listing_reader().read_listing(text)
        if listing["exit"] != 0:
            continue                                   # a scan that did not finish establishes nothing
        found = {key: len(listing[key]) for key in ("remnants", "touched_with_lines", "added_present", "outside") if listing[key]}
        found.update({key: len(value) for key, value in _listing_reader().git_findings(listing).items() if key != "remnants"})
        others = sum(1 for store in listing["stores"] if not store["baseline"] and not store["fixed"] and not store["own"])
        if others:
            found["other_stores"] = others            # repositories that are neither the baseline nor the task's own
        if "unchecked" not in found and not any(store["baseline"] for store in listing["stores"]):
            found["no_repository"] = 1                # Harbor makes a repository when a trial starts and captures the agent's patch
    return found                                      # against it; an image in which it made none leaves a trial nothing to diff
