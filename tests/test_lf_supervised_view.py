"""scripts/lf_supervised_view.py: what the Trainer's preprocessing actually keeps of an SFT record.

LLaMA-Factory encodes a conversation turn by turn from its first turn and stops at cutoff_len, so a
solved trajectory longer than the cutoff loses its ending: the repair. These tests pin a port of that
encoder (sharegpt conversion, the qwen3_5 template, the turn-budget allocator) on a tokenizer of one
token per character, so every count can be followed by hand.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("lf_supervised_view", ROOT / "scripts" / "lf_supervised_view.py")
view = importlib.util.module_from_spec(spec)
sys.modules.setdefault(spec.name, view)
spec.loader.exec_module(view)


class CharTokenizer:
    """One token per character; offsets are the characters' spans."""

    def __call__(self, text, add_special_tokens=False, return_offsets_mapping=False):
        out = {"input_ids": [ord(c) for c in text]}
        if return_offsets_mapping:
            out["offset_mapping"] = [(i, i + 1) for i in range(len(text))]
        return out

    def encode(self, text, add_special_tokens=False):
        return [ord(c) for c in text]


THOUGHT = "<think>\n\n</think>\n\n"


def test_the_budget_allocator_keeps_a_short_answer_whole_and_cuts_what_is_around_it():
    assert view.infer_seqlen(100, 10, 50) == (40, 10)     # short answer: the prompt gives way
    assert view.infer_seqlen(10, 100, 50) == (10, 40)     # short prompt: the answer is cut
    assert view.infer_seqlen(100, 100, 50) == (25, 25)    # both long: split evenly
    assert view.infer_seqlen(3, 4, 50) == (3, 4)          # room to spare


def test_a_record_is_split_into_system_prompt_and_last_answer_like_the_trainer_does():
    messages = [{"role": "system", "content": "S"}, {"role": "user", "content": "q1"}, {"role": "assistant", "content": "a1"},
                {"role": "user", "content": "q2"}, {"role": "assistant", "content": "a2"}]
    assert view.split_sharegpt(messages) == ("S", messages[1:4], [messages[4]])
    assert view.split_sharegpt(messages[1:]) == ("", messages[1:4], [messages[4]])        # no system message


@pytest.mark.parametrize("broken", [
    [{"role": "system", "content": "S"}, {"role": "user", "content": "q"}, {"role": "assistant", "content": "a"}, {"role": "user", "content": "tool"}],
    [{"role": "system", "content": "S"}, {"role": "assistant", "content": "a"}, {"role": "user", "content": "q"}],
])
def test_a_record_the_trainer_would_drop_is_reported_as_such(broken):
    assert view.split_sharegpt(broken) is None


def test_each_turn_is_a_masked_prompt_and_a_supervised_answer_in_the_qwen3_5_format():
    prompt = [{"role": "user", "content": "q1"}, {"role": "assistant", "content": "<think>t</think>a1"}, {"role": "user", "content": "q2"}]
    response = [{"role": "assistant", "content": "<think>t</think>a2"}]
    pairs = view.encode_turns(CharTokenizer(), prompt, response, "S")
    tok = CharTokenizer()
    assert pairs[0] == (tok.encode("<|im_start|>system\nS<|im_end|>\n") + tok.encode("<|im_start|>user\nq1<|im_end|>\n<|im_start|>assistant\n"),
                        tok.encode("<think>t</think>a1<|im_end|>\n"))
    assert pairs[1] == (tok.encode("<|im_start|>user\nq2<|im_end|>\n<|im_start|>assistant\n"), tok.encode("<think>t</think>a2<|im_end|>\n"))


def test_an_answer_without_a_thought_gets_an_empty_one_in_front_of_it():
    prompt = [{"role": "user", "content": "q"}]
    pairs = view.encode_turns(CharTokenizer(), prompt, [{"role": "assistant", "content": "a"}], "")
    assert pairs[0][1] == CharTokenizer().encode(THOUGHT + "a<|im_end|>\n")


def test_turns_are_kept_from_the_start_until_the_cutoff_and_the_rest_is_dropped():
    pairs = [([1] * 6, [2] * 4), ([3] * 10, [4] * 10), ([5] * 4, [6] * 4)]
    input_ids, labels, turns = view.cut_turns(pairs, cutoff_len=12)
    assert len(input_ids) == 12 == len(labels)
    assert [(t["kept_source"], t["kept_target"]) for t in turns] == [(6, 4), (1, 1), (0, 0)]
    assert labels == [-100] * 6 + [2] * 4 + [-100] + [4]


def test_the_view_says_which_part_of_each_answer_is_supervised():
    messages = [{"role": "system", "content": "S"}, {"role": "user", "content": "hello"},
                {"role": "assistant", "content": "<think>t</think>EDIT1"}, {"role": "user", "content": "world"},
                {"role": "assistant", "content": "<think>t</think>EDIT2"}]
    whole = view.supervised_view(CharTokenizer(), messages, cutoff_len=10_000)
    assert [a["supervised_chars"] for a in whole["answers"]] == [len("<think>t</think>EDIT1")] * 2
    assert whole["kept_tokens"] == whole["total_tokens"]

    # six tokens left at the second turn: with both its prompt and its answer longer than that,
    # the allocator splits them evenly and the answer keeps two characters
    cutoff = sum(len(p) + len(t) for p, t in whole["pairs"][:1]) + 6
    cut = view.supervised_view(CharTokenizer(), messages, cutoff_len=cutoff)
    assert [a["supervised_chars"] for a in cut["answers"]] == [len("<think>t</think>EDIT1"), 2]
    assert cut["answers"][1]["supervised_until"] == 2 and cut["kept_tokens"] <= cutoff


