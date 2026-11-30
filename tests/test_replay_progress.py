"""scripts/replay_progress.py: replaying a finished trial's own edits against the task's hidden tests.

A trial gives one outcome after a long rollout. Replaying the changes it made to the work, one by one, in a
fresh container of the task's image, and scoring after each one gives the moment the work first became
correct. These are the parts of that which need no container: which calls change the work and what a replay
does with them, how an edit is applied, where each call sits in the trial's token count, what a series of
scored states says, and how two patches are compared. What runs in a container is `replay_agent.py`.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(spec.name, module)
    spec.loader.exec_module(module)
    return module


replay = load("replay_progress")
shell = load("replay_shell")


def call(identifier, name, parameters, failed=False, writes=True):
    return {"id": identifier, "name": name, "parameters": parameters, "failed": failed, "writes": writes}


def test_file_operations_keeps_editable_calls_in_order_and_names_what_cannot_be_replayed():
    calls = [
        call("1", "Read", {"file_path": "/app/a.py"}, writes=False),
        call("2", "Edit", {"file_path": "/app/a.py", "old_string": "x = 1", "new_string": "x = 2"}),
        call("3", "Edit", {"file_path": "/app/a.py", "old_string": "x = 2", "new_string": "x = 3"}, failed=True),
        call("4", "Bash", {"command": "sed -i 's/a/b/' /app/b.py"}),
        call("5", "Write", {"file_path": "/app/c.py", "content": "print(1)"}),
        call("6", "MultiEdit", {"file_path": "/app/d.py", "edits": [{"old_string": "a", "new_string": "b"},
                                                                    {"old_string": "c", "new_string": "d"}]}),
        call("7", "Bash", {"command": "ls"}, writes=False),
        call("8", "NotebookEdit", {"notebook_path": "/app/n.ipynb"}, writes=False),
    ]
    ops = replay.file_operations(calls)
    assert [(op["call"], op["kind"]) for op in ops] == [
        (1, "edit"), (3, "shell"), (4, "write"), (5, "edit"), (5, "edit"), (7, "barrier"),
    ]
    assert ops[0] == {"call": 1, "kind": "edit", "path": "/app/a.py", "old": "x = 1", "new": "x = 2",
                      "replace_all": False, "prompt_tokens": None, "output_tokens": None, "cached_tokens": None}
    assert (ops[2]["path"], ops[2]["content"]) == ("/app/c.py", "print(1)")
    assert (ops[3]["new"], ops[4]["new"]) == ("b", "d")
    assert (ops[1]["command"], ops[1]["path"]) == ("sed -i 's/a/b/' /app/b.py", None)
    assert ops[5]["path"] == "/app/n.ipynb"


def test_shell_commands_are_run_unless_they_can_only_read_test_or_build():
    """A replay runs what may change the work and skips what cannot; a command it cannot place is run."""
    skipped = [
        "ls -la && cat README.md", "grep -rn TODO src | head -5", "pytest tests -q", "go test ./...",
        "npm test 2>&1 | tail -20", "(timeout 300 mvn -q test) > /tmp/test.log 2>&1", "git status && git diff",
        "find . -name '*.py' | xargs wc -l", "cat > /tmp/notes.md <<'EOF'\nrm -rf /\nEOF", "make build",
        "sed -n '1,40p' src/a.c", "python3 -m pytest -x -q", "./gradlew test --offline", "cd src && go build ./...",
        "cd /app/src/x && for f in a.ts b.go; do echo $f; cat $f; done",
        "python3 --version && node --version", "git log --oneline -5 && git stash list",
        "FOO=1 BAR=x go vet ./...", "git -C /app/src diff --stat", "cat a.txt | tee /tmp/copy.txt",
        "sleep 2",
    ]
    for command in skipped:
        assert shell.action(command) == "skip", command
    run = [
        "cp a.py b.py", "mv a b", "touch x", "git checkout -- src/a.c", "python3 -m json.tool f.json > f.json",
        "cd /app/src && cat > notes/plan.md <<'EOF'\nx\nEOF", "sed -i 's/a/b/' src/x.c", "git apply /tmp/fix.patch",
        "pip install requests", "black .", "python3 reproduce.py", "./build.sh", "echo done > STATUS",
        "rm -f out.txt", "ls && rm -f x", "cat f | tee f.new", "find . -name '*.pyc' -delete", "git stash",
        "git reset --hard", "gofmt -w .", "unzip -d assets icons.zip", "git -C /app/src checkout -- a.c",
        "sort -u list.txt > sorted.txt", "git branch -D old", "git config user.email a@b.c",
        "perl -ne 'print if /x/' a.pl",                   # a perl program can write; only its version is read
    ]
    for command in run:
        assert shell.action(command) == "run", command


def test_a_shell_operation_says_how_the_command_ended_for_the_agent(tmp_path):
    """The scaffold reports a command that failed with an error whose text begins with its exit code."""
    trial = tmp_path / "trial"
    write_trial(trial, [("a", "Bash", {"command": "git clone missing"}), ("b", "Bash", {"command": "cp x y"})])
    lines = (trial / "agent" / "claude-code.txt").read_text().splitlines()
    failed = json.loads(lines[1])                       # the result of the first call, as the agent got it
    failed["message"]["content"][0].update({"is_error": True, "content": "Exit code 128\nfatal: repository not found"})
    (trial / "agent" / "claude-code.txt").write_text("\n".join([lines[0], json.dumps(failed)] + lines[2:]) + "\n")
    ops = {op["command"]: op for op in replay.file_operations(replay.calls_with_tokens(trial))}
    assert (ops["git clone missing"]["exit_code"], ops["cp x y"]["exit_code"]) == (128, 0)


def test_a_command_left_running_in_the_background_is_judged_with_the_list_it_belongs_to():
    """With `&` a shell leaves running every command joined to it by `&&`, `||` or `|` since the last `;`."""
    assert shell.action("ls && cp a b &") == "run"
    assert shell.action("python3 -m http.server 8000 &") == "run"          # run, and left running as the agent left it
    assert shell.action("npm start > /tmp/server.log 2>&1 &") == "skip"
    assert (shell.in_background("ls && cp a b &"), shell.in_background("cp a b")) == (True, False)
    assert not any(shell.in_background(command) for command in ("a && b", "a || b", "a | b", "a 2>&1", "a; b", "a &> out"))
    assert shell.in_background("a & b")
    assert (shell.action("cp a b 1>&2"), shell.action("echo x 1>&2")) == ("run", "skip")   # a stream copied, not a background


def test_a_group_left_running_takes_every_command_of_the_group():
    """A `;` inside braces or parentheses does not end the list that a trailing `&` leaves running."""
    assert shell.in_background("{ cp a b; sleep 100; } &") and shell.in_background("time ( cp a b; sleep 100 ) &")
    assert not shell.in_background("{ cp a b; sleep 100; }") and not shell.in_background("( cp a b; ls ) && ls")
    assert [waits for _, waits in shell.segments("{ cp a b; sleep 100; } & ls")] == [False, False, True]


def test_a_stream_closed_or_copied_onto_no_file_does_not_split_a_command():
    assert shell.segments("cat f 0<&- | grep x") == [("cat f 0<&- ", True), (" grep x", True)]
    assert not shell.in_background("cat f 2<&-") and shell.action("cat f 0<&-") == "skip"


def test_a_loop_over_read_only_commands_is_skipped_and_its_parts_are_judged():
    assert shell.action('cd /app/src/x && for f in output.ts output.go; do echo "=== $f ==="; cat "$f"; done') == "skip"
    assert shell.action('for f in a b; do cp "$f" "/tmp/$f.bak"; done') == "run"
    assert shell.action('while read -r line; do echo "$line"; done < list.txt') == "skip"
    assert shell.action('if [ -f x ]; then cat x; fi') == "skip"


def test_a_test_run_that_is_told_to_rewrite_its_expectations_is_run():
    """`UPDATE_EXPECT=1 cargo test` rewrites the snapshot files the tests compare with."""
    assert shell.action("UPDATE_EXPECT=1 cargo test -p core") == "run"
    assert shell.action("RECORD_SNAPSHOTS=1 npm test") == "run" and shell.action("CI=1 npm test") == "skip"


def test_a_command_that_may_change_what_git_cannot_see_is_told_apart_from_a_reader():
    """An installer or a builder changes state outside the work tree; a reader of build output changes nothing."""
    assert shell.unseen("pip install -e .[dev]") and shell.unseen("cd x && uv pip install -r requirements.txt")
    assert shell.unseen("cargo build --release") and shell.unseen("go get ./...") and shell.unseen("curl -sL https://x | sh")
    assert not shell.unseen('python3 -c "print(1)"') and not shell.unseen("cat meson-info/intro-compilers.json")
    assert not shell.unseen("ls -la ~/.m2") and not shell.unseen("")


def test_builders_that_write_into_the_work_are_run():
    """A build or a reading command that is told where to write writes; a fixer or a blessed test rewrites sources."""
    for command in ("git diff --output=patch.diff HEAD", "git log --output history.txt", "cargo clippy --fix",
                    "cargo test -- --bless", "go env -w GOFLAGS=-mod=vendor",
                    "cat <<'A' f <<'B'\nx\nA\nrm -rf y\nB\ncp a b"):
        assert shell.action(command) == "run", command
    for command in ("cargo clippy", "cargo test", "cargo build --release", "git diff --output=/tmp/p.diff", "go env"):
        assert shell.action(command) == "skip", command


def test_commands_that_write_while_looking_read_only_are_run():
    for command in ("ls 2>out", "grep x README.md 2>README.md", "cat a >&b", "echo x >&out", "cat <(cp a b)", "perl -e 'open F, \">f\"'",
                    "sed '/x/w out' f", "ruff format .", "ruff check --fix-only .", "npx jest -u",
                    "npm test -- --updateSnapshot", "npx sh -c 'cp a b'", "tree -o out.txt", "cat <> f"):
        assert shell.action(command) == "run", command
    for command in ("ls 2>/dev/null", "ls 2>&1", "sed -n 1,5p f", "ruff check .", "npx jest", "npm test", "perl -v",
                    "sort -u", "grep -rn x . | sort -u | head", "ls -u", "cat -u"):
        assert shell.action(command) == "skip", command


def test_here_documents_are_left_out_one_after_another():
    two = "cat <<'A' f <<'B'\nx\nA\ny\nB\ncp a b"
    assert shell.without_heredocs(two) == "cat <here-document> f <here-document>\ncp a b"
    # without its last line a here-document runs to the end of the command, as it does for a shell
    assert shell.without_heredocs("cat <<'EOF' > /tmp/x\nnever ends\ncp a b") == "cat <here-document> > /tmp/x"


def test_no_directory_is_carried_from_one_command_to_the_next():
    """The scaffold starts every command where the agent started; a `cd` reaches only the command it is in."""
    calls = [call("1", "Bash", {"command": "cd sub"}), call("2", "Bash", {"command": "cd sub && cp a.py b.py"})]
    ops = replay.file_operations(calls)
    assert [(op["call"], op["kind"]) for op in ops] == [(1, "shell")]      # `cd sub` alone reads nothing and writes nothing
    assert "dirs" not in ops[0] and not hasattr(shell, "directory_after")


def test_edit_text_replaces_exactly_and_refuses_what_is_missing_or_ambiguous():
    assert replay.edit_text("a = 1\nb = 1\n", "a = 1", "a = 2") == "a = 2\nb = 1\n"
    assert replay.edit_text("x\n", "y", "z") is None                      # the state is not what the agent saw
    assert replay.edit_text("n = 1\nn = 1\n", "n = 1", "n = 2") is None   # the scaffold would have refused it too
    assert replay.edit_text("n = 1\nn = 1\n", "n = 1", "n = 2", replace_all=True) == "n = 2\nn = 2\n"
    assert replay.edit_text("abc", "", "x") is None


def test_edit_text_matches_as_the_scaffold_does_on_other_line_endings_and_refuses_a_binary_file():
    crlf = "a = 1\r\nb = 1\r\n"
    assert replay.edit_text(crlf, "a = 1", "a = 2") == "a = 2\r\nb = 1\r\n"              # as it is written
    assert replay.edit_text(crlf, "a = 1\nb = 1", "a = 2\nb = 2") == "a = 2\r\nb = 2\r\n"   # with line feeds in the edit
    mixed = "a = 1\r\nb = 1\nc = 1\r\n"
    assert replay.edit_text(mixed, "a = 1\nb = 1", "x") is None               # mixed endings are not guessed
    assert replay.edit_text(mixed, "a = 1", "a = 2") == "a = 2\r\nb = 1\nc = 1\r\n"
    assert replay.edit_text("a\x00 = 1", "a", "b") is None                     # the scaffold refuses a binary file


def test_an_edit_that_adds_lines_to_a_file_with_windows_line_endings_keeps_them():
    assert replay.edit_text("a = 1\r\n", "a = 1", "a = 2\nb = 2") == "a = 2\r\nb = 2\r\n"


def test_an_edit_that_brings_windows_line_endings_into_a_file_of_line_feeds_loses_them():
    assert replay.edit_text("a = 1\nb = 1\n", "b = 1", "b = 2\r\nc = 2\r\n") == "a = 1\nb = 2\nc = 2\n\n"


def write_trial(trial: Path, triples) -> None:
    """A trial directory whose transcript holds one call per triple (id, name, input), each its own model call."""
    lines = []
    for identifier, name, parameters in triples:
        lines.append({"type": "assistant", "message": {
            "id": f"msg_{identifier}",
            "content": [{"type": "tool_use", "id": identifier, "name": name, "input": parameters}],
            "usage": {"input_tokens": 10, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0,
                      "output_tokens": 5}}})
        lines.append({"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": identifier, "content": "ok"}]}})
    (trial / "agent").mkdir(parents=True)
    (trial / "agent" / "claude-code.txt").write_text("\n".join(json.dumps(e) for e in lines) + "\n")


def test_calls_with_tokens_stamps_each_call_with_the_tokens_spent_up_to_its_model_call(tmp_path):
    trial = tmp_path / "trial"
    write_trial(trial, [("a", "Edit", {"file_path": "/app/a.py", "old_string": "1", "new_string": "2"}),
                        ("b", "Edit", {"file_path": "/app/b.py", "old_string": "1", "new_string": "2"})])
    calls = replay.calls_with_tokens(trial)
    assert [(c["id"], c["prompt_tokens"], c["output_tokens"]) for c in calls] == [("a", 10, 5), ("b", 20, 10)]


def test_calls_with_tokens_counts_a_model_call_once_however_many_events_report_it(tmp_path):
    """The transcript repeats a model call's usage on each event it emits for that call."""
    trial = tmp_path / "trial"
    write_trial(trial, [("a", "Edit", {"file_path": "/app/a.py", "old_string": "1", "new_string": "2"})])
    path = trial / "agent" / "claude-code.txt"
    first, rest = path.read_text().split("\n", 1)
    again = json.loads(first)
    again["message"]["content"][0]["id"] = "b"
    path.write_text("\n".join([first, json.dumps(again), rest]))
    assert [(c["id"], c["prompt_tokens"], c["output_tokens"]) for c in replay.calls_with_tokens(trial)] == [
        ("a", 10, 5), ("b", 10, 5)]


