"""scripts/lf_supervised_view.py: what the Trainer's preprocessing actually keeps of an SFT record.

LLaMA-Factory encodes a conversation turn by turn from its first turn and stops at cutoff_len, so a
solved trajectory longer than the cutoff loses its ending: the repair. These tests pin a port of that
encoder (sharegpt conversion, the qwen3_5 template, the turn-budget allocator) on a tokenizer of one
token per character, so every count can be followed by hand.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("lf_supervised_view", ROOT / "scripts" / "lf_supervised_view.py")
view = importlib.util.module_from_spec(spec)
sys.modules.setdefault(spec.name, view)
spec.loader.exec_module(view)
spec_provenance = importlib.util.spec_from_file_location("sft_record_provenance", ROOT / "scripts" / "sft_record_provenance.py")
provenance = importlib.util.module_from_spec(spec_provenance)
sys.modules.setdefault(spec_provenance.name, provenance)
spec_provenance.loader.exec_module(provenance)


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
    [],                                                   # nothing in it: the Trainer drops it, it is not a record to use
    [{"role": "system", "content": "S"}],                 # a system prompt only
    [{"role": "system", "content": "S"}, {"role": "user", "content": "q"}, {"role": "assistant", "content": "a"}, {"role": "user", "content": "tool"}],
    [{"role": "system", "content": "S"}, {"role": "assistant", "content": "a"}, {"role": "user", "content": "q"}],
])
def test_a_record_the_trainer_would_drop_is_reported_as_such(broken):
    assert view.split_sharegpt(broken) is None


def test_settings_the_view_does_not_model_are_named():
    assert view.unsupported_settings({"template": "qwen3_5", "cutoff_len": 131072, "mask_history": False, "train_on_prompt": False}) is None
    assert view.unsupported_settings({"mask_history": True}) == "mask_history is set in the Trainer's configuration; the view models it only switched off"
    assert "train_on_prompt" in view.unsupported_settings({"mask_history": False, "train_on_prompt": True})
    assert view.contract_from_train_yaml.__doc__                                             # read from the Trainer's generated YAML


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


def test_the_record_view_counts_characters_and_says_so():
    """With a tokenizer of one token per character the two agree; with a real one they do not (one record
    reported 220,243 "supervised tokens" in 131,072 kept positions), so the key is named for what it counts."""
    messages = a_record(units=2)
    seen = view.record_view(CharTokenizer(), {"_instance_id": "x", "messages": messages}, cutoff_len=10_000)
    per_answer = sum(answer["supervised_chars"] for answer in view.supervised_view(CharTokenizer(), messages, 10_000)["answers"])
    assert seen["supervised_chars"] == per_answer and "supervised_tokens" not in seen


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


def test_the_decision_names_the_cheapest_step_that_makes_the_record_usable():
    fitting = view.decide(CharTokenizer(), a_record(units=2), cutoff_len=10_000)
    assert (fitting["action"], fitting["reason"]) == ("use", "every edit survives the Trainer's preprocessing")

    rescued = view.decide(CharTokenizer(), a_record(units=6, answer="EDIT", size=200), cutoff_len=900)
    assert rescued["action"] == "repair" and rescued["repair"] == "tail_window" and rescued["dropped"] == 5
    assert rescued["after"]["kept_tokens"] == rescued["after"]["total_tokens"] <= 900

    hopeless = view.decide(CharTokenizer(), a_record(units=6, answer="EDIT", size=200), cutoff_len=60)
    assert hopeless["action"] == "regenerate" and "do not fit" in hopeless["reason"]


def test_the_admission_table_joins_each_record_with_its_trial_and_its_task(tmp_path):
    job, tasks = tmp_path / "jobs" / "j1", tmp_path / "tasks"
    for name, patch in (("owner__repo-1", ""), ("owner__repo-2", "+int b;\n"), ("owner__repo-3", "+int b;\n")):
        trial = job / f"{name}__abcdef1"
        a_transcript(trial, [("Edit", {"file_path": "a.c"})] if name.endswith("3") else [])    # the third record edits a file: so did its trial
        (trial / "artifacts").mkdir()
        (trial / "artifacts" / "predict_patch.diff").write_text(patch)
        (trial / "result.json").write_text(json.dumps({"task_name": name, "verifier_result": {"rewards": {"reward": 1.0}}}))
        solution = tasks / name / "solution"
        solution.mkdir(parents=True)
        (solution / "fix.patch").write_text("+int z;\n" if name.endswith("3") else "+int b;\n")
    edit = "<tool_call>\n<function=Edit>\n<parameter=file_path>a.c\n</parameter>\n</function>\n</tool_call>"
    records = [{"messages": a_record(units=1), "_instance_id": name, "_agent_type": "claudecode", "_score": {"composite_score": 0.5}}
               for name in ("owner__repo-1", "owner__repo-2")]
    records.append({"messages": an_edit_record(1, edit), "_instance_id": "owner__repo-3", "_agent_type": "claudecode", "_score": {"composite_score": 0.5}})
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
    trial = job / f"{name[:30]}__Vp9n3kg"
    (trial / "agent").mkdir(parents=True)
    (trial / "agent" / "trajectory.json").write_text(json.dumps({"steps": [          # OpenCode: Harbor's own record of the steps
        {"tool_calls": [{"function_name": "Edit", "arguments": {"file_path": "a.c"}}]}]}))
    (trial / "artifacts").mkdir()
    (trial / "artifacts" / "predict_patch.diff").write_text("+int b;\n")
    (trial / "result.json").write_text(json.dumps({"task_name": name, "verifier_result": {"rewards": {"reward": 1.0}}}))
    record = {**a_record_with("<tool_call>\n<function=Edit>\n<parameter=file_path>a.c\n</parameter>\n</function>\n</tool_call>", name), "_agent_type": "opencode"}
    row = view.admission_table(CharTokenizer(), [record], cutoff_len=10_000, job_dir=job)[0]
    assert row["final_patch_bytes"] == len("+int b;\n") and row["action"] == "use"


def test_a_record_whose_fix_cannot_be_traced_is_not_admitted_on_its_length_alone(tmp_path):
    """That nothing can be found out about where a fix came from is not the same as nothing being wrong."""
    job, tasks = tmp_path / "jobs" / "j1", tmp_path / "tasks"
    names = ("owner__repo-1", "owner__repo-2", "owner__repo-3")
    for name in names[1:]:                                                   # no trial of the job solved the first task
        (job / f"{name}__abcdef1").mkdir(parents=True)
        (job / f"{name}__abcdef1" / "result.json").write_text(json.dumps({"task_name": name, "verifier_result": {"rewards": {"reward": 1.0}}}))
    a_transcript(job / "owner__repo-2__abcdef1", [])                          # the second: its final patch was never captured
    (job / "owner__repo-3__abcdef1" / "artifacts").mkdir()                    # the third: its transcript is gone
    (job / "owner__repo-3__abcdef1" / "artifacts" / "predict_patch.diff").write_text("+int b;\n")
    records = [{"messages": a_record(units=1), "_instance_id": name, "_agent_type": "claudecode", "_score": {}} for name in names]
    table = view.admission_table(CharTokenizer(), records, cutoff_len=10_000, job_dir=job, tasks_dir=tasks)
    assert [(row["action"], row["reason"]) for row in table] == [
        ("reject", "no_solved_trial"), ("reject", "patch_not_captured"), ("reject", "unknown")]
    # a task solved twice: one trial's transcript is empty, the other shares no call with the record
    empty = job / "owner__repo-4__abcdef1"
    a_transcript(empty, [])
    (empty / "agent" / "claude-code.txt").write_text("")
    (empty / "result.json").write_text(json.dumps({"task_name": "owner__repo-4", "verifier_result": {"rewards": {"reward": 1.0}}}))
    unrelated = job / "owner__repo-4__ghijkl2"
    a_transcript(unrelated, [("Bash", {"command": "ls"})])
    (unrelated / "artifacts").mkdir()
    (unrelated / "artifacts" / "predict_patch.diff").write_text("+int b;\n")
    (unrelated / "result.json").write_text(json.dumps({"task_name": "owner__repo-4", "verifier_result": {"rewards": {"reward": 1.0}}}))
    edited = {"messages": a_record(units=1), "_instance_id": "owner__repo-4", "_agent_type": "claudecode", "_score": {}}
    edited["messages"][2]["content"] += "<tool_call>\n<function=Edit>\n<parameter=file_path>a.c\n</parameter>\n</function>\n</tool_call>"
    for order in ([empty, unrelated], [unrelated, empty]):
        for folder in (empty, unrelated):
            folder.rename(folder.with_name(folder.name + "~"))
        for folder in order:
            (folder.with_name(folder.name + "~")).rename(folder)
        row = view.admission_table(CharTokenizer(), [edited], cutoff_len=10_000, job_dir=job, tasks_dir=tasks)[0]
        assert (row["action"], row["reason"], row["trial"]) == ("reject", "no_match", str(unrelated)), order


def a_solved_trial(job: Path, name: str, calls: list[tuple[str, dict]], patch: str = "+int b;\n", task: str = "owner__repo-1") -> Path:
    trial = job / f"{task[:30]}__{name}"
    a_transcript(trial, calls)
    (trial / "artifacts").mkdir()
    (trial / "artifacts" / "predict_patch.diff").write_text(patch)
    (trial / "result.json").write_text(json.dumps({"task_name": task, "verifier_result": {"rewards": {"reward": 1.0}}}))
    return trial


def a_record_with(calls: str, task: str = "owner__repo-1") -> dict:
    record = {"messages": a_record(units=1), "_instance_id": task, "_agent_type": "claudecode", "_score": {}}
    record["messages"][2]["content"] += calls
    return record


def test_whether_the_fix_was_taken_is_judged_by_what_the_trial_did_not_by_what_the_record_kept(tmp_path):
    """A conversion can leave a call out. That the agent fetched the fix is in the trial's own calls."""
    job, tasks = tmp_path / "jobs" / "j1", tmp_path / "tasks"
    a_solved_trial(job, "abcdef1", [("Edit", {"file_path": "a.c", "old_string": "x", "new_string": "y"}),
                                   ("WebFetch", {"url": "https://github.com/owner/repo/pull/1"})])         # the fetch the conversion dropped
    record = a_record_with("<tool_call>\n<function=Edit>\n<parameter=file_path>a.c\n</parameter>\n<parameter=new_string>y\n</parameter>"
                           "\n<parameter=old_string>x\n</parameter>\n</function>\n</tool_call>")
    row = view.admission_table(CharTokenizer(), [record], cutoff_len=10_000, job_dir=job, tasks_dir=tasks)[0]
    assert (row["action"], row["reason"], row["leak_signals"]) == ("reject", "leaked_solution", ["upstream"])
    assert row["fidelity"]["verdict"] == "incomplete" and row["reference_missing"] is True     # the record kept the edit and lost the fetch; the pool has no reference for the task


