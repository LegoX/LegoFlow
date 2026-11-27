#!/usr/bin/env python3
"""Drop SFT records that cannot teach anything, keeping IM and LF index-aligned.

The converter's own role/tool/reasoning checks already reject malformed
conversations. What still gets through is *complete but worthless*:

  empty_final     the last assistant turn has neither text nor a tool call (the
                  agent was cut off right after acting); the empty turn and the
                  tool results before it are removed, and the record is kept
                  when a real assistant turn remains
  no_tool_calls   fewer than --min-tool-calls tool calls in the whole record —
                  an agent that only talked (e.g. it received a bare preamble
                  where a tool call should have been)
  too_short       fewer than --min-assistant-turns assistant turns
  preamble_final  the final answer is a bare announcement of an action ("Let me
                  check ..."): the session stopped mid-flight
  not_assistant   the conversation does not end with an assistant message

It also removes one line no record should carry: Claude Code's attribution
text (`x-anthropic-billing-header: ...; cch=<hash>`), wherever it sits in the
system prompt. The hash differs from call to call; in Tracer runs it defeated the
gateway's prompt cache (the launcher now switches the header off), and in a
training record it is noise.

Usage:
  python3 scripts/sft_quality_gate.py --im im.jsonl --lf lf.json [--stats lf.stats.json]
      [--min-tool-calls 1] [--min-assistant-turns 2]
Rewrites both files in place and prints one summary line.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import sys
import tempfile
from pathlib import Path

GUARD = Path(__file__).resolve().parents[3] / "scripts" / "legoflow_proxy_guard.py"


def load_preamble_check():
    spec = importlib.util.spec_from_file_location("legoflow_proxy_guard", GUARD)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.is_preamble


# A line of its own, wherever it sits: the converter puts a tools header in
# front of the system blocks, so it is not always the first line.
ATTRIBUTION = re.compile(r"(?m)^[ \t]*x-anthropic-billing-header:[^\n]*\n(?:[ \t]*\n)?")


def strip_attribution(record: dict) -> dict:
    """The record without Claude Code's attribution line in its system prompt (the same object when there is none)."""
    messages = record.get("messages") or []
    cleaned = [
        {**message, "content": ATTRIBUTION.sub("", message["content"], count=1)}
        if message.get("role") == "system" and isinstance(message.get("content"), str) else message
        for message in messages
    ]
    return record if cleaned == messages else {**record, "messages": cleaned}


def verdict(record: dict, *, min_tool_calls: int, min_assistant_turns: int, is_preamble) -> tuple[str | None, list[dict]]:
    """(drop reason or None, possibly trimmed messages)."""
    messages = record.get("messages") or []
    if not messages or messages[-1].get("role") != "assistant":
        return "not_assistant", messages
    last = messages[-1]
    if not (last.get("content") or "").strip() and not last.get("tool_calls"):
        messages = messages[:-1]
        while messages and messages[-1].get("role") == "tool":
            messages = messages[:-1]
        if not messages or messages[-1].get("role") != "assistant":
            return "empty_final", record.get("messages") or []
    assistants = [m for m in messages if m.get("role") == "assistant"]
    tool_calls = sum(len(m.get("tool_calls") or []) for m in assistants)
    if tool_calls < min_tool_calls:
        return "no_tool_calls", messages
    if len(assistants) < min_assistant_turns:
        return "too_short", messages
    final = messages[-1]
    if not final.get("tool_calls") and is_preamble(final.get("content") or ""):
        return "preamble_final", messages
    return None, messages


def gate(im_records: list[dict], lf_records: list[dict], *, min_tool_calls: int, min_assistant_turns: int, is_preamble):
    if len(im_records) != len(lf_records):
        raise SystemExit(f"ERROR: im.jsonl has {len(im_records)} records but lf.json has {len(lf_records)}; they must be index-aligned")
    kept_im, kept_lf, trimmed, stripped, dropped = [], [], 0, 0, {}
    for index, record in enumerate(im_records):
        reason, messages = verdict(record, min_tool_calls=min_tool_calls, min_assistant_turns=min_assistant_turns, is_preamble=is_preamble)
        if reason:
            dropped[reason] = dropped.get(reason, 0) + 1
            continue
        if len(messages) != len(record.get("messages") or []):
            record = {**record, "messages": messages}
            trimmed += 1
            # The LF record is aligned with this one by assistant turn: the same trailing
            # turn(s) are cut from it, or the Trainer would be given an answer of nothing.
            keep = sum(1 for message in messages if message.get("role") == "assistant")
            lf_messages, seen, cut_after = list(lf_records[index].get("messages") or []), 0, 0
            for position, message in enumerate(lf_messages):
                if message.get("role") == "assistant":
                    seen += 1
                    if seen == keep:
                        cut_after = position + 1
                        break
            lf_records[index] = {**lf_records[index], "messages": lf_messages[:cut_after]}
        im_record, lf_record = strip_attribution(record), strip_attribution(lf_records[index])
        stripped += (im_record is not record) or (lf_record is not lf_records[index])
        kept_im.append(im_record)
        kept_lf.append(lf_record)
    return kept_im, kept_lf, {"kept": len(kept_im), "dropped": dropped, "trimmed_empty_final": trimmed,
                              "stripped_attribution": stripped, "input": len(im_records)}


def replace(path: Path, text: str) -> None:
    handle, temp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    with os.fdopen(handle, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(temp, path)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--im", required=True, type=Path)
    parser.add_argument("--lf", required=True, type=Path)
    parser.add_argument("--stats", type=Path, help="lf.stats.json to annotate (default: lf.json with .stats.json)")
    parser.add_argument("--min-tool-calls", type=int, default=1)
    parser.add_argument("--min-assistant-turns", type=int, default=2)
    args = parser.parse_args()

    with args.im.open(encoding="utf-8") as fh:
        im_records = [json.loads(line) for line in fh if line.strip()]
    lf_records = json.loads(args.lf.read_text(encoding="utf-8"))
    kept_im, kept_lf, report = gate(im_records, lf_records, min_tool_calls=args.min_tool_calls,
                                    min_assistant_turns=args.min_assistant_turns, is_preamble=load_preamble_check())
    if report["dropped"] or report["trimmed_empty_final"] or report["stripped_attribution"]:
        replace(args.im, "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in kept_im))
        replace(args.lf, json.dumps(kept_lf, ensure_ascii=False, indent=4))
    stats_path = args.stats or args.lf.with_suffix(".stats.json")
    if stats_path.is_file():
        stats = json.loads(stats_path.read_text(encoding="utf-8"))
        stats["quality_gate"] = report
        if "count" in stats:
            stats["count"] = report["kept"]
        replace(stats_path, json.dumps(stats, ensure_ascii=False, indent=2))
    print(f"SFT quality gate: kept {report['kept']}/{report['input']} records, trimmed {report['trimmed_empty_final']}, "
          f"stripped attribution text from {report['stripped_attribution']}, dropped {json.dumps(report['dropped'], sort_keys=True)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