def test_a_model_call_that_reports_no_usage_leaves_its_calls_without_a_position(tmp_path):
    """Through some gateways every event of the transcript reports a usage of zero; that is not a position."""
    trial = tmp_path / "trial"
    write_trial(trial, [("a", "Edit", {"file_path": "/app/a.py", "old_string": "1", "new_string": "2"})])
    path = trial / "agent" / "claude-code.txt"
    path.write_text(path.read_text().replace('"input_tokens": 10', '"input_tokens": 0').replace('"output_tokens": 5', '"output_tokens": 0'))
    calls = replay.calls_with_tokens(trial)
    assert (calls[0]["prompt_tokens"], calls[0]["output_tokens"]) == (None, None)


def write_groups(trial: Path, groups: list) -> None:
    """A trial whose transcript holds, for each group, the calls (id, name, input) one model call made, with a
    usage of zero on every call: the transcript of a trial that ran through some gateways."""
    lines = []
    for number, group in enumerate(groups):
        lines.append({"type": "assistant", "message": {
            "id": f"msg_{number}", "usage": {"input_tokens": 0, "output_tokens": 0},
            "content": [{"type": "tool_use", "id": identifier, "name": name, "input": parameters}
                        for identifier, name, parameters in group]}})
    (trial / "agent").mkdir(parents=True)
    (trial / "agent" / "claude-code.txt").write_text("\n".join(json.dumps(e) for e in lines) + "\n")