def test_tool_calls_are_found_and_the_ones_that_rewrite_files_are_told_from_the_rest():
    text = ("<think>look</think>\n<tool_call>\n<function=Read>\n<parameter=file_path>a.c</parameter>\n</function>\n</tool_call>\n"
            "<tool_call>\n<function=Edit>\n<parameter=old_string>x</parameter>\n<parameter=new_string>y</parameter>\n</function>\n</tool_call>\n"
            "<tool_call>\n<function=Bash>\n<parameter=command>sed -i 's/x/y/' a.c</parameter>\n</function>\n</tool_call>\n"
            "<tool_call>\n<function=Bash>\n<parameter=command>make test</parameter>\n</function>\n</tool_call>")
    calls = view.parse_tool_calls(text)
    assert [(c["name"], c["writes"]) for c in calls] == [("Read", False), ("Edit", True), ("Bash", True), ("Bash", False)]
    assert [text[c["start"]:c["end"]].startswith("<tool_call>") and text[c["start"]:c["end"]].endswith("</tool_call>") for c in calls] == [True] * 4
    assert view.parse_tool_calls("<tool_call>\n<function=edit>\n<parameter=path>a</parameter>\n</function>\n</tool_call>")[0]["writes"]


    def call(name, **parameters):
        return {"name": name, "parameters": parameters}

    # applying a patch file changes files but authors nothing; a heredoc written by the agent does both
    applied = call("Bash", command="cd /app && git apply /tmp/solution.patch")
    heredoc = call("bash", command="cat > f.c <<'EOF'\nint b;\nEOF")
    assert view.call_writes_file(applied["name"], applied["parameters"]) and not view.authors_content(applied)
    assert view.call_writes_file(heredoc["name"], heredoc["parameters"]) and view.authors_content(heredoc)
    assert view.authors_content(call("Edit", file_path="f.c")) and not view.authors_content(call("Read", file_path="f.c"))


def test_a_call_survives_only_when_its_last_character_is_still_supervised():
    text = "<think>t</think>" + "<tool_call>\n<function=Edit>\n<parameter=new_string>y</parameter>\n</function>\n</tool_call>" * 2
    messages = [{"role": "system", "content": "S"}, {"role": "user", "content": "q"}, {"role": "assistant", "content": text}]
    whole = view.supervised_view(CharTokenizer(), messages, cutoff_len=10_000)
    assert [c["survives"] for c in whole["answers"][0]["calls"]] == [True, True]
    cut = view.supervised_view(CharTokenizer(), messages, cutoff_len=whole["answers"][0]["start_token"] + len("<think>t</think>") + 20)
    assert [c["survives"] for c in cut["answers"][0]["calls"]] == [False, False]
    first_ends = len("<think>t</think>") + len("<tool_call>\n<function=Edit>\n<parameter=new_string>y</parameter>\n</function>\n</tool_call>")
    cut = view.supervised_view(CharTokenizer(), messages, cutoff_len=whole["answers"][0]["start_token"] + first_ends + 3)
    assert [c["survives"] for c in cut["answers"][0]["calls"]] == [True, False]


def test_the_score_is_half_for_the_last_edit_and_half_for_the_share_of_edits():
    calls = [{"survives": True}, {"survives": True}, {"survives": False}]
    assert view.survival_score(calls) == pytest.approx(0.5 * 2 / 3)            # the last one is lost
    assert view.survival_score([{"survives": True}, {"survives": False}]) == pytest.approx(0.25)
    assert view.survival_score([]) is None                                  # nothing to judge: unknown
    assert view.decision(0.9) == "build_on" and view.decision(0.6) == "use" and view.decision(0.2) == "regenerate" and view.decision(None) == "unknown"


def test_a_repeated_tool_output_is_replaced_by_a_reference_to_its_first_occurrence():
    long_output = "x" * 600
    messages = [{"role": "system", "content": "S"}, {"role": "user", "content": "q"},
                {"role": "assistant", "content": "a1"}, {"role": "user", "content": f"<tool_response>\n{long_output}\n</tool_response>"},
                {"role": "assistant", "content": "a2"}, {"role": "user", "content": f"<tool_response>\n{long_output}\n</tool_response>"},
                {"role": "assistant", "content": "a3"}, {"role": "user", "content": "<tool_response>\nshort\n</tool_response>"},
                {"role": "assistant", "content": "a4"}, {"role": "user", "content": "<tool_response>\ny\n</tool_response>"}]
    repaired, collapsed = view.collapse_repeated_tool_outputs(messages, min_chars=200)
    assert collapsed == 1 and len(repaired) == len(messages)
    assert repaired[3] == messages[3] and repaired[7] == messages[7] and repaired[9] == messages[9]
    reference = repaired[5]["content"]
    assert reference.startswith("<tool_response>\n") and reference.endswith("\n</tool_response>") and long_output not in reference
    assert "message 3" in reference and view.digest(long_output) in reference
    assert [m for i, m in enumerate(repaired) if i not in (5,)] == [m for i, m in enumerate(messages) if i not in (5,)]