def test_a_record_is_judged_on_the_image_its_trial_ran_on_even_after_a_repair(tmp_path, monkeypatch):
    """The pool's Dockerfile says what the image is now. A trial that ran before a repair deleted the history
    took its fix from that history, and its record must still say so."""
    job, tasks = tmp_path / "jobs" / "j1", tmp_path / "tasks"
    (tasks / "owner__repo-1" / "environment").mkdir(parents=True)
    (tasks / "owner__repo-1" / "environment" / "Dockerfile").write_text(     # the image as repaired: the history deleted
        "FROM x\nWORKDIR /app\nRUN git clone https://github.com/owner/repo.git src\nWORKDIR /app/src\nRUN rm -rf /app/src/.git\n")
    trial = a_solved_trial(job, "abcdef1", [("Bash", {"command": "git checkout HEAD -- a.c b.c"})], patch="")
    (trial / "result.json").write_text(json.dumps({"task_name": "owner__repo-1", "started_at": "2026-11-26T00:45:59.847630Z",
                                                   "verifier_result": {"rewards": {"reward": 1.0}}}))
    record = a_record_with("<tool_call>\n<function=Bash>\n<parameter=command>git checkout HEAD -- a.c b.c\n</parameter>\n</function>\n</tool_call>")
    ledger = tmp_path / "image_repairs.json"
    ledger.write_text(json.dumps([{"applied_at": "2026-11-28T17:05:15+00:00", "entries": [
        {"task": "owner__repo-1", "layout": "fix-at-head", "layout_after": "harbor-base", "pools": {"pool": "applied"}}]}]))
    module = sys.modules["sft_record_provenance"]           # the one the view reads the ledger through
    monkeypatch.setattr(module, "REPAIRS_LEDGER", ledger)
    module.repairs.cache_clear()
    try:
        row = view.admission_table(CharTokenizer(), [record], cutoff_len=10_000, job_dir=job, tasks_dir=tasks)[0]
        assert (row["layout"], row["integrity"], row["leak_signals"]) == ("fix-at-head", ["leaked_solution"], ["image_restore"])
    finally:
        module.repairs.cache_clear()