def write_proxy(trial: Path, records: list) -> None:
    """The gateway's record of a trial: one line for each answer it gave, in the order it gave them, with its
    usage and the calls made in it (prompt tokens, completion tokens, cached prompt tokens, [(id, name)])."""
    lines = [{"success": True, "request_time": 1_000 + number,
              "usage": {"prompt_tokens": prompt, "completion_tokens": completion,
                        "prompt_tokens_details": {"cached_tokens": cached}},
              "response_body": {"choices": [{"message": {"tool_calls": [
                  {"type": "function", "id": identifier, "function": {"name": name, "arguments": "{}"}}
                  for identifier, name in calls]}}]}}
             for number, (prompt, completion, cached, calls) in enumerate(records)]
    (trial / "agent").mkdir(parents=True, exist_ok=True)
    (trial / "agent" / "litellm-trajectory.jsonl").write_text("\n".join(json.dumps(e) for e in lines) + "\n")


FIRST = ("a", "Edit", {"file_path": "/app/a.py", "old_string": "1", "new_string": "2"})
SECOND = ("b", "Bash", {"command": "ls"})
THIRD = ("c", "Write", {"file_path": "/app/b.py", "content": "x"})


def test_positions_come_from_the_gateway_record_of_each_model_call_by_the_id_of_its_call(tmp_path):
    """The gateway keeps the id of every call it made, so each call is placed by its own id. An answer that
    made no call spent tokens too, and counts."""
    trial = tmp_path / "trial"
    write_groups(trial, [[FIRST], [SECOND, THIRD]])                 # the second model call made two calls
    write_proxy(trial, [(100, 7, 60, [("a", "Edit")]), (50, 3, 0, []), (200, 5, 150, [("b", "Bash"), ("c", "Write")])])
    calls = replay.calls_with_tokens(trial)
    assert [(c["id"], c["prompt_tokens"], c["output_tokens"], c["cached_tokens"]) for c in calls] == [
        ("a", 100, 7, 60), ("b", 350, 15, 210), ("c", 350, 15, 210)]


