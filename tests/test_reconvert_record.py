"""blocks/tracer/scripts/reconvert_record.py: converting a trial again without losing successful calls."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

import pytest

REPO = Path(__file__).resolve().parents[1]


def load(path: Path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(spec.name, module)
    spec.loader.exec_module(module)
    return module


reconvert = load(REPO / "blocks/tracer/scripts/reconvert_record.py")


def a_call(call_id: str) -> dict:
    return {"id": call_id, "type": "function", "function": {"name": "Edit", "arguments": "{\"file_path\": \"a.c\"}"}}


def assistant(calls: list[dict], text: str = "") -> dict:
    message = {"role": "assistant", "content": text}
    if calls:
        message["tool_calls"] = calls
    return message


def tool(call_id: str, content: str) -> dict:
    return {"role": "tool", "tool_call_id": call_id, "content": content}


def test_only_the_refused_call_and_its_result_are_left_out():
    batch = assistant([a_call("a"), a_call("b"), a_call("c")], "Applying the edits")
    messages = [{"role": "user", "content": "task"}, batch, tool("a", "<tool_use_error>File has not been read yet."),
                tool("b", "ok"), tool("c", "ok"), assistant([a_call("d")]), tool("d", "<tool_use_error>File has not been read yet."),
                assistant([], "Done")]
    kept = reconvert.drop_refused_calls(messages)
    # the two edits that succeeded alongside the refused one stay; the answer that was only a refused call goes whole
    assert kept == [{"role": "user", "content": "task"}, assistant([a_call("b"), a_call("c")], "Applying the edits"),
                    tool("b", "ok"), tool("c", "ok"), assistant([], "Done")]
    assert batch["tool_calls"] == [a_call("a"), a_call("b"), a_call("c")]        # the input is left alone
    # a command that ran and failed is an ordinary observation and stays
    ran = [assistant([a_call("e")]), tool("e", "exit status 1\nFAIL pkg/dialer")]
    assert reconvert.drop_refused_calls(ran) == ran
    # an answer whose every call was refused goes whole, text included: kept, its text would sit
    # right before the agent's next answer, and the Trainer takes only user/assistant alternation
    only_refused = [assistant([a_call("f")], "Let me update go.mod first."), tool("f", "<tool_use_error>File has not been read yet."),
                    assistant([a_call("g")])]
    assert reconvert.drop_refused_calls(only_refused) == [assistant([a_call("g")])]


def test_a_record_is_rebuilt_from_the_last_logged_request(tmp_path):
    pytest.importorskip("legoflow_trace_crafter")
    trial = tmp_path / "owner__repo-1__abcdef1"
    (trial / "agent").mkdir(parents=True)
    request = {"model": "m", "tools": [{"type": "function", "function": {"name": "Edit", "parameters": {"properties": {"file_path": {}, "old_string": {}, "new_string": {}}}}}],
               "messages": [
                   {"role": "user", "content": [{"type": "text", "text": "Fix the bug"}]},
                   {"role": "assistant", "content": [{"type": "thinking", "thinking": "edit both"}, {"type": "text", "text": "Applying"},
                                                      {"type": "tool_use", "id": "a", "name": "Edit", "input": {"file_path": "a.c", "old_string": "x", "new_string": "y"}},
                                                      {"type": "tool_use", "id": "b", "name": "Edit", "input": {"file_path": "b.c", "old_string": "x", "new_string": "y"}}]},
                   {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "a", "is_error": True, "content": "<tool_use_error>File has not been read yet."},
                                                {"type": "tool_result", "tool_use_id": "b", "content": "b.c updated"}]}]}
    short = {"request_time": 1, "success": True, "request_body": {**request, "messages": request["messages"][:1]},
             "response_body": {"choices": [{"message": {"role": "assistant", "content": "working"}}]}}
    last = {"request_time": 2, "success": True, "request_body": request,
            "response_body": {"choices": [{"message": {"role": "assistant", "content": "Done"}}]}}
    (trial / "agent" / "litellm-trajectory.jsonl").write_text(json.dumps(short) + "\n" + json.dumps(last) + "\n")
    rebuilt = reconvert.rebuild_record(trial, {"_instance_id": "owner__repo-1", "_agent_type": "main", "messages": [], "_score": {}})
    text = json.dumps(rebuilt["messages"])
    assert "b.c" in text and "b.c updated" in text and "a.c" not in text and "Done" in text and "working" not in text
    assert rebuilt["_instance_id"] == "owner__repo-1" and rebuilt.get("_score")
    assert rebuilt["messages"][-1]["role"] == "assistant"


def test_a_rebuilt_record_passes_the_same_quality_gate_as_a_converted_one(tmp_path):
    """The conversion's gate (scripts/sft_quality_gate.py) stands between every converted record and the
    Trainer; a record converted again goes through it too."""
    pytest.importorskip("legoflow_trace_crafter")
    trial = tmp_path / "owner__repo-1__abcdef1"
    (trial / "agent").mkdir(parents=True)
    line = "x-anthropic-billing-header: cc_version=2.1.118.689; cc_entrypoint=sdk-cli; cch=1d5dc;\n\n"
    request = {"model": "m", "tools": [], "system": [{"type": "text", "text": line + "You are a coding agent."}], "messages": [
        {"role": "user", "content": "Fix the bug"},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "b", "name": "Edit", "input": {"file_path": "b.c", "new_string": "y"}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "b", "content": "b.c updated"}]}]}
    (trial / "agent" / "litellm-trajectory.jsonl").write_text(json.dumps(
        {"request_time": 2, "success": True, "request_body": request, "response_body": {"choices": [{"message": {"role": "assistant", "content": "Done."}}]}}) + "\n")
    original = {"_instance_id": "owner__repo-1", "messages": [], "_score": {}}
    rebuilt = reconvert.rebuild_record(trial, original)
    assert rebuilt["messages"][0]["content"] == "You are a coding agent."        # the attribution line is gone, as after any conversion
    assert rebuilt["messages"][-1]["content"].endswith("Done.") and rebuilt["messages"][-1]["role"] == "assistant"
    # the gate's thresholds apply as after any conversion: this record has one tool call
    assert reconvert.rebuild_record(trial, original, min_tool_calls=2) is None
    assert reconvert.rebuild_record(trial, original, min_assistant_turns=3) is None
