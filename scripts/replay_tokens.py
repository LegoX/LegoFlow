#!/usr/bin/env python3
"""Where each call of a finished trial sits in the trial's token count, and how each command ended.

A trial's transcript reports a usage on its model calls only through some gateways, and a usage of zero on
every one through others. The gateway's own record of what it answered (`agent/litellm-trajectory.jsonl`: one
line for each answer, with its usage and the calls it made, under the ids the agent then used) places every
call exactly: by the id of the call. Where that record is missing, or holds none of the trial's calls, the
transcript is read.

    calls_with_tokens(trial)    the trial's tool calls, each with `prompt_tokens`, `cached_tokens` and
                                `output_tokens` (None when it cannot be placed), and `exit_code`
"""
from __future__ import annotations

import importlib.util
import json
import logging
import re
import sys
from pathlib import Path

logger = logging.getLogger(__name__)

_SPEC = importlib.util.spec_from_file_location(
    "replay_tokens_provenance", Path(__file__).resolve().parent / "sft_record_provenance.py")
provenance = importlib.util.module_from_spec(_SPEC)
sys.modules.setdefault(_SPEC.name, provenance)
_SPEC.loader.exec_module(provenance)

TRANSCRIPT = Path("agent") / "claude-code.txt"
PROXY = Path("agent") / "litellm-trajectory.jsonl"
PROMPT_FIELDS = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
EXIT_CODE = re.compile(r"^\s*Exit code (\d+)")
Position = tuple[int, int, int]


def calls_with_tokens(trial: Path) -> list[dict]:
    """The trial's tool calls, each with the tokens spent up to the model call that made it, and how it ended.

    `prompt_tokens` counts what the model was given, `cached_tokens` the part of it read from the cache, and
    `output_tokens` what it wrote, each model call once; calls made in one model call share a position. The
    positions come from the gateway's record of its answers and, for a call it does not hold, from the
    transcript; a call that cannot be placed has None. `exit_code` is how a shell command ended for the agent,
    or None.
    """
    trial = Path(trial)
    calls = provenance.transcript_calls(trial)
    outcomes = call_outcomes(trial)
    by_id = {**transcript_positions(trial), **proxy_positions(trial)}
    for call in calls:
        found = by_id.get(str(call.get("id"))) if call.get("id") else None
        call["prompt_tokens"], call["output_tokens"], call["cached_tokens"] = found if found else (None, None, None)
        call["exit_code"] = outcomes.get(str(call.get("id")))
    return calls


def answers(trial: Path) -> list[tuple]:
    """The gateway's answers to a trial, in the order it gave them: (when, the record, its usage). An answer it
    did not finish, or of which it left no usage, is not among them."""
    try:
        lines = (trial / PROXY).read_text(errors="replace").splitlines()
    except OSError:
        return []
    found: list[tuple] = []
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            continue
        usage = record.get("usage") if isinstance(record, dict) else None
        if isinstance(usage, dict) and record.get("success") is not False:
            found.append((record.get("request_time") or 0, record, usage))
    found.sort(key=lambda answer: answer[0])
    return found


def gateway_totals(trial: Path) -> dict[str, int] | None:
    """What the gateway was asked and answered over a trial (prompt tokens, the cached part of them, output
    tokens), or None when it left no record. More than the agent reports when a stream it cut was answered again."""
    answers_ = answers(trial)
    if not answers_:
        return None
    return {"prompt": sum(int(usage.get("prompt_tokens") or 0) for _, _, usage in answers_),
            "cached": sum(int((usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0) for _, _, usage in answers_),
            "output": sum(int(usage.get("completion_tokens") or 0) for _, _, usage in answers_)}


def proxy_positions(trial: Path) -> dict[str, Position]:
    """Where each call sits by the gateway's record of its answers, under the id of the call.

    Every answer counts, the ones that made no call and the ones the agent did not take (a stream the gateway
    cut is sent again under other ids): their tokens were spent. A dict with nothing in it when there is no
    record or it holds no call.
    """
    positions: dict[str, Position] = {}
    prompt = output = cached = 0
    for _, record, usage in answers(trial):
        prompt += int(usage.get("prompt_tokens") or 0)
        output += int(usage.get("completion_tokens") or 0)
        cached += int((usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)
        choices = (record.get("response_body") or {}).get("choices") or []
        for choice in choices:
            for call in ((choice or {}).get("message") or {}).get("tool_calls") or []:
                if isinstance(call, dict) and call.get("id"):
                    positions.setdefault(str(call["id"]), (prompt, output, cached))
    return positions


def transcript_positions(trial: Path) -> dict[str, Position]:
    """Where each call sits by the transcript's own usage; a model call that reports a usage of zero is not
    counted, since that is no report."""
    positions: dict[str, Position] = {}
    counted: set = set()                       # a model call's usage is repeated on each of its events
    calls_made: dict[str, Position] = {}       # where each model call ended: its calls share that position
    prompt = output = cached = 0
    try:
        lines = (trial / TRANSCRIPT).read_text(errors="replace").splitlines()
    except OSError:
        return positions
    for line in lines:
        if '"assistant"' not in line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        message = event.get("message") if isinstance(event, dict) else None
        usage = message.get("usage") if isinstance(message, dict) else None
        identity = message.get("id") if isinstance(message, dict) else None
        position = calls_made.get(identity) if identity else None
        if isinstance(usage, dict) and identity not in counted and any(int(usage.get(field) or 0) for field in PROMPT_FIELDS):
            prompt += sum(int(usage.get(field) or 0) for field in PROMPT_FIELDS)
            output += int(usage.get("output_tokens") or 0)
            cached += int(usage.get("cache_read_input_tokens") or 0)
            position = (prompt, output, cached)
            if identity:
                counted.add(identity)
                calls_made[identity] = position
        content = message.get("content") if isinstance(message, dict) else None
        for block in content if isinstance(content, list) else []:
            if position and isinstance(block, dict) and block.get("type") == "tool_use" and block.get("id"):
                positions[str(block["id"])] = position
    return positions


def _results(trial: Path):
    """Each result of a transcript's calls: the id of the call, what the result said, and whether the scaffold
    marked it as an error."""
    try:
        lines = (trial / TRANSCRIPT).read_text(errors="replace").splitlines()
    except OSError:
        return
    for line in lines:
        if '"tool_result' not in line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        message = event.get("message") if isinstance(event, dict) else None
        for block in message.get("content") if isinstance(message, dict) and isinstance(message.get("content"), list) else []:
            if not isinstance(block, dict) or block.get("type") != "tool_result" or not block.get("tool_use_id"):
                continue
            content = block.get("content")
            text = content if isinstance(content, str) else " ".join(
                str(part.get("text", "")) for part in (content or []) if isinstance(part, dict))
            yield str(block["tool_use_id"]), text, bool(block.get("is_error"))


def call_outcomes(trial: Path) -> dict[str, int]:
    """How each shell command ended for the agent, by the id of its call.

    The scaffold answers a command that failed with an error whose text begins with its exit code; a command
    it reports without error ended with 0, and one it marks as failed without a code counts as 1.
    """
    outcomes: dict[str, int] = {}
    for identifier, text, is_error in _results(trial):
        code = EXIT_CODE.match(text)
        outcomes[identifier] = int(code.group(1)) if code else (1 if is_error else 0)
    return outcomes


def result_texts(trial: Path) -> dict[str, str]:
    """What the result of each call said, by the id of the call (the last of a call's results wins)."""
    return {identifier: text for identifier, text, _ in _results(trial)}