def test_a_call_the_gateway_answered_twice_is_placed_where_the_answer_the_agent_took_came(tmp_path):
    """A stream the gateway cut is sent again under another id; the agent made one call."""
    trial = tmp_path / "trial"
    write_groups(trial, [[FIRST], [SECOND]])
    write_proxy(trial, [(100, 7, 60, [("x", "Edit")]), (200, 5, 150, [("y", "Bash")]), (300, 11, 100, [("a", "Edit"), ("b", "Bash")])])
    assert [(c["id"], c["output_tokens"]) for c in replay.calls_with_tokens(trial)] == [("a", 23), ("b", 23)]


def test_when_the_gateway_recorded_none_of_the_calls_the_transcript_places_them(tmp_path):
    trial = tmp_path / "trial"
    write_trial(trial, [FIRST, SECOND])
    write_proxy(trial, [(100, 7, 60, [("x", "Edit")])])
    assert [(c["id"], c["output_tokens"]) for c in replay.calls_with_tokens(trial)] == [("a", 5), ("b", 10)]


def test_a_trial_of_another_scaffold_is_placed_by_the_id_harbors_own_record_keeps(tmp_path):
    """Harbor's own record of the steps carries each call's id under another name; the gateway uses the same id."""
    trial = tmp_path / "trial"
    steps = [{"tool_calls": [{"tool_call_id": "a", "function_name": "Edit", "arguments": FIRST[2]}]},
             {"tool_calls": [{"tool_call_id": "b", "function_name": "Bash", "arguments": SECOND[2]}]}]
    (trial / "agent").mkdir(parents=True)
    (trial / "agent" / "trajectory.json").write_text(json.dumps({"steps": steps}))
    write_proxy(trial, [(100, 7, 60, [("a", "Edit")]), (200, 5, 150, [("b", "Bash")])])
    assert [(c["id"], c["output_tokens"]) for c in replay.calls_with_tokens(trial)] == [("a", 7), ("b", 12)]


