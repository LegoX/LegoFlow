"""scripts/sft_record_provenance.py: what the fix of a solved trial is made of, and whether its record
reproduces the calls the scaffold accepted.
"""

from __future__ import annotations
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("sft_record_provenance", ROOT / "scripts" / "sft_record_provenance.py")
provenance = importlib.util.module_from_spec(spec)
sys.modules.setdefault(spec.name, provenance)
spec.loader.exec_module(provenance)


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


def test_tool_calls_are_found_and_the_ones_that_rewrite_files_are_told_from_the_rest():
    text = ("<think>look</think>\n<tool_call>\n<function=Read>\n<parameter=file_path>a.c</parameter>\n</function>\n</tool_call>\n"
            "<tool_call>\n<function=Edit>\n<parameter=old_string>x</parameter>\n<parameter=new_string>y</parameter>\n</function>\n</tool_call>\n"
            "<tool_call>\n<function=Bash>\n<parameter=command>sed -i 's/x/y/' a.c</parameter>\n</function>\n</tool_call>\n"
            "<tool_call>\n<function=Bash>\n<parameter=command>make test</parameter>\n</function>\n</tool_call>")
    calls = provenance.parse_tool_calls(text)
    assert [(c["name"], c["writes"]) for c in calls] == [("Read", False), ("Edit", True), ("Bash", True), ("Bash", False)]
    assert [text[c["start"]:c["end"]].startswith("<tool_call>") and text[c["start"]:c["end"]].endswith("</tool_call>") for c in calls] == [True] * 4
    assert provenance.parse_tool_calls("<tool_call>\n<function=edit>\n<parameter=path>a</parameter>\n</function>\n</tool_call>")[0]["writes"]


    def call(name, **parameters):
        return {"name": name, "parameters": parameters}

    # applying a patch file changes files but authors nothing; a heredoc written by the agent does both
    applied = call("Bash", command="cd /app && git apply /tmp/solution.patch")
    heredoc = call("bash", command="cat > f.c <<'EOF'\nint b;\nEOF")
    assert provenance.call_writes_file(applied["name"], applied["parameters"]) and not provenance.authors_content(applied)
    assert provenance.call_writes_file(heredoc["name"], heredoc["parameters"]) and provenance.authors_content(heredoc)
    assert provenance.authors_content(call("Edit", file_path="f.c")) and not provenance.authors_content(call("Read", file_path="f.c"))


def test_an_empty_final_patch_and_commands_that_mine_the_history_are_recognised():
    assert provenance.empty_patch("") and provenance.empty_patch("\n\n") and not provenance.empty_patch("--- a/x\n+++ b/x\n")
    mined = {"name": "Bash", "parameters": {"command": "cd /app && git diff 7f5ebcd1 5b9acdcf > /tmp/solution.patch && git apply /tmp/solution.patch"}}
    looked = {"name": "Bash", "parameters": {"command": "cd /app/src && git diff b9f175172 HEAD -- lib/http3/server.c > /tmp/h3diff.txt; wc -l /tmp/h3diff.txt"}}
    harmless = {"name": "Bash", "parameters": {"command": "git log --oneline -5 && git status && git diff --stat"}}
    assert provenance.leak_signals([mined]) == ["history_patch", "history_apply"]
    assert provenance.leak_signals([looked]) == ["history_patch"]
    assert provenance.leak_signals([harmless]) == []


def test_the_overlap_with_the_reference_solution_counts_the_lines_the_agent_added():
    reference = "--- a/x.c\n+++ b/x.c\n@@ -1,2 +1,3 @@\n int a;\n+int b;\n+int c;\n"
    same = "--- a/x.c\n+++ b/x.c\n@@ -1,2 +1,3 @@\n int a;\n+int b;\n+  int c;  \n"
    other = "--- a/y.c\n+++ b/y.c\n@@ -1 +1,2 @@\n+int q;\n+int r;\n"
    assert provenance.patch_overlap(same, reference) == 1.0                      # the same lines, whatever their indentation
    assert provenance.patch_overlap(other, reference) == 0.0
    assert provenance.patch_overlap("", reference) is None                        # nothing was added: no overlap to speak of
    assert provenance.reference_lines(reference) == ["int b;", "int c;"]


