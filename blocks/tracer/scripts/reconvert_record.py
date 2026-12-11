#!/usr/bin/env python3
"""Convert a solved trial again, keeping the calls that succeeded alongside one that was refused.

The converter (LegoFlow-Trace-Crafter, a read-only checkout) leaves a call the scaffold refused
to run out of the record, and with it the whole answer that made it: when one of a batch of
parallel calls is refused, the calls that succeeded alongside it are lost too. In one record of
the first round two edits of a file were dropped that way, although the agent made them, they
succeeded, and later turns build on them. scripts/sft_record_provenance.py (repository root) reports
such a record as `lost_edits`.

This runs the converter's own rendering again on the trial's last logged request, then removes
only the refused call and its result:

    python3 scripts/reconvert_record.py --trial <trial dir> --record <lf.json> [--out <lf.json>]

With --out the rebuilt record is written as a one-record LF file; without it the record's
fidelity to the accepted calls is printed. Needs the trace-crafter env (it starts itself there).
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
from pathlib import Path

BLOCK_DIR = Path(__file__).resolve().parents[1]
CRAFTER_PYTHON = BLOCK_DIR / "artifacts" / "env" / "legoflow-trace-crafter-uv" / "bin" / "python"
TOKENIZER = "Qwen/Qwen3.5-35B-A3B-Base"
# What the scaffold answers a call it refused to run with.
REFUSED_RESULT = ("<tool_use_error>", "The arguments provided to the tool are invalid")


def _refused(message: dict) -> bool:
    return message.get("role") == "tool" and str(message.get("content") or "").lstrip().startswith(REFUSED_RESULT)


def drop_refused_calls(messages: list[dict]) -> list[dict]:
    """Leave out a refused call and its result; keep the calls that succeeded alongside it.

    An answer whose every call was refused goes as a whole, text included, as the converter
    does: kept, its text would sit right before the agent's next answer, and the Trainer takes
    only user/assistant alternation. An answer with a call that ran stays, without the refused call.
    """
    refused = {str(message.get("tool_call_id")) for message in messages if _refused(message)}
    kept: list[dict] = []
    for message in messages:
        if _refused(message):
            continue
        if message.get("role") == "assistant" and message.get("tool_calls"):
            calls = [call for call in message["tool_calls"] if str(call.get("id")) not in refused]
            if len(calls) != len(message["tool_calls"]):
                if not calls:
                    continue
                message = {**message, "tool_calls": calls}
        kept.append(message)
    return kept


def load_view():
    spec = importlib.util.spec_from_file_location("reconvert_provenance", BLOCK_DIR.parent.parent / "scripts" / "sft_record_provenance.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def rebuild(trial: Path) -> dict | None:
    """The trial's last logged request through the converter's rendering, minus the refused calls."""
    from legoflow_trace_crafter.claudecode_opencode.convert_jsonl_to_openai import (
        build_tool_properties_order_map, convert_final_response, convert_message, extract_system_message,
        infer_think_mode, normalize_assistant_empty_content, normalize_tool_definition, trim_trailing_tools,
    )
    from legoflow_trace_crafter.claudecode_opencode.extract_and_deduplicate_jsonl import deduplicate_trajectories

    records = deduplicate_trajectories(trial / "agent" / "litellm-trajectory.jsonl")
    if not records:
        return None
    record = max(records, key=lambda item: len((item.get("request_body") or {}).get("messages") or []))
    request_body = record.get("request_body") or {}
    tools = request_body.get("tools") or []
    order = build_tool_properties_order_map(tools)
    messages: list[dict] = []
    system = extract_system_message(request_body)
    if system:
        messages.append(system)
    for message in request_body.get("messages") or []:
        messages.extend(convert_message(message, order))
    final = convert_final_response(record.get("response_body") or {}, order)
    if final:
        messages.append(final)
    messages = trim_trailing_tools(drop_refused_calls(messages))
    normalize_assistant_empty_content(messages)
    return {"messages": messages, "tools": [normalize_tool_definition(tool) for tool in tools], "pseudo_turns": None,
            "think_mode": infer_think_mode(messages)}


def _gate():
    """The conversion's quality gate (scripts/sft_quality_gate.py), applied here as after any conversion."""
    spec = importlib.util.spec_from_file_location("reconvert_gate", Path(__file__).resolve().parent / "sft_quality_gate.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def rebuild_record(trial: Path, original: dict, *, min_tool_calls: int = 1, min_assistant_turns: int = 2) -> dict | None:
    """`original` with its conversation rebuilt and its rule score computed again for it.

    None when there is nothing to convert from, or when the rebuilt record would not pass the
    quality gate every converted record passes (tracer config sft_conversion.min_tool_calls and
    min_assistant_turns): the original then stays, and stays rejected.
    """
    from legoflow_trace_crafter.rule_score import score_dataset
    from legoflow_trace_crafter.utils import convert_json_to_lf_format

    intermediate = rebuild(trial)
    if intermediate is None:
        return None
    scored = score_dataset([{**intermediate, "_instance_id": original.get("_instance_id")}], quiet=True)
    if not scored:
        return None
    # The gate reads tool calls from the record's structure, so it is applied where the converter
    # applies it: on the intermediate record, before it is written out as text.
    gate = _gate()
    reason, messages = gate.verdict(scored[0], min_tool_calls=min_tool_calls, min_assistant_turns=min_assistant_turns,
                                    is_preamble=gate.load_preamble_check())
    if reason:
        return None
    intermediate = gate.strip_attribution({**scored[0], "messages": messages})
    rows, _ = convert_json_to_lf_format([intermediate], tokenizer_name=TOKENIZER, compute_token_stats=False)
    if not rows:
        return None
    rebuilt = {**original, "messages": rows[0]["messages"], "_score": intermediate.get("_score") or original.get("_score")}
    return gate.strip_attribution(rebuilt)


def main() -> int:
    parser = argparse.ArgumentParser(description="Convert a solved trial again without losing successful calls.")
    parser.add_argument("--trial", required=True, type=Path)
    parser.add_argument("--record", required=True, type=Path, help="the LF file the record is in")
    parser.add_argument("--instance", help="which record (its _instance_id); default: the first")
    parser.add_argument("--out", type=Path, help="write the rebuilt record here as a one-record LF file")
    args = parser.parse_args()
    records = json.loads(args.record.read_text())
    original = next((record for record in records if args.instance is None or record.get("_instance_id") == args.instance), None)
    if original is None:
        sys.exit(f"ERROR: no record {args.instance!r} in {args.record}")
    rebuilt = rebuild_record(args.trial, original)
    if rebuilt is None:
        sys.exit("ERROR: the trial has no logged request to convert")
    view = load_view()
    before = view.fidelity(view.transcript_calls(args.trial), view.record_calls(original))
    after = view.fidelity(view.transcript_calls(args.trial), view.record_calls(rebuilt))
    print(json.dumps({"before": before, "after": after, "answers": [len(original["messages"]), len(rebuilt["messages"])]}, sort_keys=True))
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps([rebuilt], ensure_ascii=False, indent=2) + "\n")
    return 0


def _start_under_the_crafter_env() -> None:
    try:
        import legoflow_trace_crafter  # noqa: F401,PLC0415
    except ImportError:
        pass
    else:
        return
    if CRAFTER_PYTHON.is_file():
        os.execv(str(CRAFTER_PYTHON), [str(CRAFTER_PYTHON), str(Path(__file__).resolve()), *sys.argv[1:]])
    sys.exit("ERROR: this script needs the legoflow-trace-crafter package; none in this interpreter and "
             f"no {CRAFTER_PYTHON.relative_to(BLOCK_DIR)}. Build the env with scripts/setup_legoflow_trace_crafter_env.sh")


if __name__ == "__main__":
    _start_under_the_crafter_env()
    sys.exit(main())
