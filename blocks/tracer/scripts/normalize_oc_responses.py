#!/usr/bin/env python3
"""Make OpenCode trajectories readable by the trace-crafter converter.

Tracer launches OpenCode as `openai/<model>`, so OpenCode talks to the proxy
through the OpenAI **Responses API**. LiteLLM logs those calls with the request
history under `request_body.input` as role-less `function_call` /
`function_call_output` items and with an empty `response_body.choices` (the
reply sits in `raw_response.output`). The vendored converter only understands
chat-shaped `messages` plus `choices`, so for every solved OpenCode trial it
dropped each tool call and the final answer and then discarded the instance
("last conversation role must be assistant; got: user") — an SFT yield of zero.

This writes a *shadow* job directory in which each trial is the original trial
(symlinked) except for a normalised `agent/litellm-trajectory.jsonl`:

  * `request_body.messages` rebuilt in chat shape: an assistant message carries
    the text and tool calls of one model step, each tool result becomes a
    `tool` message keyed by `call_id` — exactly the history the model saw;
  * `request_body.system` set from the system item;
  * `response_body.choices[0].message` rebuilt from the raw response output;
  * `reasoning_content` attached per model step from OpenCode's own export
    (`agent/opencode.txt`), when its step count matches the logged calls.

Records that are already chat-shaped are copied unchanged. Nothing under the
source job is modified.

Usage:
  python3 scripts/normalize_oc_responses.py --job-dir <job> --out <shadow-dir>
Exit 0 with "passthrough" on stdout when there is nothing to normalise.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

TRAJECTORY = "agent/litellm-trajectory.jsonl"
OPENCODE_LOG = "agent/opencode.txt"
RESERVE_FILES = ("result.json",)


def text_of(content) -> str:
    """Join the text of Responses/chat content parts; pass strings through."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n\n".join(str(part.get("text", "")) for part in content if isinstance(part, dict))
    if content is None:
        return ""
    return json.dumps(content, ensure_ascii=False)


MARKER = ".legoflow-oc-shadow"


def is_responses_shaped(record: dict) -> bool:
    """True for calls logged on the Responses API (never for chat/Anthropic logs)."""
    request = record.get("request_body") or {}
    response = record.get("response_body") or {}
    if not isinstance(request.get("input"), list):
        return False
    if "raw_response" in response or response.get("object") == "response":
        return True
    return any(isinstance(item, dict) and item.get("type") in ("function_call", "function_call_output")
               for item in request["input"])


def is_subagent(record: dict) -> bool:
    """OpenCode's title-generator call: a system prompt that says so."""
    first = ((record.get("request_body") or {}).get("input") or [{}])[0]
    return first.get("role") == "system" and "title generator" in text_of(first.get("content")).lower()


def output_items(response: dict) -> list:
    for holder in (response.get("raw_response"), response):
        if isinstance(holder, dict) and isinstance(holder.get("output"), list):
            return holder["output"]
    return []


def assistant_from_output(items: list) -> dict | None:
    """Chat-shaped assistant message for one Responses-API output list."""
    text: list[str] = []
    reasoning: list[str] = []
    tool_calls: list[dict] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        kind = item.get("type")
        if kind == "message" and (item.get("role") in (None, "assistant")):
            text.append(text_of(item.get("content")))
        elif kind == "function_call":
            tool_calls.append({"id": item.get("call_id") or item.get("id"), "type": "function",
                               "function": {"name": item.get("name") or "", "arguments": item.get("arguments") or "{}"}})
        elif kind == "reasoning":
            reasoning.extend(str(summary.get("text", "")) for summary in (item.get("summary") or []) if isinstance(summary, dict))
    message = {"role": "assistant", "content": "\n\n".join(part for part in text if part)}
    if any(reasoning):
        message["reasoning_content"] = "\n\n".join(part for part in reasoning if part)
    if tool_calls:
        message["tool_calls"] = tool_calls
    return message if (message["content"] or message.get("tool_calls") or message.get("reasoning_content")) else None


def chat_history(items: list, reasoning_by_step: list[str]) -> list[dict]:
    """Chat-shaped message list for one Responses input list.

    ``reasoning_by_step[k]`` is the reasoning of the k-th model step; when a
    step produced any it is attached to that step's assistant message.
    """
    messages: list[dict] = []
    pending: dict | None = None
    step = -1

    def flush() -> None:
        nonlocal pending
        if pending is not None:
            messages.append(pending)
            pending = None

    for item in items:
        if not isinstance(item, dict):
            continue
        kind = item.get("type")
        if kind is None and item.get("role") == "system":
            # Stays messages[0]: the converter reads the system prompt from there
            # and uses it to recognise OpenCode's title-generator side calls.
            flush()
            messages.append({"role": "system", "content": text_of(item.get("content"))})
        elif kind is None and item.get("role") == "user":
            flush()
            content = text_of(item.get("content"))
            if content:
                messages.append({"role": "user", "content": content})
        elif kind is None and item.get("role") == "assistant":
            step += 1
            text = text_of(item.get("content"))
            if pending is not None:  # two text turns in a row: one step split by the client
                pending["content"] = "\n\n".join(part for part in (pending["content"], text) if part)
                continue
            pending = {"role": "assistant", "content": text}
        elif kind == "function_call":
            if pending is None:
                step += 1
                pending = {"role": "assistant", "content": ""}
            pending.setdefault("tool_calls", []).append(
                {"id": item.get("call_id") or item.get("id"), "type": "function",
                 "function": {"name": item.get("name") or "", "arguments": item.get("arguments") or "{}"}})
        elif kind == "function_call_output":
            flush()
            messages.append({"role": "tool", "tool_call_id": item.get("call_id"),
                             "content": text_of(item.get("output"))})
        elif kind == "reasoning" and pending is not None:
            summary = "\n\n".join(str(part.get("text", "")) for part in (item.get("summary") or []) if isinstance(part, dict))
            if summary:
                pending["reasoning_content"] = summary
        if pending is not None and step < len(reasoning_by_step) and reasoning_by_step[step]:
            pending["reasoning_content"] = reasoning_by_step[step]
    flush()
    return messages