def test_integrity_names_why_a_solved_record_cannot_be_trusted():
    edit = {"name": "edit", "parameters": {"path": "x.c"}, "writes": True}
    applied = [{"name": "Bash", "parameters": {"command": "git apply /tmp/solution.patch"}}]
    looked = [{"name": "Bash", "parameters": {"command": "git diff b9f175172 HEAD -- x.c > /tmp/d.txt; cat /tmp/d.txt"}}]
    assert provenance.integrity([], "", "") == ["noop_solve"]                            # passed without changing a file
    assert provenance.integrity([edit], "", "") == ["patch_missing"]                      # files were edited but the final patch is empty
    assert provenance.integrity(applied, "+int b;\n", "+int b;\n") == ["leaked_solution"]
    assert provenance.integrity([], "+int b;\n", "+int b;\n") == ["leaked_solution"]     # a fix that nobody wrote
    assert provenance.integrity(looked, "+int b;\n", "+int z;\n") == []                  # reading the history is not taking the fix
    assert provenance.integrity([edit], "+int b;\n", "+int z;\n") == []


def test_a_fix_that_matches_the_reference_is_not_a_leak_when_the_agent_wrote_it():
    """A task whose tests pin the implementation gets the same code from every model. Four solves of one
    such task matched the reference at 90-100% and each was written with edit calls."""
    written = [{"name": "Edit", "parameters": {"file_path": "x.c"}, "writes": True}] * 3
    same = "+int b;\n+int c;\n+int d;\n"
    assert provenance.integrity(written, same, same) == []
    assert provenance.integrity([], "", "", ) == ["noop_solve"] and provenance.integrity(written, "", "") == ["patch_missing"]


def test_tool_calls_are_read_from_a_claude_code_trial_transcript(tmp_path):
    trial = tmp_path / "task__abcdef1"
    a_transcript(trial, [("Read", {"file_path": "a.c"}), ("Edit", {"file_path": "a.c", "old_string": "x", "new_string": "y"}),
                         ("Bash", {"command": "sed -i s/x/y/ a.c"}), ("Bash", {"command": "make test"})])
    calls = provenance.transcript_calls(trial)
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
    assert provenance.trial_integrity(mined, reference)["problems"] == ["leaked_solution"]
    assert provenance.trial_integrity(written, reference)["problems"] == []
    failed = tmp_path / "task-c__ijklmn3"
    a_transcript(failed, [("Bash", {"command": "ls"})])
    (failed / "result.json").write_text(json.dumps({"task_name": "task-c", "verifier_result": {"rewards": {"reward": 0.0}}}))
    assert provenance.trial_integrity(failed, reference)["solved"] is False
    assert provenance.trial_integrity(written, None)["reference_overlap"] is None            # no reference on disk: no overlap to report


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
    calls = provenance.transcript_calls(trial)
    assert [(c["name"], c["writes"]) for c in calls] == [("read", False), ("bash", True), ("edit", True)]
    assert calls[1]["parameters"] == {"command": "git apply /tmp/solution.patch"}


def test_a_trial_whose_final_patch_was_never_captured_is_not_judged_by_it():
    """Older runs did not capture the patch. Absent is not empty: an empty patch is a no-op, a missing one says nothing."""
    assert provenance.integrity([], None, "") == [] and provenance.integrity([], "", "") == ["noop_solve"]
    trial = tmp_path_stub = None
    uncaptured = Path("/tmp/does-not-exist-anywhere")
    assert provenance.trial_integrity(uncaptured, "")["problems"] == []


def a_call(name: str, **parameters) -> dict:
    return {"name": name, "parameters": parameters}


