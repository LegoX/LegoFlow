"""OpenCode Responses-API trajectories are converted through a normalised view."""

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

TRACER = Path(__file__).resolve().parents[1] / "blocks" / "tracer"
spec = importlib.util.spec_from_file_location("normalize_oc_responses", TRACER / "scripts" / "normalize_oc_responses.py")
nz = importlib.util.module_from_spec(spec)
spec.loader.exec_module(nz)


def step(call_id, command, output, text=""):
    """One OpenCode model step as the Responses API logs it."""
    return [
        {"role": "assistant", "content": [{"type": "output_text", "text": text}]} if text else None,
        {"type": "function_call", "call_id": call_id, "name": "bash", "arguments": json.dumps({"command": command})},
        {"type": "function_call_output", "call_id": call_id, "output": output},
    ]


def record(items, output, request_time=1, success=True):
    return {"session_id": "trial", "success": success, "request_time": request_time, "timestamp": "t",
            "request_body": {"model": "m", "input": items, "messages": [], "tools": [{"type": "function", "name": "bash", "parameters": {}}]},
            "response_body": {"object": "response", "choices": [], "raw_response": {"output": output, "usage": {"input_tokens": 20, "output_tokens": 5}}},
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}}


SYSTEM = {"role": "system", "content": "You are opencode."}
USER = {"role": "user", "content": [{"type": "input_text", "text": "Fix the bug."}]}
TITLE = record([{"role": "system", "content": "You are a title generator."},
                {"role": "user", "content": "Fix the bug."}],
               [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "A title"}]}], request_time=0)