def a_record(units: int, answer: str = "ANSWER", size: int = 20) -> list[dict]:
    """system, task, then `units` pairs of an answer and the tool output that followed it, then a last answer."""
    messages = [{"role": "system", "content": "SYS"}, {"role": "user", "content": "TASK"}]
    for i in range(units):
        messages += [{"role": "assistant", "content": f"<think>t</think>{answer}{i}"}, {"role": "user", "content": "<tool_response>\n" + "o" * size + f"{i}\n</tool_response>"}]
    return messages + [{"role": "assistant", "content": "<think>t</think>LAST"}]


def test_the_tail_window_drops_the_earliest_turns_and_keeps_the_task_and_everything_after_them():
    messages = a_record(units=3)                       # SYS, TASK, answer, output, answer, output, answer, output, LAST
    expected = [messages[0], {**messages[1], "content": "TASK\n\n" + messages[5]["content"]}, *messages[6:]]
    cutoff = view.supervised_view(CharTokenizer(), expected, cutoff_len=10_000)["total_tokens"]
    repaired, dropped = view.tail_window(CharTokenizer(), messages, cutoff_len=cutoff)
    assert dropped == 2 and repaired == expected       # the task, then the output the first kept answer was written after
    after = view.supervised_view(CharTokenizer(), repaired, cutoff_len=cutoff)
    assert after["kept_tokens"] == after["total_tokens"] == cutoff
    wider = [messages[0], {**messages[1], "content": "TASK\n\n" + messages[3]["content"]}, *messages[4:]]
    assert view.supervised_view(CharTokenizer(), wider, cutoff_len=10_000)["total_tokens"] > cutoff      # one more pair would not fit


def test_the_tail_window_keeps_every_pair_that_fits_not_only_the_last_one():
    messages = a_record(units=4)
    everything = view.supervised_view(CharTokenizer(), messages, cutoff_len=10_000)["total_tokens"]
    cutoff = everything - 10                                     # one pair of turns too many to fit
    repaired, dropped = view.tail_window(CharTokenizer(), messages, cutoff_len=cutoff)
    assert dropped == 1 and len(repaired) == len(messages) - 2
    assert repaired[-4:] == messages[-4:] and repaired[1]["content"].startswith("TASK\n\n")


def test_a_record_that_already_fits_is_left_as_it_is():
    messages = a_record(units=3)
    repaired, dropped = view.tail_window(CharTokenizer(), messages, cutoff_len=10_000)
    assert dropped == 0 and repaired == messages


def test_an_empty_final_patch_and_commands_that_mine_the_history_are_recognised():
    assert view.empty_patch("") and view.empty_patch("\n\n") and not view.empty_patch("--- a/x\n+++ b/x\n")
    mined = {"name": "Bash", "parameters": {"command": "cd /app && git diff 7f5ebcd1 5b9acdcf > /tmp/solution.patch && git apply /tmp/solution.patch"}}
    looked = {"name": "Bash", "parameters": {"command": "cd /app/src && git diff b9f175172 HEAD -- lib/http3/server.c > /tmp/h3diff.txt; wc -l /tmp/h3diff.txt"}}
    harmless = {"name": "Bash", "parameters": {"command": "git log --oneline -5 && git status && git diff --stat"}}
    assert view.leak_signals([mined]) == ["history_patch", "history_apply"]
    assert view.leak_signals([looked]) == ["history_patch"]
    assert view.leak_signals([harmless]) == []


def test_the_decision_names_the_cheapest_step_that_makes_the_record_usable():
    fitting = view.decide(CharTokenizer(), a_record(units=2), cutoff_len=10_000)
    assert (fitting["action"], fitting["reason"]) == ("use", "every edit survives the Trainer's preprocessing")

    rescued = view.decide(CharTokenizer(), a_record(units=6, answer="EDIT", size=200), cutoff_len=900)
    assert rescued["action"] == "repair" and rescued["repair"] == "tail_window" and rescued["dropped"] == 5
    assert rescued["after"]["kept_tokens"] == rescued["after"]["total_tokens"] <= 900

    hopeless = view.decide(CharTokenizer(), a_record(units=6, answer="EDIT", size=200), cutoff_len=60)
    assert hopeless["action"] == "regenerate" and "do not fit" in hopeless["reason"]


def test_the_overlap_with_the_reference_solution_counts_the_lines_the_agent_added():
    reference = "--- a/x.c\n+++ b/x.c\n@@ -1,2 +1,3 @@\n int a;\n+int b;\n+int c;\n"
    same = "--- a/x.c\n+++ b/x.c\n@@ -1,2 +1,3 @@\n int a;\n+int b;\n+  int c;  \n"
    other = "--- a/y.c\n+++ b/y.c\n@@ -1 +1,2 @@\n+int q;\n+int r;\n"
    assert view.patch_overlap(same, reference) == 1.0                      # the same lines, whatever their indentation
    assert view.patch_overlap(other, reference) == 0.0
    assert view.patch_overlap("", reference) is None                        # nothing was added: no overlap to speak of
    assert view.reference_lines(reference) == ["int b;", "int c;"]