def opencode_reasoning(path: Path) -> list[str]:
    """Reasoning text per model step, in step order, from OpenCode's event export."""
    if not path.is_file():
        return []
    steps: list[str] = []
    reasoning: dict[str, list[str]] = {}
    for line in path.read_text(errors="replace").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        part = event.get("part") or {}
        message_id = part.get("messageID")
        if event.get("type") == "step_start" and message_id:
            steps.append(message_id)
        elif part.get("type") == "reasoning" and message_id:
            reasoning.setdefault(message_id, []).append(str(part.get("text") or ""))
    return ["\n\n".join(text for text in reasoning.get(step_id, []) if text) for step_id in steps]


def chat_usage(usage: dict | None) -> dict | None:
    if not isinstance(usage, dict):
        return None
    details = usage.get("output_tokens_details") or {}
    return {"prompt_tokens": usage.get("input_tokens", 0), "completion_tokens": usage.get("output_tokens", 0),
            "total_tokens": usage.get("total_tokens", usage.get("input_tokens", 0) + usage.get("output_tokens", 0)),
            "completion_tokens_details": {"reasoning_tokens": details.get("reasoning_tokens", 0)}}


def normalize(records: list[dict], reasoning_by_step: list[str]) -> tuple[list[dict], int]:
    """Normalise every Responses-shaped record; returns (records, normalised count)."""
    ordered = sorted((r for r in records if r.get("success", True) and is_subagent(r) is False), key=lambda r: r.get("request_time", 0))
    step_of = {id(record): step for step, record in enumerate(ordered)}
    # Reasoning can only be aligned when the export has exactly one step per logged call.
    aligned = reasoning_by_step if reasoning_by_step and len(reasoning_by_step) == len(ordered) else []
    changed = 0
    for record in records:
        if not is_responses_shaped(record):
            continue
        request = record.setdefault("request_body", {})
        response = record.setdefault("response_body", {})
        request["messages"] = chat_history(request["input"], aligned)
        request.pop("system", None)  # a stale top-level system would duplicate messages[0]
        final = assistant_from_output(output_items(response))
        if final is not None:
            if aligned and not final.get("reasoning_content") and step_of.get(id(record)) is not None:
                final["reasoning_content"] = aligned[step_of[id(record)]]
            response["choices"] = [{"index": 0, "message": final, "finish_reason": "tool_calls" if final.get("tool_calls") else "stop"}]
        usage = chat_usage((response.get("raw_response") or {}).get("usage"))
        if usage:
            response["usage"] = usage
            if not record.get("usage") or not record["usage"].get("total_tokens"):
                record["usage"] = dict(usage)
        changed += 1
    return records, changed


def read_records(path: Path) -> list[dict]:
    records = []
    with path.open(errors="replace") as fh:
        for line in fh:
            try:
                records.append(json.loads(line))
            except ValueError:
                continue  # a torn last line of a job still being written
    return records


def write_shadow(job_dir: Path, out: Path) -> int:
    """Materialise the shadow job; returns the number of rewritten trajectories."""
    out.mkdir(parents=True, exist_ok=False)
    (out / MARKER).write_text("disposable normalised view of " + str(job_dir.resolve()) + "\n")
    for name in RESERVE_FILES:
        if (job_dir / name).exists():
            (out / name).symlink_to((job_dir / name).resolve())
    rewritten = 0
    for trial in sorted(p for p in job_dir.iterdir() if p.is_dir() and (p / "result.json").is_file()):
        target = out / trial.name
        target.mkdir()
        for entry in trial.iterdir():
            if entry.name != "agent":
                (target / entry.name).symlink_to(entry.resolve())
        source = trial / TRAJECTORY
        if not source.is_file():
            continue
        records, changed = normalize(read_records(source), opencode_reasoning(trial / OPENCODE_LOG))
        if not changed:
            (trial / "agent").exists() and (target / "agent").symlink_to((trial / "agent").resolve())
            continue
        (target / "agent").mkdir()
        for entry in (trial / "agent").iterdir():
            # Everything but the trajectory is linked; the trajectory itself is a
            # real file below. Never link it: writing through a link would reach
            # back into the source job.
            if entry.name != Path(TRAJECTORY).name:
                (target / "agent" / entry.name).symlink_to(entry.resolve())
        with (target / TRAJECTORY).open("w") as fh:
            for record in records:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        rewritten += 1
    return rewritten


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--job-dir", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path, help="shadow job directory to create")
    args = parser.parse_args()
    needed = sum(any(is_responses_shaped(record) for record in read_records(source))
                 for source in args.job_dir.glob(f"*/{TRAJECTORY}"))
    if not needed:
        print("passthrough")
        return 0
    if args.out.exists():
        # A shadow is a disposable view; only ever replace a directory we made.
        if not (args.out / MARKER).is_file():
            print(f"ERROR: {args.out} exists and is not a normalised shadow", file=sys.stderr)
            return 2
        shutil.rmtree(args.out)
    rewritten = write_shadow(args.job_dir, args.out)
    print(f"normalised {rewritten}/{needed} Responses-API trajectories -> {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