def test_progress_summary_locates_the_first_correct_state_and_what_was_spent_after_it():
    points = [
        {"index": 0, "applied": True, "reward": 0.0, "output_tokens": 100},
        {"index": 1, "applied": True, "reward": 1.0, "output_tokens": 300},
        {"index": 2, "applied": True, "reward": 0.0, "output_tokens": 600},
        {"index": 3, "applied": True, "reward": 1.0, "output_tokens": 900},
    ]
    summary = replay.progress_summary(points, output_tokens=1000)
    assert summary["first_green"]["index"] == 1
    assert summary["share_after_first_green"] == 0.7
    assert (summary["ops_after_first_green"], summary["regressions_after_first_green"]) == (2, 1)
    assert (summary["final_reward"], summary["coverage"], summary["diverged_at"]) == (1.0, 1.0, None)


def test_progress_summary_names_a_replay_that_never_passed_or_left_the_agents_state():
    never = replay.progress_summary([{"index": 0, "applied": True, "reward": 0.0, "output_tokens": 100}], 400)
    assert never["first_green"] is None and never["share_after_first_green"] is None and never["ever_green"] is False

    stuck = replay.progress_summary(
        [{"index": 0, "applied": False, "reward": None, "output_tokens": 100},
         {"index": 1, "applied": True, "reward": 1.0, "output_tokens": 200}], 400)
    assert (stuck["diverged_at"], stuck["coverage"]) == (0, 0.5)
    # a state reached after the replay left the agent's own states says nothing about the agent
    assert stuck["first_green"] is None