def test_integrity_names_why_a_solved_record_cannot_be_trusted():
    edit = {"name": "edit", "parameters": {"path": "x.c"}, "writes": True}
    applied = [{"name": "Bash", "parameters": {"command": "git apply /tmp/solution.patch"}}]
    looked = [{"name": "Bash", "parameters": {"command": "git diff b9f175172 HEAD -- x.c > /tmp/d.txt; cat /tmp/d.txt"}}]
    assert view.integrity([], "", "") == ["noop_solve"]                            # passed without changing a file
    assert view.integrity([edit], "", "") == ["patch_missing"]                      # files were edited but the final patch is empty
    assert view.integrity(applied, "+int b;\n", "+int b;\n") == ["leaked_solution"]
    assert view.integrity([], "+int b;\n", "+int b;\n") == ["leaked_solution"]     # a fix that nobody wrote
    assert view.integrity(looked, "+int b;\n", "+int z;\n") == []                  # reading the history is not taking the fix
    assert view.integrity([edit], "+int b;\n", "+int z;\n") == []


def test_a_fix_that_matches_the_reference_is_not_a_leak_when_the_agent_wrote_it():
    """A task whose tests pin the implementation gets the same code from every model. Four solves of one
    such task matched the reference at 90-100% and each was written with edit calls."""
    written = [{"name": "Edit", "parameters": {"file_path": "x.c"}, "writes": True}] * 3
    same = "+int b;\n+int c;\n+int d;\n"
    assert view.integrity(written, same, same) == []
    assert view.integrity([], "", "", ) == ["noop_solve"] and view.integrity(written, "", "") == ["patch_missing"]


def test_the_admission_table_joins_each_record_with_its_trial_and_its_task(tmp_path):
    job, tasks = tmp_path / "jobs" / "j1", tmp_path / "tasks"
    for name, patch in (("owner__repo-1", ""), ("owner__repo-2", "+int b;\n"), ("owner__repo-3", "+int b;\n")):
        trial = job / f"{name}__abcdef1" / "artifacts"
        trial.mkdir(parents=True)
        (trial / "predict_patch.diff").write_text(patch)
        (trial.parent / "result.json").write_text(json.dumps({"task_name": name, "verifier_result": {"rewards": {"reward": 1.0}}}))
        solution = tasks / name / "solution"
        solution.mkdir(parents=True)
        (solution / "fix.patch").write_text("+int z;\n" if name.endswith("3") else "+int b;\n")
    records = [{"messages": a_record(units=1), "_instance_id": name, "_agent_type": "claudecode", "_score": {"composite_score": 0.5}}
               for name in ("owner__repo-1", "owner__repo-2", "owner__repo-3")]
    table = view.admission_table(CharTokenizer(), records, cutoff_len=10_000, job_dir=job, tasks_dir=tasks)
    assert [(row["instance"], row["action"], row["reason"]) for row in table] == [
        ("owner__repo-1", "reject", "noop_solve"),
        ("owner__repo-2", "reject", "leaked_solution"),
        ("owner__repo-3", "use", "every edit survives the Trainer's preprocessing")]
    assert table[2]["rule_score"] == {"composite_score": 0.5, "fec_score": None, "dpi_score": None, "scp_score": None, "tvr_score": None}   # the existing score, for comparison
    assert view.admission_table(CharTokenizer(), records, cutoff_len=10_000)[2]["action"] == "use"    # without trial directories no integrity check is possible
    assert "integrity" not in view.admission_table(CharTokenizer(), records, cutoff_len=10_000)[2]


def test_records_are_joined_to_trials_by_task_name_harbor_truncates_the_directory_name(tmp_path):
    job = tmp_path / "jobs" / "j1"
    name = "oneapi-src__unified-memory-framework-429"
    trial = job / f"{name[:30]}__Vp9n3kg" / "artifacts"
    trial.mkdir(parents=True)
    (trial / "predict_patch.diff").write_text("+int b;\n")
    (trial.parent / "result.json").write_text(json.dumps({"task_name": name, "verifier_result": {"rewards": {"reward": 1.0}}}))
    record = {"messages": a_record(units=1), "_instance_id": name, "_agent_type": "opencode", "_score": {}}
    row = view.admission_table(CharTokenizer(), [record], cutoff_len=10_000, job_dir=job)[0]
    assert row["final_patch_bytes"] == len("+int b;\n") and row["action"] == "use"