def test_nothing_decides_between_two_trials_that_match_a_record_equally_well(tmp_path):
    job = tmp_path / "jobs" / "j1"
    a_solved_trial(job, "abcdef1", [("Read", {"file_path": "a.c"})])
    a_solved_trial(job, "ghijkl2", [("Read", {"file_path": "b.c"})])
    row = view.admission_table(CharTokenizer(), [a_record_with("<tool_call>\n<function=Edit>\n<parameter=file_path>a.c\n</parameter>\n</function>\n</tool_call>")],
                               cutoff_len=10_000, job_dir=job)[0]
    assert (row["action"], row["reason"]) == ("reject", "ambiguous_trial")


def test_a_record_that_makes_no_tool_call_is_not_a_demonstration(tmp_path):
    job = tmp_path / "jobs" / "j1"
    a_solved_trial(job, "abcdef1", [])
    row = view.admission_table(CharTokenizer(), [a_record_with("")], cutoff_len=10_000, job_dir=job)[0]
    assert (row["action"], row["reason"]) == ("reject", "no_calls")


def test_admitting_a_table_keeps_what_can_be_used_swaps_in_the_repair_and_drops_the_rest():
    edit = "<tool_call>\n<function=Edit>\n<parameter=file_path>a.c\n</parameter>\n</function>\n</tool_call>"
    good = {"messages": an_edit_record(1, edit), "_instance_id": "owner__repo-1", "_score": {"composite_score": 0.9}, "_agent_type": "claudecode"}
    long = {"messages": an_edit_record(6, edit, answer="EDIT", size=200), "_instance_id": "owner__repo-2", "_score": {"composite_score": 0.8}, "_agent_type": "claudecode"}
    bad = {"messages": an_edit_record(1, edit), "_instance_id": "owner__repo-3", "_score": {"composite_score": 0.7}, "_agent_type": "opencode"}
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