def test_patch_signature_compares_patches_by_what_they_change_and_not_by_blob_hashes():
    patch = ("diff --git a/x.py b/x.py\nindex 1111111..2222222 100644\n--- a/x.py\n+++ b/x.py\n"
             "@@ -1,2 +1,2 @@\n context\n-old\n+new\n")
    assert replay.patch_signature(patch) == replay.patch_signature(patch.replace("1111111..2222222", "333..444"))
    assert replay.patch_signature(patch) != replay.patch_signature(patch.replace("+new", "+other"))
    assert replay.patch_signature(patch) != replay.patch_signature(patch + "+extra\n")
    assert replay.patch_signature("") == {}


def test_patch_signature_reads_a_path_that_holds_a_space():
    quoted = 'diff --git "a/sp ace.py" "b/sp ace.py"\n--- a/sp ace.py\n+++ b/sp ace.py\n@@ -1 +1 @@\n-old\n+new\n'
    plain = quoted.replace('"', "")
    assert replay.patch_signature(quoted) == replay.patch_signature(plain) == {"sp ace.py": ("+new", "-old")}


def test_patch_signature_keeps_a_removed_line_that_looks_like_no_header():
    rule = "diff --git a/x.md b/x.md\n--- a/x.md\n+++ b/x.md\n@@ -1,1 +0,0 @@\n---\n"
    assert replay.patch_signature(rule) == {"x.md": ("---",)}


