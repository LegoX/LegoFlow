"""blocks/trainer/scripts/decision_windows.py: what the student is shown of a lesson, and what it is taught to say.

A lesson is a conversation; the Trainer sees token ids and, at each position, whether the model should have
produced that token. Only the teacher's actions are to be produced: the task, the tool results, the student's own
earlier part and the padding are input and nothing else. A window that would cut an action in half, or train an
edit without the evidence that led to it, is refused by name. These tests use a tokenizer that makes one token a
character.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "blocks" / "trainer" / "scripts" / "decision_windows.py"
spec = importlib.util.spec_from_file_location("decision_windows", SCRIPT)
assert spec is not None and spec.loader is not None
windows = importlib.util.module_from_spec(spec)
spec.loader.exec_module(windows)

TOOLS = [{"type": "function", "function": {"name": "write_file", "parameters": {"path": "string", "content": "string"}}}]


class Chars:
    """A tokenizer and a chat template in one: a token is a character, and a message is one block of text."""

    pad_id = 0

    def render(self, messages: list[dict], tools: list[dict] | None = None, add_generation_prompt: bool = False) -> str:
        if not messages:                      # as the real template refuses what it cannot render
            raise ValueError("Cannot apply chat template to an empty conversation")
        if not any(message.get("role") == "user" for message in messages):
            raise ValueError("No user query found in messages")
        text = f"TOOLS:{json.dumps(tools)}\n" if tools else ""
        for message in messages:
            body = json.dumps(message.get("tool_calls") if message.get("tool_calls") else message.get("content"))
            text += f"{message['role'][0].upper()}:{body}\n" + ("<|im_end|>\n" if message["role"] == "assistant" else "")
        return text + "A:" if add_generation_prompt else text

    def encode(self, text: str) -> list[int]:
        return [ord(character) for character in text]


def call(name: str, arguments: dict, identifier: str) -> dict:
    return {"role": "assistant", "content": None,
            "tool_calls": [{"id": identifier, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}]}


def tool(identifier: str, content: str) -> dict:
    return {"role": "tool", "tool_call_id": identifier, "content": content}


def lesson(content: str = "x = 3\n") -> list[dict]:
    """The task, the student's read, and the teacher's edit of what was read."""
    return [{"role": "system", "content": "Fix the repository."},
            {"role": "user", "content": "a.py adds wrongly."},
            call("shell", {"command": "cat a.py"}, "s1"), tool("s1", "x = 1\n"),                       # the student's part: 0 to 3
            call("write_file", {"path": "a.py", "content": content}, "t1"), tool("t1", "(no output)"),   # the teacher's: 4 to 5
            call("finish", {"summary": "done"}, "t2"), tool("t2", "")]


def test_the_teachers_actions_and_their_terminators_are_labelled_and_nothing_else() -> None:
    tokenizer = Chars()
    report = windows.decide(tokenizer, lesson(), TOOLS, cutoff_len=4096, boundary=4)
    assert report["rejected"] == [] and len(report["windows"]) == 2           # one window for each of the teacher's two actions
    first, second = report["windows"]
    assert len(first["input_ids"]) <= 4096
    assert [(span["index"], span["event"]) for span in first["spans"] if span["supervised"]] == [(4, "t1")]
    (edit,) = [span for span in first["spans"] if span["event"] == "t1"]
    labelled = list(range(edit["start"], edit["end"]))
    assert all(first["labels"][token] >= 0 for token in labelled)
    taught = "".join(chr(first["input_ids"][token]) for token in labelled)
    assert not taught.startswith("A:") and taught.endswith("<|im_end|>\n") and "write_file" in taught
    assert first["labels"].count(-100) == edit["start"]                       # the task, tools, prior history, and generation header are masked
    assert [span["event"] for span in second["spans"] if span["supervised"]] == ["t2"]
    (collated,) = windows.collate([first], pad_id=0)
    assert collated["labels"] == first["labels"] and collated["attention_mask"] == [1] * len(first["labels"])


def test_encode_record_supports_whole_trajectory_mask_history_false() -> None:
    tokenizer = Chars()
    messages = lesson()
    built = windows.encode_record(tokenizer, messages, TOOLS, cutoff_len=4096, mask_history=False)
    assistant_spans = [span for span in built["spans"] if span["role"] == "assistant"]
    assert len(assistant_spans) == 3 and all(span["supervised"] for span in assistant_spans)
    for span in assistant_spans:
        chunk = "".join(chr(built["input_ids"][pos]) for pos in range(span["start"], span["end"]))
        assert not chunk.startswith("A:")
        assert all(built["labels"][pos] == built["input_ids"][pos] for pos in range(span["start"], span["end"]))
    # Task and tool outputs stay masked even with mask_history=False.
    for span in built["spans"]:
        if span["role"] != "assistant":
            assert all(built["labels"][pos] == -100 for pos in range(span["start"], span["end"]))
    truncated = windows.encode_record(tokenizer, messages, TOOLS, cutoff_len=200, mask_history=False)
    assert len(truncated["input_ids"]) == len(truncated["labels"]) == 200


def test_an_edit_too_long_for_the_window_is_rejected_by_name() -> None:
    tokenizer = Chars()
    report = windows.decide(tokenizer, lesson(content="y" * 5000), TOOLS, cutoff_len=4096, boundary=4)
    assert [(item["event"], item["reason"]) for item in report["rejected"]] == [("t1", windows.TOO_LONG)]
    assert [span["event"] for window in report["windows"] for span in window["spans"] if span["supervised"]] == ["t2"]  # the finish still fits
    assert all(len(window["input_ids"]) <= 4096 for window in report["windows"])


def test_a_window_whose_evidence_fell_out_is_rejected_and_padding_is_taught_nothing() -> None:
    tokenizer = Chars()
    messages = lesson()
    messages[1] = {"role": "user", "content": "The calculator adds wrongly."}      # the task names no file
    messages[3] = tool("s1", "x = 1\n" + "noise " * 900)                       # the student's read is long, and is the evidence
    report = windows.decide(tokenizer, messages, TOOLS, cutoff_len=4096, boundary=4)
    reasons = {item["event"]: item["reason"] for item in report["rejected"]}
    assert reasons.get("t1") == windows.NO_EVIDENCE                         # what showed a.py no longer fits before the edit
    assert [span["event"] for span in report["windows"][0]["spans"] if span["supervised"]] == ["t2"]   # the finish still has its window
    packed = windows.collate([{"input_ids": [65, 66], "labels": [65, -100], "spans": []},
                              {"input_ids": [67], "labels": [67], "spans": []}], pad_id=0)
    assert packed[0]["input_ids"] == [65, 66] and packed[1]["input_ids"] == [67, 0]
    assert packed[1]["labels"] == [67, -100] and packed[1]["attention_mask"] == [1, 0]
    assert windows.decide(tokenizer, lesson(), TOOLS, 4096, boundary=None)["windows"][0]["labels"].count(-100) < \
        len(windows.decide(tokenizer, lesson(), TOOLS, 4096, boundary=4)["windows"][0]["labels"])  # no boundary: the student's call is taught too


def test_a_window_starts_with_a_call_never_with_a_result_whose_call_was_cut_out() -> None:
    """The longest run that fits may begin on a tool result whose call fell out. A chat template renders that as an
    answer before any call, so the run begins at the next call instead, and the result goes with its call."""
    tokenizer = Chars()
    messages = [{"role": "system", "content": "Fix the repository."},
                {"role": "user", "content": "a.py adds wrongly."},
                call("shell", {"command": "cat a.py"}, "s1"), tool("s1", "x = 1\n" + "noise " * 560),   # the long read
                call("shell", {"command": "cat a.py"}, "s2"), tool("s2", "x = 1\n"),                    # the short one
                {**call("write_file", {"path": "a.py", "content": "x = 3\n"}, "t1"), "overwrites": ["a.py"]}]
    task, boundary = messages[:2], 6                                               # only the edit is taught
    with_call = len(tokenizer.encode(tokenizer.render(task + messages[2:])))       # both reads fit
    report = windows.decide(tokenizer, messages, [], cutoff_len=with_call, boundary=boundary)
    (window,) = report["windows"]
    assert report["rejected"] == [] and [(s["index"], s["role"]) for s in window["spans"]] == [
        (0, "task"), (2, "assistant"), (3, "tool"), (4, "assistant"), (5, "tool"), (6, "assistant")]
    one_shorter = len(tokenizer.encode(tokenizer.render(task + messages[3:])))     # the long call fell out: its result is first
    report = windows.decide(tokenizer, messages, [], cutoff_len=one_shorter, boundary=boundary)
    (window,) = report["windows"]
    spans = window["spans"]
    assert report["rejected"] == [] and spans[1]["role"] == "assistant" and spans[1]["index"] == 4   # opens on a call
    assert [(s["index"], s["role"]) for s in spans] == [(0, "task"), (4, "assistant"), (5, "tool"), (6, "assistant")]
    assert len(window["input_ids"]) <= one_shorter and windows.target_of(window) == 6


def test_what_an_action_writes_is_taken_from_the_lesson_or_read_from_the_command() -> None:
    assert windows.edited_by(call("shell", {"command": "printf x > a.py && echo y >> b.txt && tee c.log <<< z"}, "c")) == [
        "a.py", "b.txt", "c.log"]
    assert windows.edited_by(call("shell", {"command": "pytest -q 2>&1 | tail -n 5"}, "c")) == []      # no redirect to a file
    assert windows.edited_by({**call("shell", {"command": "python fix.py"}, "c"), "edited": ["src/x.py", "README"]}) == [
        "README", "src/x.py"]
    messages = lesson()
    messages[4] = {**call("shell", {"command": "printf 'x = 3' > a.py"}, "t1"), "edited": ["a.py"]}
    report = windows.decide(Chars(), messages, [], cutoff_len=4096, boundary=4)
    assert report["rejected"] == [] and windows.edited_by(messages[4]) == ["a.py"]
    messages[1] = {"role": "user", "content": "The calculator adds wrongly."}       # the task names no file
    messages[2], messages[3] = call("shell", {"command": "ls"}, "s1"), tool("s1", "Makefile\n")   # a.py is named nowhere
    assert {item["event"] for item in windows.decide(Chars(), messages, [], 4096, 4)["rejected"]} == {"t1"}   # its evidence is gone


def test_arguments_given_as_a_json_string_are_read_as_the_mapping_they_encode() -> None:
    """The student's chat template reads a call's arguments as a mapping; a lesson that carries them as the JSON
    string an API answers in is still rendered, and one that is neither is refused by name."""
    string = call("shell", {"command": "cat a.py"}, "c")
    (message,) = windows.mapping_arguments([string])
    assert message["tool_calls"][0]["function"]["arguments"] == {"command": "cat a.py"} and message["role"] == "assistant"
    assert string["tool_calls"][0]["function"]["arguments"] == '{"command": "cat a.py"}'     # the lesson is left as it was
    broken = {"role": "assistant", "tool_calls": [{"id": "c", "type": "function", "function": {"name": "shell", "arguments": "cat a.py"}}]}
    for arguments in ("cat a.py", ["cat a.py"]):
        with pytest.raises(ValueError, match="neither a mapping nor JSON"):
            windows.mapping_arguments([{**broken, "tool_calls": [{**broken["tool_calls"][0], "function": {
                "name": "shell", "arguments": arguments}}]}])
    assert windows.mapping_arguments([{"role": "tool", "tool_call_id": "c", "content": "x = 1"}]) == [
        {"role": "tool", "tool_call_id": "c", "content": "x = 1"}]


def test_a_window_that_is_only_the_task_and_the_action_tells_a_new_file_from_one_overwritten() -> None:
    """A long earlier message is left out rather than making the window start without the task. What is left must
    still justify the action: a file the action overwrites has to have been shown inside the window, a file it
    makes anew may be named by the task alone."""
    messages = lesson()
    messages[3] = tool("s1", "x = 1\n" + "noise " * 900)               # the read's result no longer fits before the edit
    report = windows.decide(Chars(), messages, TOOLS, cutoff_len=4096, boundary=4)
    assert [(item["event"], item["reason"]) for item in report["rejected"]] == [("t1", windows.NO_EVIDENCE)]
    messages[4] = {**messages[4], "overwrites": []}                     # the same action on a file that was not there
    report = windows.decide(Chars(), messages, TOOLS, cutoff_len=4096, boundary=4)
    window = report["windows"][0]
    assert report["rejected"] == [] and [span["role"] for span in window["spans"]] == ["task", "assistant"]
    assert [(span["index"], span["in_window"]) for span in window["spans"]] == [(0, 0), (4, 2)]   # the conversation is not renumbered
    assert windows.target_of(window) == 4 and messages[windows.target_of(window)]["tool_calls"][0]["id"] == "t1"
    assert windows.edited_by(call("shell", {"command": "cat a.py > /dev/null; echo x 2> /dev/stderr"}, "c")) == []
    assert windows.edited_by(call("shell", {"command": "cat > /tmp/patch.py; python -c 'if n > 0 and x: pass'; echo > out/$f.ts"}, "c")) == []


def test_search_tool_output_naming_edited_file_satisfies_evidence_while_unseen_file_fails() -> None:
    search_call = call("shell", {"command": "grep -rn 'add(' src/"}, "s1")
    search_tool = tool("s1", "src/math/calc.py:12:def add(a, b):\n")
    edit_call = {**call("shell", {"command": "python3 -c \"open('src/math/calc.py','w').write('ok')\""}, "t1"),
                 "edited": ["src/math/calc.py"], "overwrites": ["src/math/calc.py"]}
    messages = [{"role": "system", "content": "Fix."},
                {"role": "user", "content": "Addition is wrong."},
                search_call, search_tool, edit_call]
    ok_report = windows.decide(Chars(), messages, TOOLS, cutoff_len=4096, boundary=4)
    assert ok_report["rejected"] == [] and len(ok_report["windows"]) == 1

    # Editing an untouched path never named in calls, outputs, or task still rejects with NO_EVIDENCE.
    unseen_edit = {**call("shell", {"command": "echo x > src/math/other.py"}, "t2"),
                   "edited": ["src/math/other.py"], "overwrites": ["src/math/other.py"]}
    bad_messages = [{"role": "system", "content": "Fix."},
                    {"role": "user", "content": "Addition is wrong."},
                    search_call, search_tool, unseen_edit]
    bad_report = windows.decide(Chars(), bad_messages, TOOLS, cutoff_len=4096, boundary=4)
    assert [(item["event"], item["reason"]) for item in bad_report["rejected"]] == [("t2", windows.NO_EVIDENCE)]
    assert windows.edited_by({**call("shell", {"command": "true"}, "c"), "tool_calls": [{"id": "c", "type": "function", "function": {
        "name": "shell", "arguments": {"command": "printf x > b.py"}}}]}) == ["b.py"]                # arguments as a mapping
    assert windows.overwritten_by(call("write_file", {"path": "a.py", "content": "x"}, "c")) == ["a.py"]   # not said: taken as there


def test_subdir_cd_dir_listing_and_new_file_stem_evidence() -> None:
    cd_call = call("shell", {"command": "cd /app/src/elf && sed -n '1,20p' elf.go"}, "s1")
    cd_out = tool("s1", "package elf\n")
    cd_edit = {**call("shell", {"command": "cd /app/src/elf && echo '// ok' >> elf.go"}, "t1"),
               "edited": ["elf/elf.go"], "overwrites": ["elf/elf.go"]}
    msgs = [{"role": "system", "content": "Fix."}, {"role": "user", "content": "Fix bug."}, cd_call, cd_out, cd_edit]
    assert windows.decide(Chars(), msgs, TOOLS, cutoff_len=4096, boundary=4)["rejected"] == []

    ls_call = call("shell", {"command": "ls gateway/types"}, "s1")
    ls_out = tool("s1", "readconfig.go\nproxy_client.go\n")
    ls_edit = {**call("shell", {"command": "python3 fix.py"}, "t1"),
               "edited": ["gateway/types/readconfig.go"], "overwrites": ["gateway/types/readconfig.go"]}
    msgs_ls = [{"role": "system", "content": "Fix."}, {"role": "user", "content": "Fix timeout."}, ls_call, ls_out, ls_edit]
    assert windows.decide(Chars(), msgs_ls, TOOLS, cutoff_len=4096, boundary=4)["rejected"] == []

    unseen = {**call("shell", {"command": "echo '// bad' > elf/other.go"}, "t2"),
              "edited": ["elf/other.go"], "overwrites": ["elf/other.go"]}
    msgs_unseen = [{"role": "system", "content": "Fix."}, {"role": "user", "content": "Fix bug."}, cd_call, cd_out, unseen]
    assert windows.decide(Chars(), msgs_unseen, TOOLS, cutoff_len=4096, boundary=4)["rejected"][0]["reason"] == windows.NO_EVIDENCE

    for path, prompt in [("src/plugin/isToday/index.js", "Add Day.js plugin `isToday`."),
                         ("health/health.go", "Add a Health check package.")]:
        new_edit = {**call("shell", {"command": f"cat > {path}"}, "t1"), "edited": [path], "overwrites": []}
        msgs_new = [{"role": "system", "content": "Fix."}, {"role": "user", "content": prompt}, new_edit]
        assert windows.decide(Chars(), msgs_new, TOOLS, cutoff_len=4096, boundary=2)["rejected"] == []
        ow_edit = {**call("shell", {"command": f"cat > {path}"}, "t1"), "edited": [path], "overwrites": [path]}
        msgs_ow = [{"role": "system", "content": "Fix."}, {"role": "user", "content": prompt}, ow_edit]
        assert windows.decide(Chars(), msgs_ow, TOOLS, cutoff_len=4096, boundary=2)["rejected"][0]["reason"] == windows.NO_EVIDENCE


def test_pin_and_fit_recovers_earlier_evidence_and_still_rejects_oversized_or_unseen() -> None:
    """When intermediate turns push the original file read past cutoff_len, pin_and_fit retains that evidence pair."""
    tokenizer = Chars()
    messages = [
        {"role": "system", "content": "Fix."},
        {"role": "user", "content": "Fix calc bug."},
        call("shell", {"command": "cat pkg/calc.py"}, "s1"),
        tool("s1", "def add(a, b):\n    return a - b\n"),
        call("shell", {"command": "cat docs/big1.txt"}, "s2"),
        tool("s2", "noise1 " * 260),
        call("shell", {"command": "cat docs/big2.txt"}, "s3"),
        tool("s3", "noise2 " * 260),
        {**call("write_file", {"path": "pkg/calc.py", "content": "def add(a, b):\n    return a + b\n"}, "t1"),
         "edited": ["pkg/calc.py"], "overwrites": ["pkg/calc.py"]},
    ]
    report = windows.decide(tokenizer, messages, TOOLS, cutoff_len=2400, boundary=8)
    assert report["rejected"] == [] and len(report["windows"]) == 1
    win = report["windows"][0]
    indices = [s["index"] for s in win["spans"] if s["role"] != "task"]
    assert 2 in indices and 3 in indices and 8 in indices and len(win["input_ids"]) <= 2400

    # Unseen file still fails NO_EVIDENCE.
    unseen = list(messages)
    unseen[-1] = {**call("write_file", {"path": "pkg/other.py", "content": "x = 1\n"}, "t1"),
                  "edited": ["pkg/other.py"], "overwrites": ["pkg/other.py"]}
    bad = windows.decide(tokenizer, unseen, TOOLS, cutoff_len=2400, boundary=8)
    assert bad["rejected"] and bad["rejected"][0]["reason"] == windows.NO_EVIDENCE

    # Oversized evidence pair that does not fit even alone with task + action still rejects NO_EVIDENCE.
    oversized = list(messages)
    oversized[3] = tool("s1", "def add(a, b):\n" + "long " * 700)
    bad2 = windows.decide(tokenizer, oversized, TOOLS, cutoff_len=2400, boundary=8)
    assert bad2["rejected"] and bad2["rejected"][0]["reason"] == windows.NO_EVIDENCE


def test_encode_dense_episode_preserves_turns_bounds_labels_and_rejects_oversized_prefix() -> None:
    tok = Chars()
    messages = [
        {"role": "system", "content": "Fix."},
        {"role": "user", "content": "Fix pkg/calc.py."},
        call("view_file", {"path": "pkg/calc.py"}, "c1"),
        tool("c1", "def add(a, b): return a - b"),
        {**call("str_replace", {"path": "pkg/calc.py", "old_str": "a - b", "new_str": "a * b"}, "c2"), "edited": ["pkg/calc.py"]},
        tool("c2", "updated"),
        call("shell", {"command": "pytest -q"}, "c3"),
        tool("c3", "FAILED"),
        {**call("str_replace", {"path": "pkg/calc.py", "old_str": "a * b", "new_str": "a + b"}, "c4"), "edited": ["pkg/calc.py"]},
        tool("c4", "updated"),
        call("finish", {}, "c5"),
        tool("c5", ""),
    ]
    # Dead-end failed edit at index 4 stays in context masked; clean read (2), diag shell (6), recovery edit (8), finish (10) supervised.
    full = windows.encode_dense_episode(tok, messages, TOOLS, cutoff_len=4096, supervised_turns={2, 6, 8, 10})
    sup_indices = [s["index"] for s in full["spans"] if s.get("supervised")]
    assert sup_indices == [2, 6, 8, 10] and full["truncated"] is False
    c2_span = next(s for s in full["spans"] if s["index"] == 4)
    assert all(v == -100 for v in full["labels"][c2_span["start"]:c2_span["end"]])

    # Cutting between c3 and c4 drops tail cleanly at a complete turn boundary (after tool c3 at index 7).
    upto_c3_len = len(tok.encode(tok.render(windows.mapping_arguments(messages[:8]), TOOLS, add_generation_prompt=False)))
    trunc = windows.encode_dense_episode(tok, messages, TOOLS, cutoff_len=upto_c3_len + 10, supervised_turns={2, 6, 8, 10})
    assert trunc["truncated"] is True and len(trunc["input_ids"]) <= upto_c3_len + 10
    assert [s["index"] for s in trunc["spans"] if s.get("supervised")] == [2, 6]

    # Tight max_supervised_tokens trims non-edit turns (c1=2, c3=6) first while preserving edits & final supervised turn.
    capped = windows.encode_dense_episode(tok, messages, TOOLS, cutoff_len=4096, supervised_turns={2, 6, 8, 10}, max_supervised_tokens=160)
    capped_sup = [s["index"] for s in capped["spans"] if s.get("supervised")]
    assert sum(1 for v in capped["labels"] if v != -100) <= 160
    assert 8 in capped_sup or 10 in capped_sup
    assert 2 not in capped_sup

    # Prefix exceeding cutoff_len before the first supervised turn rejects loudly.
    with pytest.raises(ValueError, match="exceeds cutoff_len"):
        windows.encode_dense_episode(tok, messages, TOOLS, cutoff_len=120, supervised_turns={2, 6, 8, 10})