def test_each_tool_call_says_at_which_token_it_begins():
    text = "<think>t</think>" + "<tool_call>\n<function=Edit>\n<parameter=new_string>y</parameter>\n</function>\n</tool_call>" * 2
    messages = [{"role": "system", "content": "S"}, {"role": "user", "content": "q"}, {"role": "assistant", "content": text}]
    whole = view.supervised_view(CharTokenizer(), messages, cutoff_len=10_000)
    answer = whole["answers"][0]
    call = "<tool_call>\n<function=Edit>\n<parameter=new_string>y</parameter>\n</function>\n</tool_call>"
    first = answer["start_token"] + len("<think>t</think>")              # after the thought
    assert [c["token"] for c in answer["calls"]] == [first, first + len(call)]


def an_edit_record(units: int, edit: str, answer: str = "ANSWER", size: int = 20) -> dict:
    messages = a_record(units=units, answer=answer, size=size)
    messages[2]["content"] += edit
    return messages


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
    from llamafactory.data.processor.supervised import SupervisedDatasetProcessor
    from llamafactory.data.template import get_template_and_fix_tokenizer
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


def test_the_view_still_runs_as_a_command():
    """It is loaded by path from other scripts, which does not need its main guard; the command line does."""
    out = subprocess.run([sys.executable, str(ROOT / "scripts" / "lf_supervised_view.py"), "--help"], capture_output=True, text=True)
    assert out.returncode == 0 and "usage: lf_supervised_view.py" in out.stdout, out.stderr