def test_admitting_a_table_keeps_what_can_be_used_swaps_in_the_repair_and_drops_the_rest():
    good = {"messages": a_record(units=1), "_instance_id": "owner__repo-1", "_score": {"composite_score": 0.9}, "_agent_type": "claudecode"}
    long = {"messages": a_record(units=6, answer="EDIT", size=200), "_instance_id": "owner__repo-2", "_score": {"composite_score": 0.8}, "_agent_type": "claudecode"}
    bad = {"messages": a_record(units=1), "_instance_id": "owner__repo-3", "_score": {"composite_score": 0.7}, "_agent_type": "opencode"}
    records = [good, long, bad]
    table = view.admission_table(CharTokenizer(), records, cutoff_len=900)
    table[2].update(action="reject", reason="noop_solve")
    admitted, summary = view.admit(records, table, CharTokenizer(), cutoff_len=900)
    assert [record["_instance_id"] for record in admitted] == ["owner__repo-1", "owner__repo-2"]
    assert admitted[0] is good                                            # a record that is used is passed on untouched
    assert admitted[1]["messages"] != long["messages"] and len(admitted[1]["messages"]) == len(long["messages"]) - 10
    assert admitted[1]["_score"] == long["_score"] and admitted[1]["_agent_type"] == "claudecode"
    assert admitted[1]["_admission"]["repair"] == "tail_window" and admitted[1]["_admission"]["dropped_pairs"] == 5
    assert admitted[1]["_admission"]["parent_sha256"] == view.digest(json.dumps(long["messages"], sort_keys=True))
    assert summary == {"input": 3, "use": 1, "repair": 1, "reject": 1, "regenerate": 0}


def a_transcript(trial: Path, calls: list[tuple[str, dict]], failed: set[int] = frozenset()) -> None:
    """A Claude Code transcript: one JSON line per event; tool calls are blocks of assistant messages.
    The calls in `failed` came back with an error."""
    (trial / "agent").mkdir(parents=True)
    lines = [json.dumps({"type": "system", "text": "x"})]
    lines += [json.dumps({"type": "assistant", "message": {"content": [
        {"type": "thinking", "thinking": "hmm"}, {"type": "tool_use", "id": f"toolu_{index:02d}", "name": name, "input": input_}]}})
        for index, (name, input_) in enumerate(calls)]
    lines += [json.dumps({"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": f"toolu_{index:02d}", "content": "<tool_use_error>File has not been read yet." if index in failed else "ok",
         **({"is_error": True} if index in failed else {})} for index in range(len(calls))]}}),
        json.dumps({"type": "assistant", "message": {"content": "plain text, not a list"}}),
        json.dumps({"type": "result", "subtype": "success"})]
    (trial / "agent" / "claude-code.txt").write_text("{not json at all\n" + "\n".join(lines) + "\n")


def test_tool_calls_are_read_from_a_claude_code_trial_transcript(tmp_path):
    trial = tmp_path / "task__abcdef1"
    a_transcript(trial, [("Read", {"file_path": "a.c"}), ("Edit", {"file_path": "a.c", "old_string": "x", "new_string": "y"}),
                         ("Bash", {"command": "sed -i s/x/y/ a.c"}), ("Bash", {"command": "make test"})])
    calls = view.transcript_calls(trial)
    assert [(c["name"], c["writes"]) for c in calls] == [("Read", False), ("Edit", True), ("Bash", True), ("Bash", False)]


def test_a_solved_trial_is_judged_from_its_own_files(tmp_path):
    mined = tmp_path / "task-a__abcdef1"
    a_transcript(mined, [("Bash", {"command": "ls"}), ("Bash", {"command": "git diff 7f5ebcd1 5b9acdcf > /tmp/s.patch && git apply /tmp/s.patch"})])
    (mined / "artifacts").mkdir()
    (mined / "artifacts" / "predict_patch.diff").write_text("+int a;\n+int b;\n")
    (mined / "result.json").write_text(json.dumps({"task_name": "task-a", "verifier_result": {"rewards": {"reward": 1.0}}}))
    written = tmp_path / "task-b__ghijkl2"
    a_transcript(written, [("Edit", {"file_path": "x.c", "old_string": "int z;", "new_string": "int a;\nint b;"})])
    (written / "artifacts").mkdir()
    (written / "artifacts" / "predict_patch.diff").write_text("+int a;\n+int b;\n")
    (written / "result.json").write_text(json.dumps({"task_name": "task-b", "verifier_result": {"rewards": {"reward": 1.0}}}))
    reference = "+int a;\n+int b;\n"
    assert view.trial_integrity(mined, reference)["problems"] == ["leaked_solution"]
    assert view.trial_integrity(written, reference)["problems"] == []
    failed = tmp_path / "task-c__ijklmn3"
    a_transcript(failed, [("Bash", {"command": "ls"})])
    (failed / "result.json").write_text(json.dumps({"task_name": "task-c", "verifier_result": {"rewards": {"reward": 0.0}}}))
    assert view.trial_integrity(failed, reference)["solved"] is False
    assert view.trial_integrity(written, None)["reference_overlap"] is None            # no reference on disk: no overlap to report