CALL = {"type": "function_call", "call_id": "c1", "name": "bash", "arguments": '{"command":"ls"}'}
MAIN = record([SYSTEM, USER, *step("c1", "ls", "a b"), *step("c2", "cat x", "hello", "Let me look.")],
              [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Done. Fixed."}]}], request_time=2)
MAIN_STEP2 = record([SYSTEM, USER, *step("c1", "ls", "a b")], [CALL], request_time=1)
MAIN_STEP1 = record([SYSTEM, USER], [CALL], request_time=0)


def test_history_is_rebuilt_in_chat_shape():
    messages = nz.chat_history(MAIN["request_body"]["input"], [])
    assert [m["role"] for m in messages] == ["system", "user", "assistant", "tool", "assistant", "tool"]
    assert messages[2]["content"] == "" and messages[2]["tool_calls"][0]["id"] == "c1"
    assert messages[4]["content"] == "Let me look." and messages[4]["tool_calls"][0]["function"]["name"] == "bash"
    assert messages[3] == {"role": "tool", "tool_call_id": "c1", "content": "a b"}


def test_final_answer_and_usage_come_from_the_raw_response():
    [normalized] = nz.normalize([MAIN], [])[0]
    final = normalized["response_body"]["choices"][0]
    assert final["finish_reason"] == "stop"
    assert final["message"] == {"role": "assistant", "content": "Done. Fixed."}
    assert normalized["usage"]["prompt_tokens"] == 20 and normalized["response_body"]["usage"]["completion_tokens"] == 5
    assert normalized["response_body"]["choices"][-1]["message"]["role"] == "assistant"


def test_system_stays_first_so_side_calls_are_still_recognised():
    [normalized], _ = nz.normalize([TITLE], [])
    assert normalized["request_body"]["messages"][0]["role"] == "system"
    assert "system" not in normalized["request_body"]  # no duplicate prompt
    assert nz.is_subagent(normalized) and not nz.is_subagent(MAIN)


def test_reasoning_is_attached_per_step_when_the_export_matches(tmp_path):
    export = [
        {"type": "step_start", "part": {"messageID": "m1"}},
        {"type": "reasoning", "part": {"messageID": "m1", "type": "reasoning", "text": "List first."}},
        {"type": "step_start", "part": {"messageID": "m2"}},
        {"type": "reasoning", "part": {"messageID": "m2", "type": "reasoning", "text": "Now read."}},
    ]
    path = tmp_path / "opencode.txt"
    path.write_text("".join(json.dumps(event) + "\n" for event in export))
    reasoning = nz.opencode_reasoning(path)
    assert reasoning == ["List first.", "Now read."]
    history = nz.chat_history(MAIN["request_body"]["input"], reasoning)
    assert [m.get("reasoning_content") for m in history if m["role"] == "assistant"] == ["List first.", "Now read."]


def test_mismatched_step_count_attaches_no_reasoning():
    [normalized], _ = nz.normalize([MAIN], ["a", "b"])   # two reasoning steps, one logged call
    history = normalized["request_body"]["messages"]
    assert not any(m.get("reasoning_content") for m in history)


def test_chat_shaped_records_pass_through():
    chat = {"request_body": {"messages": [{"role": "user", "content": "x"}]}, "response_body": {"choices": [{"message": {"role": "assistant", "content": "y"}}]}}
    assert nz.is_responses_shaped(chat) is False
    assert nz.normalize([chat], []) == ([chat], 0)


def fingerprints(root: Path) -> dict:
    return {str(p.relative_to(root)): (p.stat().st_mtime_ns, p.stat().st_size, p.read_bytes()) for p in sorted(root.rglob("*")) if p.is_file()}


def test_source_job_is_never_modified(tmp_path, monkeypatch):
    job = tmp_path / "job"
    trial = job / "owner__repo-1__abcdef1"
    (trial / "agent").mkdir(parents=True)
    (trial / "config.json").write_text("{}")
    (trial / "result.json").write_text("{}")           # Harbor writes one per trial
    (trial / "agent" / "opencode.txt").write_text("")
    (trial / "agent" / "litellm-trajectory.jsonl").write_text("".join(json.dumps(r) + "\n" for r in (TITLE, MAIN_STEP1, MAIN_STEP2, MAIN)))
    (job / "result.json").write_text("{}")
    before = fingerprints(job)

    out = tmp_path / "shadow"
    proc = subprocess.run([sys.executable, str(TRACER / "scripts" / "normalize_oc_responses.py"), "--job-dir", str(job), "--out", str(out)],
                          text=True, capture_output=True)
    assert proc.returncode == 0, proc.stderr
    assert "normalised 1/1" in proc.stdout
    assert fingerprints(job) == before, "the source job must be read-only"
    shadow_trajectory = out / trial.name / "agent" / "litellm-trajectory.jsonl"
    assert not shadow_trajectory.is_symlink() and shadow_trajectory.is_file()
    assert json.loads(shadow_trajectory.read_text().splitlines()[-1])["response_body"]["choices"][0]["message"]["content"] == "Done. Fixed."
    # every other trial entry is a link to the original
    assert (out / trial.name / "config.json").is_symlink() and (out / trial.name / "agent" / "opencode.txt").is_symlink()

    # a second run replaces only a directory this script created
    (out / "extra.txt").write_text("x")
    again = subprocess.run([sys.executable, str(TRACER / "scripts" / "normalize_oc_responses.py"), "--job-dir", str(job), "--out", str(out)],
                           text=True, capture_output=True)
    assert again.returncode == 0 and not (out / "extra.txt").exists()
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    (foreign / "keep.txt").write_text("x")
    refused = subprocess.run([sys.executable, str(TRACER / "scripts" / "normalize_oc_responses.py"), "--job-dir", str(job), "--out", str(foreign)],
                             text=True, capture_output=True)
    assert refused.returncode == 2 and (foreign / "keep.txt").exists()
    assert fingerprints(job) == before


def test_job_without_responses_logs_passes_through(tmp_path):
    job = tmp_path / "job" / "t__x-1__abcdef1"
    (job / "agent").mkdir(parents=True)
    (job / nz.TRAJECTORY).write_text(json.dumps({"request_body": {"messages": []}, "response_body": {"choices": [{"message": {}}]}}) + "\n")
    proc = subprocess.run([sys.executable, str(TRACER / "scripts" / "normalize_oc_responses.py"), "--job-dir", str(job.parent), "--out", str(tmp_path / "s")],
                          text=True, capture_output=True)
    assert proc.returncode == 0 and proc.stdout.strip() == "passthrough" and not (tmp_path / "s").exists()


def test_real_logged_step_converts_to_the_history_the_model_saw():
    """A real OpenCode step as LiteLLM logged it on the Responses API."""
    raw = json.loads((Path(__file__).parent / "fixtures" / "oc_responses_record.json").read_text())
    assert nz.is_responses_shaped(raw)
    [normalized], changed = nz.normalize([raw], [])
    assert changed == 1
    messages = normalized["request_body"]["messages"]
    assert messages[0]["role"] == "system" and messages[1]["role"] == "user"
    # every assistant turn but the last carries the calls whose results follow it
    for index, message in enumerate(messages):
        if message["role"] == "assistant" and index != len(messages) - 1:
            assert message["tool_calls"], index
            following = []
            cursor = index + 1
            while cursor < len(messages) and messages[cursor]["role"] == "tool":
                following.append(messages[cursor]["tool_call_id"])
                cursor += 1
            assert following == [call["id"] for call in message["tool_calls"]]
    final = normalized["response_body"]["choices"][0]["message"]
    assert final["role"] == "assistant" and final["tool_calls"]
    # The logged history is the request; this step's reply is new and comes last.
    assert messages[-1]["role"] == "tool"
    assert not {call["id"] for call in final["tool_calls"]} & {m["tool_call_id"] for m in messages if m["role"] == "tool"}
    assert raw["request_body"]["input"] == normalized["request_body"]["input"]


# ---------------------------------------------------------------------------
# Post-conversion quality gate
# ---------------------------------------------------------------------------
spec = importlib.util.spec_from_file_location("sft_quality_gate", TRACER / "scripts" / "sft_quality_gate.py")
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)
IS_PREAMBLE = gate.load_preamble_check()


def conversation(final, turns=3):
    messages = [{"role": "system", "content": "s"}, {"role": "user", "content": "task"}]
    for index in range(turns):
        messages.append({"role": "assistant", "content": "", "tool_calls": [{"id": f"c{index}", "type": "function", "function": {"name": "bash", "arguments": "{}"}}]})
        messages.append({"role": "tool", "tool_call_id": f"c{index}", "content": "ok"})
    return {"messages": messages + ([final] if final is not None else []), "_instance_id": "owner__repo-1"}


def test_gate_keeps_a_complete_trajectory():
    good = conversation({"role": "assistant", "content": "Done. All tests pass."})
    kept_im, kept_lf, report = gate.gate([good], [{"messages": []}], min_tool_calls=1, min_assistant_turns=2, is_preamble=IS_PREAMBLE)
    assert kept_im == [good] and len(kept_lf) == 1 and report == {"kept": 1, "dropped": {}, "trimmed_empty_final": 0, "stripped_attribution": 0, "input": 1}


def test_gate_removes_claude_codes_attribution_line_from_the_system_prompt():
    line = "x-anthropic-billing-header: cc_version=2.1.118.689; cc_entrypoint=sdk-cli; cch=1d5dc;\n\n"
    good = conversation({"role": "assistant", "content": "Done. All tests pass."})
    good["messages"][0]["content"] = line + good["messages"][0]["content"]
    lf = {"messages": [dict(m) for m in good["messages"]], "_instance_id": "owner__repo-1"}
    lf["messages"][0]["content"] = line + "system"

    kept_im, kept_lf, report = gate.gate([good], [lf], min_tool_calls=1, min_assistant_turns=2, is_preamble=IS_PREAMBLE)

    assert report["stripped_attribution"] == 1 and report["kept"] == 1
    assert kept_im[0]["messages"][0]["content"] == "s" and kept_lf[0]["messages"][0]["content"] == "system"
    assert "x-anthropic-billing-header" not in json.dumps(kept_im) + json.dumps(kept_lf)
    assert good["messages"][0]["content"].startswith(line)            # the input record is left alone
    # a mention that is not a line of its own is content and stays
    talk = conversation({"role": "assistant", "content": "The header x-anthropic-billing-header: is documented."})
    talk["messages"][1]["content"] = "What does x-anthropic-billing-header: do?"
    assert gate.strip_attribution(talk) is talk


def test_gate_removes_the_attribution_line_behind_a_tools_header():
    # the converter writes the tools header in front of the system blocks
    line = "x-anthropic-billing-header: cc_version=2.1.118.eab; cc_entrypoint=sdk-cli; cch=a053c;\n\n"
    with_line = conversation({"role": "assistant", "content": "Done. All tests pass."})
    with_line["messages"][0]["content"] = "# Tools\n\n</IMPORTANT>\n\n" + line + "You are a Claude agent."

    kept_im, _, report = gate.gate([with_line], [{"messages": list(with_line["messages"])}], min_tool_calls=1, min_assistant_turns=2, is_preamble=IS_PREAMBLE)

    assert report["stripped_attribution"] == 1
    assert kept_im[0]["messages"][0]["content"] == "# Tools\n\n</IMPORTANT>\n\nYou are a Claude agent."


def test_gate_trims_an_empty_final_turn_and_keeps_the_rest():
    cut = conversation({"role": "assistant", "content": "", "reasoning_content": ""})
    kept_im, _, report = gate.gate([cut], [{"messages": []}], min_tool_calls=1, min_assistant_turns=2, is_preamble=IS_PREAMBLE)
    assert report["trimmed_empty_final"] == 1 and report["dropped"] == {}
    # the empty turn and the tool result before it are gone; a real turn remains
    assert [m["role"] for m in kept_im[0]["messages"]][-2:] == ["tool", "assistant"]
    assert kept_im[0]["messages"][-1]["role"] == "assistant" and kept_im[0]["messages"][-1]["tool_calls"]
    assert len(kept_im[0]["messages"]) == 7
    assert len(cut["messages"]) == 9   # the input record is left alone


def test_gate_trims_the_empty_final_turn_from_the_lf_record_as_well():
    """The two files are index-aligned. A trailing empty turn cut from one and left in the other
    is an answer of nothing that the Trainer would learn to give."""
    cut = conversation({"role": "assistant", "content": "", "reasoning_content": ""})
    lf = {"messages": [dict(m) for m in cut["messages"]], "_instance_id": "owner__repo-1"}
    for message in lf["messages"]:
        if message["role"] == "tool":
            message["role"] = "user"                   # the LF record writes a tool result as a user turn

    kept_im, kept_lf, report = gate.gate([cut], [lf], min_tool_calls=1, min_assistant_turns=2, is_preamble=IS_PREAMBLE)

    assert report["trimmed_empty_final"] == 1
    assert kept_lf[0]["messages"] == lf["messages"][:7]
    assert kept_lf[0]["messages"][-1]["role"] == "assistant" and len(kept_im[0]["messages"]) == 7


def test_gate_drops_records_that_cannot_teach():
    cases = {
        "no_tool_calls": conversation({"role": "assistant", "content": "I cannot access the repository."}, turns=0),
        "too_short": {"messages": [{"role": "user", "content": "t"},
                                   {"role": "assistant", "content": "", "tool_calls": [{"id": "c", "type": "function", "function": {"name": "x", "arguments": "{}"}}]}]},
        "preamble_final": conversation({"role": "assistant", "content": "Let me run the tests to confirm."}),
        "not_assistant": conversation(None),
    }
    for reason, record in cases.items():
        kept, _, report = gate.gate([record], [{"messages": []}], min_tool_calls=1, min_assistant_turns=2, is_preamble=IS_PREAMBLE)
        assert kept == [] and report["dropped"] == {reason: 1}, reason
    # a real summary that merely starts with "Let me" is a final answer, not a preamble
    summary = conversation({"role": "assistant", "content": "Let me summarize the changes:\n\n**Implementation**\n- a\n- b"})
    assert gate.gate([summary], [{}], min_tool_calls=1, min_assistant_turns=2, is_preamble=IS_PREAMBLE)[2]["kept"] == 1


def test_gate_rewrites_paired_files_in_lockstep(tmp_path):
    good, bad = conversation({"role": "assistant", "content": "Done."}), conversation({"role": "assistant", "content": "Let me check the files."})
    im, lf, stats = tmp_path / "im.jsonl", tmp_path / "lf.json", tmp_path / "lf.stats.json"
    im.write_text("".join(json.dumps(record) + "\n" for record in (bad, good)))
    lf.write_text(json.dumps([{"messages": [{"role": "user", "content": "BAD"}]}, {"messages": [{"role": "user", "content": "GOOD"}]}]))
    stats.write_text(json.dumps({"count": 2, "token_lens": {"max": 9}}))
    proc = subprocess.run([sys.executable, str(TRACER / "scripts" / "sft_quality_gate.py"), "--im", str(im), "--lf", str(lf), "--stats", str(stats)],
                          text=True, capture_output=True)
    assert proc.returncode == 0, proc.stderr
    assert "kept 1/2" in proc.stdout and '"preamble_final": 1' in proc.stdout
    assert [json.loads(line)["_instance_id"] for line in im.read_text().splitlines()] == ["owner__repo-1"]
    assert json.loads(lf.read_text()) == [{"messages": [{"role": "user", "content": "GOOD"}]}]   # still index-aligned
    report = json.loads(stats.read_text())
    assert report["count"] == 1 and report["token_lens"] == {"max": 9} and report["quality_gate"]["input"] == 2


def test_gate_refuses_misaligned_files(tmp_path):
    im, lf = tmp_path / "im.jsonl", tmp_path / "lf.json"
    im.write_text(json.dumps(conversation({"role": "assistant", "content": "Done."})) + "\n")
    lf.write_text("[]")
    proc = subprocess.run([sys.executable, str(TRACER / "scripts" / "sft_quality_gate.py"), "--im", str(im), "--lf", str(lf)],
                          text=True, capture_output=True)
    assert proc.returncode != 0 and "index-aligned" in proc.stderr