def write_replay(jobs: Path, task: str, source: Path, verdict: float, output_tokens: int, rewards: list) -> None:
    """A replay job with one trial: its points all applied, with the given rewards, over a source trial."""
    agent = jobs / "run1" / f"{task}__abc" / "agent"
    agent.mkdir(parents=True)
    (source / "result.json").write_text(json.dumps({
        "task_name": task, "verifier_result": {"rewards": {"reward": verdict}},
        "agent_result": {"n_output_tokens": output_tokens}}))
    (agent / "replay.json").write_text(json.dumps({"task": task, "trial": str(source), "points": [
        {"index": i, "call": i, "applied": True, "reward": reward, "output_tokens": 100 * (i + 1), "seconds": 2.5}
        for i, reward in enumerate(rewards)]}))


def test_summarize_joins_each_replay_with_its_trial_verdict_and_token_count(tmp_path):
    jobs = tmp_path / "jobs"
    source, other = tmp_path / "trial-a", tmp_path / "trial-b"
    source.mkdir()
    other.mkdir()
    write_replay(jobs, "task-a", source, verdict=1.0, output_tokens=1000, rewards=[0.0, 1.0])
    write_replay(jobs, "task-b", other, verdict=0.0, output_tokens=900, rewards=[0.0, 1.0])   # right once, then not
    rows = {row["task"]: row for row in replay.summarize(jobs)}
    assert sorted(rows) == ["task-a", "task-b"]
    a = rows["task-a"]
    assert (a["verdict"], a["output_tokens"], a["seconds"], a["share_after_first_green"], a["job"]) == (
        1.0, 1000, 5.0, 0.8, "run1")
    # the replay's last state is what the verifier saw at the time
    assert (a["consistent"], rows["task-b"]["consistent"]) == (True, False)
    assert rows["task-b"]["ever_green"] is True


def test_a_trials_tokens_are_counted_on_the_scale_its_calls_were_placed_on(tmp_path):
    """The gateway answers more requests than the agent reports (a stream it cut is answered again); the share
    spent after a state divides by the gateway's total, the scale the state's position is on."""
    jobs = tmp_path / "jobs"
    source = tmp_path / "trial-e"
    write_trial(source, [FIRST, SECOND])
    write_proxy(source, [(100, 7, 60, [("a", "Edit")]), (200, 5, 150, [("b", "Bash")])])
    (source / "result.json").write_text(json.dumps({
        "task_name": "task-e", "verifier_result": {"rewards": {"reward": 1.0}}, "agent_result": {"n_output_tokens": 100}}))
    agent = jobs / "run1" / "task-e__abc" / "agent"
    agent.mkdir(parents=True)
    (agent / "replay.json").write_text(json.dumps({"task": "task-e", "trial": str(source), "points": [
        {"index": 0, "call": 0, "applied": True, "reward": 1.0, "output_tokens": 7, "seconds": 1.0},
        {"index": 1, "call": 1, "applied": True, "reward": 1.0, "output_tokens": 12, "seconds": 1.0}]}))
    row = replay.summarize(jobs)[0]
    assert (row["output_tokens"], row["share_after_first_green"], row["reported_output_tokens"], row["token_scale"]) == (
        12, 0.4167, 100, "gateway")


def test_a_verdict_that_is_no_number_vouches_for_nothing(tmp_path):
    assert replay.progress_summary([{"index": 0, "applied": True, "reward": 1.0, "output_tokens": 5}], 5)["first_green"]["index"] == 0
    points = [{"index": 0, "applied": True, "reward": 1.0, "output_tokens": 5}]
    jobs = tmp_path / "jobs"
    source = tmp_path / "trial-f"
    source.mkdir()
    (source / "result.json").write_text(json.dumps({"verifier_result": {"rewards": {"reward": "error"}}}))
    agent = jobs / "run1" / "task-f__abc" / "agent"
    agent.mkdir(parents=True)
    (agent / "replay.json").write_text(json.dumps({"task": "task-f", "trial": str(source), "points": points}))
    assert replay.summarize(jobs)[0]["consistent"] is None