def test_tool_calls_of_other_scaffolds_are_read_from_the_neutral_trajectory_file(tmp_path):
    """OpenCode trials have no Claude Code transcript; Harbor's own trajectory file has every scaffold's calls."""
    trial = tmp_path / "task__abcdef1"
    (trial / "agent").mkdir(parents=True)
    steps = [{"step_id": "1", "source": "agent", "tool_calls": [
        {"tool_call_id": "c1", "function_name": "read", "arguments": {"filePath": "a.c"}},
        {"tool_call_id": "c2", "function_name": "bash", "arguments": {"command": "git apply /tmp/solution.patch"}}]},
        {"step_id": "2", "source": "agent", "message": "(tool use)", "tool_calls": "not a list"},
        {"step_id": "3", "source": "agent", "tool_calls": [{"tool_call_id": "c3", "function_name": "edit", "arguments": {"filePath": "a.c"}}]}]
    (trial / "agent" / "trajectory.json").write_text(json.dumps({"schema_version": "1", "steps": steps}))
    calls = view.transcript_calls(trial)
    assert [(c["name"], c["writes"]) for c in calls] == [("read", False), ("bash", True), ("edit", True)]
    assert calls[1]["parameters"] == {"command": "git apply /tmp/solution.patch"}


def test_the_record_as_the_trainer_keeps_it_can_be_written_back_out():
    messages = a_record(units=3)                       # SYS, TASK, a0, o0, a1, o1, a2, o2, LAST
    whole = view.supervised_view(CharTokenizer(), messages, cutoff_len=10_000)
    # room for 30 of the last turn's tokens (its question and its answer share what is left)
    last_question, last_answer = whole["pairs"][3]
    cutoff = whole["total_tokens"] - len(last_question) - len(last_answer) + 30
    cut = view.supervised_view(CharTokenizer(), messages, cutoff_len=cutoff)
    kept_chars = cut["answers"][3]["supervised_chars"]
    assert 0 < kept_chars < len(messages[8]["content"])
    assert view.kept_messages(CharTokenizer(), messages, cutoff_len=cutoff) == messages[:8] + [{**messages[8], "content": messages[8]["content"][:kept_chars]}]
    assert view.kept_messages(CharTokenizer(), messages, cutoff_len=10_000) == messages
    # one token of room for the last turn: nothing of its answer is left, and its question is not kept either,
    # so the record still ends with an answer
    cutoff = whole["total_tokens"] - len(last_question) - len(last_answer) + 1
    assert view.kept_messages(CharTokenizer(), messages, cutoff_len=cutoff) == messages[:7]


def test_a_trial_whose_final_patch_was_never_captured_is_not_judged_by_it():
    """Older runs did not capture the patch. Absent is not empty: an empty patch is a no-op, a missing one says nothing."""
    assert view.integrity([], None, "") == [] and view.integrity([], "", "") == ["noop_solve"]
    trial = tmp_path_stub = None
    uncaptured = Path("/tmp/does-not-exist-anywhere")
    assert view.trial_integrity(uncaptured, "")["problems"] == []


def a_call(name: str, **parameters) -> dict:
    return {"name": name, "parameters": parameters}


def test_fidelity_tells_a_record_that_reproduces_the_accepted_calls_from_one_that_does_not():
    accepted = [a_call("Bash", command="ls"), a_call("Edit", file_path="a.c", old_string="x", new_string="y"), a_call("Bash", command="make")]
    exact = view.fidelity(accepted, accepted)
    assert (exact["recall"], exact["precision"], exact["missing"], exact["extra"], exact["verdict"]) == (1.0, 1.0, 0, 0, "exact")
    # spacing and the order of parameters are how a call is written down, not what it says
    reordered = [a_call("Bash", command="  ls\n"), a_call("Edit", new_string="y", file_path="a.c", old_string="x"), a_call("Bash", command="make")]
    assert view.fidelity(accepted, reordered)["verdict"] == "exact"
    # a transcript writes a list as Python does, a record as JSON does: the same list
    todos = [a_call("TodoWrite", todos="[{'content': 'Fix it', 'status': 'done'}]")]
    assert view.fidelity(todos, [a_call("todowrite", todos='[{"status": "done", "content": "Fix it"}]')])["verdict"] == "exact"
    lost = view.fidelity(accepted, accepted[:1] + accepted[2:])          # the edit is gone from the record
    assert (lost["verdict"], lost["missing"], lost["missing_writes"]) == ("lost_edits", 1, 1)
    extra = view.fidelity(accepted, accepted + [a_call("Bash", command="cat > f.c <<'EOF'\nint b;\nEOF")])
    assert (extra["verdict"], extra["extra"]) == ("extra", 1)              # a call the scaffold never accepted
    assert view.fidelity(accepted, accepted[:2] + [a_call("Read", file_path="x")])["verdict"] == "incomplete"


