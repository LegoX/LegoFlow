#!/usr/bin/env python3
"""Replay a finished trial's own changes to the work in a fresh container of its task's image, score each state.

A trial gives one outcome after a long rollout: the verifier runs once, when the agent has finished. Replaying
the changes the agent made, one by one, and scoring after each one gives the moment the work first became
correct and the moments it was not, with no model call. Over many trials that says where a rollout's tokens go
and how its failures ended. Two papers of November 2026 do the same on their own runs (arXiv 2611.14960 and
arXiv 2611.22901); this file is the project's instrument, not a contribution.

What a replay does with a call:
- an edit, a write or a multi-edit through the scaffold is applied again, to the file as the container holds it;
- a shell command that may change the work is run again, from where the agent's commands started;
- a command that can only read, test or build is skipped: the task's tests build what they need themselves;
- anything else that changes a file (a notebook edit, the editor tool of another scaffold) is a barrier, and
  the replay stops there, since past it its states would be its own and no longer the agent's.

This file holds what needs no container. `replay_agent.py` holds `ReplayAgent`, the Harbor agent that applies
and scores in the container:

    PYTHONPATH=scripts harbor run --path <task links> --agent-import-path replay_agent:ReplayAgent \\
        --disable-verification --jobs-dir <jobs> --job-name <run> --ak replay_map=<map.json>

`replay_map` gives each task, by the name of its directory, the trial to replay. Each trial it writes holds
`agent/replay.json`: one point per change. The points are read back with the verdict and token count of the
trial they came from:

    python3 scripts/replay_progress.py --jobs <jobs> [--out rows.json]
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import logging
import shlex
import sys
from pathlib import Path

logger = logging.getLogger(__name__)

_SPEC = importlib.util.spec_from_file_location(
    "replay_progress_provenance", Path(__file__).resolve().parent / "sft_record_provenance.py")
provenance = importlib.util.module_from_spec(_SPEC)
sys.modules.setdefault(_SPEC.name, provenance)
_SPEC.loader.exec_module(provenance)

_SHELL = importlib.util.spec_from_file_location("replay_shell", Path(__file__).resolve().parent / "replay_shell.py")
shell = importlib.util.module_from_spec(_SHELL)
sys.modules.setdefault(_SHELL.name, shell)
_SHELL.loader.exec_module(shell)

_TOKENS = importlib.util.spec_from_file_location("replay_tokens", Path(__file__).resolve().parent / "replay_tokens.py")
tokens = importlib.util.module_from_spec(_TOKENS)
sys.modules.setdefault(_TOKENS.name, tokens)
_TOKENS.loader.exec_module(tokens)
calls_with_tokens = tokens.calls_with_tokens

EDIT_TOOLS = frozenset({"edit", "write", "multiedit"})
FILE_TOOLS = EDIT_TOOLS | {"notebookedit", "file_editor", "str_replace_editor", "str_replace_based_edit_tool",
                           "apply_patch"}
def file_operations(calls: list[dict]) -> list[dict]:
    """The changes to the work in a trial's tool calls, in order.

    `edit` and `write` are applied again; `shell` is run again, from where the agent's commands started, and
    left running when `background` says so; `barrier` cannot be replayed. A shell
    operation also says how its command ended for the agent (`exit_code`; None when the transcript does not
    tell). A call the scaffold refused made no change and is left out. Each operation says which call made it
    and where that call sits in the trial's token count (`replay_tokens.calls_with_tokens`).
    """
    ops: list[dict] = []
    for index, call in enumerate(calls):
        if call.get("failed"):
            continue
        name = (call.get("name") or "").lower()
        parameters = call.get("parameters") if isinstance(call.get("parameters"), dict) else {}
        at = {"call": index, "prompt_tokens": call.get("prompt_tokens"), "output_tokens": call.get("output_tokens"),
              "cached_tokens": call.get("cached_tokens")}
        command = parameters.get("command")
        if name in provenance.SHELL_TOOL_NAMES:
            if isinstance(command, str) and shell.action(command) == "run":
                ops.append({**at, "kind": "shell", "path": None, "command": command,
                            "exit_code": call.get("exit_code"), "background": shell.in_background(command)})
        elif name in ("edit", "multiedit"):
            edits = parameters.get("edits") if name == "multiedit" else None
            ops.extend({**at, **_edit({**parameters, **edit} if isinstance(edits, list) else parameters)}
                       for edit in (edits or [parameters]) if isinstance(edit, dict))
        elif name == "write":
            ops.append({**at, "kind": "write", "path": parameters.get("file_path"), "content": parameters.get("content")})
        elif name in FILE_TOOLS or call.get("writes"):
            ops.append({**at, "kind": "barrier", "path": parameters.get("file_path") or parameters.get("notebook_path"),
                        "command": command, "tool": call.get("name")})
    return ops


def _edit(parameters: dict) -> dict:
    return {"kind": "edit", "path": parameters.get("file_path"), "old": parameters.get("old_string"),
            "new": parameters.get("new_string"), "replace_all": bool(parameters.get("replace_all"))}


def edit_text(text: str, old: str, new: str, replace_all: bool = False) -> str | None:
    """The text with `old` replaced by `new`, as the scaffold applies an edit; None when it would have refused.

    Refused: the file is binary; `old` is empty or is not in the text; it is there more than once and not every
    occurrence was to be replaced. A file with Windows line endings throughout is matched with them normalised
    and written back with its own, whatever line endings the edit adds; one with mixed endings is matched only
    as it is. A refusal in a replay means the file is not what the agent saw when it made the call.
    """
    if "\x00" in text:
        return None
    crlf = "\r\n" in text and "\n" not in text.replace("\r\n", "")      # Windows line endings throughout
    flat = new.replace("\r\n", "\n")
    edited = _replace(text, old, flat.replace("\n", "\r\n") if crlf else flat, replace_all)
    if edited is None and crlf:                       # the edit was written with line feeds for a file of CRLF
        edited = _replace(text.replace("\r\n", "\n"), old.replace("\r\n", "\n"), flat, replace_all)
        if edited is not None:
            edited = edited.replace("\n", "\r\n")
    return edited


def _replace(text: str, old: str, new: str, replace_all: bool) -> str | None:
    if not old or old not in text:
        return None
    if not replace_all and text.count(old) != 1:
        return None
    return text.replace(old, new)


def progress_summary(points: list[dict], output_tokens: int | None = None) -> dict:
    """What the points of one replay say about the trial they came from.

    A point is one change to the work: `index`, `applied`, `reward` (None when it was not scored: the tests
    did not finish or wrote no number) and `output_tokens`, the trial's output tokens up to the call that made
    it. A state passed when its reward is exactly 1. After the first change the replay could not apply, the
    states are no longer the agent's, so nothing from there on is read.
    """
    applied = [point for point in points if point.get("applied")]
    diverged_at = next((point["index"] for point in points if not point.get("applied")), None)
    scored = [point for point in points
              if point.get("applied") and point.get("reward") is not None
              and (diverged_at is None or point["index"] < diverged_at)]
    green = [point for point in scored if point["reward"] == 1]
    first = green[0] if green else None
    share = None
    if first is not None and output_tokens and first.get("output_tokens") is not None:
        share = round((output_tokens - first["output_tokens"]) / output_tokens, 4)
    after = [point for point in scored if first is not None and point["index"] > first["index"]]
    return {
        "operations": len(points),
        "applied": len(applied),
        "coverage": round(len(applied) / len(points), 4) if points else None,
        "diverged_at": diverged_at,
        "first_green": dict(first) if first else None,
        "ever_green": bool(green),
        "ops_after_first_green": len(after),
        "regressions_after_first_green": sum(1 for point in after if point["reward"] != 1),
        "share_after_first_green": share,
        "final_reward": scored[-1]["reward"] if scored else None,
    }


def patch_signature(diff: str) -> dict:
    """What a patch changes, file by file: its path and the lines it adds, removes or reports; blob hashes and
    hunk positions are left out, so that the same change made twice compares equal."""
    files: dict[str, list[str]] = {}
    path: str | None = None
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            if '"' in line:                        # a path that holds a space or a mark is quoted
                parts = shlex.split(line)
                path = next((part[2:] for part in reversed(parts) if part.startswith("b/")), line[11:])
            else:
                path = line[len("diff --git a/"):].split(" b/", 1)[-1]
            files[path] = []
        elif path is None or line.startswith(("index ", "@@ ")):
            continue
        elif line[:1] in "+-" and not line.startswith(("+++ ", "--- ")) or line.startswith(
                ("Binary files", "old mode", "new mode", "new file mode", "deleted file mode", "rename from",
                 "rename to", "GIT binary patch")):
            files[path].append(line)
    return {name: tuple(sorted(lines)) for name, lines in files.items()}


def summarize(jobs: Path) -> list[dict]:
    """One row per replay under a jobs directory: its points, read with the verdict of the trial it came from.

    A trial's tokens are the gateway's (`output_tokens`), the scale its calls were placed on, or the agent's
    own count when the gateway left no record (`token_scale` says which); what the agent itself reported is
    kept beside them (`reported_output_tokens`).
    """
    rows: list[dict] = []
    for path in sorted(Path(jobs).glob("**/agent/replay.json")):
        try:
            record = json.loads(path.read_text())
            result = json.loads((Path(record["trial"]) / "result.json").read_text())
        except (OSError, ValueError, KeyError, TypeError) as error:
            logger.warning("replay %s cannot be read with its trial: %s", path, error)
            continue
        points = record.get("points") or []
        calls = calls_with_tokens(Path(record["trial"]))   # where each call sat in the trial is the trial's to say
        for point in points:
            if isinstance(point.get("call"), int) and point["call"] < len(calls):
                point["output_tokens"] = calls[point["call"]]["output_tokens"]
                point["prompt_tokens"] = calls[point["call"]]["prompt_tokens"]
                point["cached_tokens"] = calls[point["call"]]["cached_tokens"]
        verdict = ((result.get("verifier_result") or {}).get("rewards") or {}).get("reward")
        agent = result.get("agent_result") if isinstance(result.get("agent_result"), dict) else {}
        reported = agent.get("n_output_tokens")
        # counted on the scale its calls were placed on: what the gateway answered, else what the agent reports
        totals = tokens.gateway_totals(Path(record["trial"]))
        counted = totals["output"] if totals is not None else (reported if isinstance(reported, int) else None)
        scale = "gateway" if totals is not None else ("agent" if counted is not None else None)
        summary = progress_summary(points, counted)
        menu = record.get("menu") or []
        last = summary["final_reward"]
        whole = summary["diverged_at"] is None
        faithful = None if record.get("patch_match") is None else bool(record["patch_match"])
        rows.append({"task": record["task"], "trial": Path(record["trial"]).name, "job": path.parents[2].name,
                     "verdict": verdict, "output_tokens": counted, "reported_output_tokens": reported,
                     "token_scale": scale,
                     "menu_size": len(menu), "menu_green": sum(1 for undone in menu if undone.get("reward") == 1),
                     "consistent": last == float(verdict) if whole and last is not None and isinstance(verdict, (int, float)) else None,
                     "patch_match": faithful,
                     "seconds": round(sum(point.get("seconds") or 0 for point in points), 1), **summary})
    return rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read the replays of a jobs directory back, one row each.")
    parser.add_argument("--jobs", type=Path, required=True, help="a Harbor jobs directory that holds replay trials")
    parser.add_argument("--out", type=Path, help="write the rows here as JSON; without it they are printed")
    args = parser.parse_args(argv)
    rows = summarize(args.jobs)
    if args.out:
        args.out.write_text(json.dumps(rows, indent=1) + "\n", encoding="utf-8")
        logger.info("%d replay(s) read into %s", len(rows), args.out)
    else:
        print(json.dumps(rows, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