def test_when_the_gateway_left_a_record_its_total_is_the_trials_even_if_it_is_zero(tmp_path):
    """Positions and total come from one record: the agent's own count is of another scale and is not mixed in."""
    jobs = tmp_path / "jobs"
    source = tmp_path / "trial-g"
    write_trial(source, [FIRST, SECOND])
    write_proxy(source, [(0, 0, 0, [])])                      # answers the gateway did not finish
    (source / "result.json").write_text(json.dumps({
        "task_name": "task-g", "verifier_result": {"rewards": {"reward": 1.0}}, "agent_result": {"n_output_tokens": 100}}))
    agent = jobs / "run1" / "task-g__abc" / "agent"
    agent.mkdir(parents=True)
    (agent / "replay.json").write_text(json.dumps({"task": "task-g", "trial": str(source), "points": [
        {"index": 0, "call": 0, "applied": True, "reward": 1.0, "output_tokens": 5, "seconds": 1.0}]}))
    row = replay.summarize(jobs)[0]
    assert (row["output_tokens"], row["share_after_first_green"], row["reported_output_tokens"], row["token_scale"]) == (
        0, None, 100, "gateway")


def test_a_row_says_how_many_of_its_menu_candidates_passed(tmp_path):
    jobs = tmp_path / "jobs"
    source = tmp_path / "trial-h"
    source.mkdir()
    (source / "result.json").write_text(json.dumps({"verifier_result": {"rewards": {"reward": 0.0}}}))
    agent = jobs / "run1" / "task-h__abc" / "agent"
    agent.mkdir(parents=True)
    (agent / "replay.json").write_text(json.dumps({"task": "task-h", "trial": str(source), "points": [], "menu": [
        {"undo": 3, "applied": True, "reward": 1.0}, {"undo": 2, "applied": True, "reward": 0.0}, {"undo": 1, "applied": False, "reward": None}]}))
    row = replay.summarize(jobs)[0]
    assert (row["menu_size"], row["menu_green"]) == (3, 1)


def test_summarize_does_not_vouch_for_a_replay_that_left_the_agents_states(tmp_path):
    jobs = tmp_path / "jobs"
    source = tmp_path / "trial-c"
    source.mkdir()
    write_replay(jobs, "task-c", source, verdict=1.0, output_tokens=500, rewards=[0.0])
    (jobs / "run1" / "task-c__abc" / "agent" / "replay.json").write_text(json.dumps({
        "task": "task-c", "trial": str(source), "points": [
            {"index": 0, "call": 0, "applied": True, "reward": 0.0, "output_tokens": 100, "seconds": 1.0},
            {"index": 1, "call": 1, "applied": False, "reward": None, "output_tokens": 200, "seconds": None}]}))
    row = replay.summarize(jobs)[0]
    assert (row["consistent"], row["diverged_at"], row["coverage"]) == (None, 1, 0.5)


def test_summarize_reads_each_points_place_in_the_trial_from_the_trial_itself(tmp_path):
    """A replay file is read long after it was written; where a call sits in the trial is the trial's to say."""
    jobs = tmp_path / "jobs"
    source = tmp_path / "trial-d"
    write_trial(source, [("a", "Edit", {"file_path": "/app/a.py", "old_string": "x = 1", "new_string": "x = 2"}),
                         ("b", "Edit", {"file_path": "/app/a.py", "old_string": "x = 2", "new_string": "x = 3"})])
    (source / "result.json").write_text(json.dumps({
        "task_name": "task-d", "verifier_result": {"rewards": {"reward": 1.0}}, "agent_result": {"n_output_tokens": 12}}))
    agent = jobs / "run1" / "task-d__abc" / "agent"
    agent.mkdir(parents=True)
    (agent / "replay.json").write_text(json.dumps({"task": "task-d", "trial": str(source), "points": [
        {"index": 0, "call": 0, "applied": True, "reward": 0.0, "output_tokens": 999, "seconds": 1.0},
        {"index": 1, "call": 1, "applied": True, "reward": 1.0, "output_tokens": 999, "seconds": 1.0}]}))
    row = replay.summarize(jobs)[0]
    assert (row["first_green"]["output_tokens"], round(row["share_after_first_green"], 4)) == (10, 0.1667)