def test_the_admission_table_reports_whether_the_record_reproduces_the_accepted_calls(tmp_path):
    job, tasks = tmp_path / "jobs" / "j1", tmp_path / "tasks"
    messages = a_record(units=1)                       # SYS, TASK, <think>t</think>ANSWER0, output, LAST: no tool call in it
    record = {"messages": messages, "_instance_id": "owner__repo-1", "_score": {}}
    trial = job / "owner__repo-1__abcdef1"
    a_transcript(trial, [("Bash", {"command": "ls"}), ("Edit", {"file_path": "a.c", "old_string": "x", "new_string": "y"})])
    (trial / "artifacts").mkdir()
    (trial / "artifacts" / "predict_patch.diff").write_text("+int b;\n")
    (trial / "result.json").write_text(json.dumps({"task_name": "owner__repo-1", "verifier_result": {"rewards": {"reward": 1.0}}}))
    row = view.admission_table(CharTokenizer(), [record], cutoff_len=10_000, job_dir=job, tasks_dir=tasks)[0]
    assert (row["fidelity"]["verdict"], row["fidelity"]["missing_writes"]) == ("lost_edits", 1)
    assert (row["action"], row["reason"]) == ("reject", "lost_edits")          # the record is not what the agent did
    record["messages"][2]["content"] += "<tool_call>\n<function=Bash>\n<parameter=command>\nls\n</parameter>\n</function>\n</tool_call>" \
                                        "<tool_call>\n<function=Edit>\n<parameter=new_string>y</parameter>\n<parameter=file_path>a.c</parameter>\n<parameter=old_string>x</parameter>\n</function>\n</tool_call>"
    row = view.admission_table(CharTokenizer(), [record], cutoff_len=10_000, job_dir=job, tasks_dir=tasks)[0]
    assert row["fidelity"]["verdict"] == "exact" and row["action"] == "use"


def test_a_call_that_came_back_with_an_error_is_marked_so(tmp_path):
    trial = tmp_path / "owner__repo-1__abcdef1"
    a_transcript(trial, [("Edit", {"file_path": "a.c"}), ("Bash", {"command": "ls"}), ("Edit", {"file_path": "b.c"})], failed={0})
    calls = view.transcript_calls(trial)
    assert [call["failed"] for call in calls] == [True, False, False]
    # a command that ran and failed is an ordinary observation, which a record keeps
    (trial / "agent" / "claude-code.txt").write_text("\n".join(json.dumps(event) for event in [
        {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "go test"}}]}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "is_error": True, "content": "exit status 1\nFAIL pkg/dialer"}]}},
    ]))
    assert [call["failed"] for call in view.transcript_calls(trial)] == [False]
    # an error that names no call marks nothing: calls without ids are not refused by association
    (trial / "agent" / "claude-code.txt").write_text("\n".join(json.dumps(event) for event in [
        {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Edit", "input": {"file_path": "a.c"}}]}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "other", "content": "<tool_use_error>refused"},
                                                {"type": "tool_result", "content": "<tool_use_error>no id here"}]}},
    ]))
    assert [call["failed"] for call in view.transcript_calls(trial)] == [False]


def test_fidelity_does_not_expect_the_calls_that_failed(tmp_path):
    """The converter leaves out a call that came back with an error. That is a choice; losing the
    calls that succeeded alongside it is not."""
    trial = tmp_path / "owner__repo-1__abcdef1"
    a_transcript(trial, [("Edit", {"file_path": "a.c", "old_string": "x", "new_string": "y"}),
                         ("Edit", {"file_path": "b.c", "old_string": "x", "new_string": "y"}),
                         ("Edit", {"file_path": "c.c", "old_string": "x", "new_string": "y"})], failed={0})
    accepted = view.transcript_calls(trial)
    kept = [accepted[1], accepted[2]]                                          # the record kept the two that succeeded
    result = view.fidelity(accepted, kept)
    assert (result["verdict"], result["failed_not_expected"], result["missing_writes"]) == ("exact", 1, 0)
    lost = view.fidelity(accepted, [accepted[2]])
    assert (lost["verdict"], lost["missing_writes"]) == ("lost_edits", 1)


def test_a_record_s_tool_calls_are_read_from_its_answers():
    record = {"messages": [{"role": "system", "content": "S"}, {"role": "user", "content": "q"},
                           {"role": "assistant", "content": "<tool_call>\n<function=Bash>\n<parameter=command>\nls\n</parameter>\n</function>\n</tool_call>"
                                                                 "<tool_call>\n<function=Edit>\n<parameter=file_path>a.c</parameter>\n</function>\n</tool_call>"},
                           {"role": "user", "content": "ok"}, {"role": "assistant", "content": "Done."}]}
    assert [(call["name"], call["writes"]) for call in view.record_calls(record)] == [("Bash", False), ("Edit", True)]


def test_each_tool_call_says_at_which_token_it_begins():
    text = "<think>t</think>" + "<tool_call>\n<function=Edit>\n<parameter=new_string>y</parameter>\n</function>\n</tool_call>" * 2
    messages = [{"role": "system", "content": "S"}, {"role": "user", "content": "q"}, {"role": "assistant", "content": text}]
    whole = view.supervised_view(CharTokenizer(), messages, cutoff_len=10_000)
    answer = whole["answers"][0]
    call = "<tool_call>\n<function=Edit>\n<parameter=new_string>y</parameter>\n</function>\n</tool_call>"
    first = answer["start_token"] + len("<think>t</think>")              # after the thought
    assert [c["token"] for c in answer["calls"]] == [first, first + len(call)]


def a_record_with_edits(pairs: int, edits_at: tuple[int, ...]) -> list[dict]:
    """system, task, then `pairs` answers; the answers listed in `edits_at` each edit a file."""
    messages = [{"role": "system", "content": "SYS"}, {"role": "user", "content": "TASK"}]
    for index in range(pairs):
        call = ("<tool_call>\n<function=Edit>\n<parameter=file_path>a.c</parameter>\n<parameter=new_string>y</parameter>\n</function>\n</tool_call>"
                if index in edits_at else "")
        messages += [{"role": "assistant", "content": f"<think>t</think>ANSWER{index}" + call},
                    {"role": "user", "content": "<tool_response>\n" + "o" * 60 + f"{index}\n</tool_response>"}]
    return messages + [{"role": "assistant", "content": "<think>t</think>LAST"}]