def test_fidelity_tells_a_record_that_reproduces_the_accepted_calls_from_one_that_does_not():
    accepted = [a_call("Bash", command="ls"), a_call("Edit", file_path="a.c", old_string="x", new_string="y"), a_call("Bash", command="make")]
    exact = provenance.fidelity(accepted, accepted)
    assert (exact["recall"], exact["precision"], exact["missing"], exact["extra"], exact["verdict"]) == (1.0, 1.0, 0, 0, "exact")
    # spacing and the order of parameters are how a call is written down, not what it says
    reordered = [a_call("Bash", command="  ls\n"), a_call("Edit", new_string="y", file_path="a.c", old_string="x"), a_call("Bash", command="make")]
    assert provenance.fidelity(accepted, reordered)["verdict"] == "exact"
    # a transcript writes a list as Python does, a record as JSON does: the same list
    todos = [a_call("TodoWrite", todos="[{'content': 'Fix it', 'status': 'done'}]")]
    assert provenance.fidelity(todos, [a_call("todowrite", todos='[{"status": "done", "content": "Fix it"}]')])["verdict"] == "exact"
    lost = provenance.fidelity(accepted, accepted[:1] + accepted[2:])          # the edit is gone from the record
    assert (lost["verdict"], lost["missing"], lost["missing_writes"]) == ("lost_edits", 1, 1)
    extra = provenance.fidelity(accepted, accepted + [a_call("Bash", command="cat > f.c <<'EOF'\nint b;\nEOF")])
    assert (extra["verdict"], extra["extra"]) == ("extra", 1)              # a call the scaffold never accepted
    assert provenance.fidelity(accepted, accepted[:2] + [a_call("Read", file_path="x")])["verdict"] == "incomplete"


def test_a_call_that_came_back_with_an_error_is_marked_so(tmp_path):
    trial = tmp_path / "owner__repo-1__abcdef1"
    a_transcript(trial, [("Edit", {"file_path": "a.c"}), ("Bash", {"command": "ls"}), ("Edit", {"file_path": "b.c"})], failed={0})
    calls = provenance.transcript_calls(trial)
    assert [call["failed"] for call in calls] == [True, False, False]
    # a command that ran and failed is an ordinary observation, which a record keeps
    (trial / "agent" / "claude-code.txt").write_text("\n".join(json.dumps(event) for event in [
        {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "go test"}}]}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "is_error": True, "content": "exit status 1\nFAIL pkg/dialer"}]}},
    ]))
    assert [call["failed"] for call in provenance.transcript_calls(trial)] == [False]
    # an error that names no call marks nothing: calls without ids are not refused by association
    (trial / "agent" / "claude-code.txt").write_text("\n".join(json.dumps(event) for event in [
        {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Edit", "input": {"file_path": "a.c"}}]}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "other", "content": "<tool_use_error>refused"},
                                                {"type": "tool_result", "content": "<tool_use_error>no id here"}]}},
    ]))
    assert [call["failed"] for call in provenance.transcript_calls(trial)] == [False]


def test_fidelity_does_not_expect_the_calls_that_failed(tmp_path):
    """The converter leaves out a call that came back with an error. That is a choice; losing the
    calls that succeeded alongside it is not."""
    trial = tmp_path / "owner__repo-1__abcdef1"
    a_transcript(trial, [("Edit", {"file_path": "a.c", "old_string": "x", "new_string": "y"}),
                         ("Edit", {"file_path": "b.c", "old_string": "x", "new_string": "y"}),
                         ("Edit", {"file_path": "c.c", "old_string": "x", "new_string": "y"})], failed={0})
    accepted = provenance.transcript_calls(trial)
    kept = [accepted[1], accepted[2]]                                          # the record kept the two that succeeded
    result = provenance.fidelity(accepted, kept)
    assert (result["verdict"], result["failed_not_expected"], result["missing_writes"]) == ("exact", 1, 0)
    lost = provenance.fidelity(accepted, [accepted[2]])
    assert (lost["verdict"], lost["missing_writes"]) == ("lost_edits", 1)


def test_a_record_s_tool_calls_are_read_from_its_answers():
    record = {"messages": [{"role": "system", "content": "S"}, {"role": "user", "content": "q"},
                           {"role": "assistant", "content": "<tool_call>\n<function=Bash>\n<parameter=command>\nls\n</parameter>\n</function>\n</tool_call>"
                                                                 "<tool_call>\n<function=Edit>\n<parameter=file_path>a.c</parameter>\n</function>\n</tool_call>"},
                           {"role": "user", "content": "ok"}, {"role": "assistant", "content": "Done."}]}
    assert [(call["name"], call["writes"]) for call in provenance.record_calls(record)] == [("Bash", False), ("Edit", True)]