def test_the_strip_locates_each_edit_before_and_after_the_tail_window():
    call = ("<tool_call>\n<function=Edit>\n<parameter=file_path>a.c</parameter>\n<parameter=new_string>y</parameter>\n</function>\n</tool_call>")
    messages = a_record_with_edits(4, edits_at=(0, 2, 3))           # an early edit and two late ones
    whole = view.supervised_view(CharTokenizer(), messages, cutoff_len=10_000)
    third, second = whole["answers"][3]["calls"][0]["token"], whole["answers"][2]["calls"][0]["token"]
    everything = view.strips(CharTokenizer(), messages, cutoff_len=10_000)             # the whole record fits
    assert [(strip["edit"], strip["survives"]) for strip in everything[0]["before"]] == [(0, True), (1, True), (2, True)]
    assert everything[0]["dropped_pairs"] == 0 and everything[0]["total_tokens"] == whole["total_tokens"]
    assert everything[0]["before"] == everything[0]["after"]
    # the cutoff falls between the second edit and the last one: the last edit is cut, the window brings it back
    strips = view.strips(CharTokenizer(), messages, cutoff_len=second + len(call) + 5)
    assert [(strip["edit"], strip["survives"]) for strip in strips[0]["before"]] == [(0, True), (1, True), (2, False)]
    assert strips[0]["before"][2]["token"] - whole["answers"][3]["start_token"] == len("<think>t</think>ANSWER3")
    assert strips[0]["dropped_pairs"] >= 1 and strips[0]["window_tokens"] <= second + len(call) + 5
    # edits keep the numbers the record gave them; the window holds the last ones, all supervised
    kept = len(strips[0]["after"])
    assert [(strip["edit"], strip["survives"]) for strip in strips[0]["after"]] == [(number, True) for number in range(3 - kept, 3)]
    assert kept < 3 and strips[0]["dropped_pairs"] >= 3 - kept
    assert strips[0]["after"][-1]["token"] < strips[0]["window_tokens"] <= second + len(call) + 5


def test_the_port_matches_the_trainer_encoder_on_the_records_on_disk():
    """LLaMA-Factory's own encoder on every converted record on this machine, against the port.

    Needs the trainer's read-only LLaMA-Factory checkout, its dependencies and the records, so it runs
    only where those exist:
        PYTHONPATH=blocks/trainer/repos/LLaMA-Factory/src uv run --no-project --python 3.12 --with torch \\
            --with torchaudio --with torchvision --with pillow --with 'transformers<=5.6.0' --with 'datasets<=4.0.0' \\
            --with 'accelerate<=1.11.0' --with 'peft<=0.18.1' --with 'trl<=0.24.0' --with typing_extensions --with pyyaml \\
            --with omegaconf --with pytest python -m pytest tests/test_lf_supervised_view.py -k trainer_encoder
    """
    pytest.importorskip("llamafactory")
    import glob
    import os
    import types

    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    from llamafactory.data.template import get_template_and_fix_tokenizer
    from llamafactory.data.processor.supervised import SupervisedDatasetProcessor
    from transformers import AutoTokenizer
    try:
        from llamafactory.hparams.data_args import DataArguments
    except Exception as exc:  # the hparams package pulls in the rest of the framework
        pytest.skip(f"LLaMA-Factory's hparams cannot be imported here: {exc}")
    files = [path for path in glob.glob(str(ROOT / "blocks/tracer/artifacts/sft_data/*/lf.json")) if "/round" not in path]
    if not files:
        pytest.skip("no converted record on this machine")
    part = types.SimpleNamespace(merge_size=2)     # the multimodal plugin only checks that a processor has parts
    stand_in = types.SimpleNamespace(image_processor=part, video_processor=part, feature_extractor=object())
    for cutoff in (131072, 4096):
        tokenizer = AutoTokenizer.from_pretrained("Qwen/Qwen3.5-35B-A3B-Base")
        args = DataArguments(dataset="check", dataset_dir="datasets", template="qwen3_5", cutoff_len=cutoff)
        processor = SupervisedDatasetProcessor(template=get_template_and_fix_tokenizer(tokenizer, args), tokenizer=tokenizer,
                                               data_args=args, processor=stand_in)
        compared = 0
        for path in files:
            for record in json.loads(Path(path).read_text()):
                split = view.split_sharegpt(record.get("messages") or [])
                if split is None:
                    continue
                system, prompt, response = split
                real_ids, real_labels = processor._encode_data_example(
                    prompt=prompt, response=response, system=system, tools=None, images=[], videos=[], audios=[])
                seen = view.supervised_view(tokenizer, record["messages"], cutoff)
                assert (seen["input_ids"], seen["labels"]) == (real_ids, real_labels), (record["_instance_id"], cutoff)
                compared += 1
        assert compared >= 17
