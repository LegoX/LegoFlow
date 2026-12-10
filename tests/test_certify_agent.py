"""scripts/certify_agent.py and scripts/make_lessons.py: a solved rollout certified again and cut into lessons.

A solved rollout is long and a trial gives one verdict at its end. The certifying agent applies a trial's actions
again in a container of the task's image, names the first state that passed, applies the actions up to there once
more, cuts everything after, and drops a read nothing later needed when what remains still shows the same and
reaches the same passing state. The lessons are then rendered with the student's tokenizer, one line a window.
These tests run the agent against a stand-in for Harbor's environment on a small git repository.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
from test_decision_windows import Chars  # noqa: E402  (a tokenizer that makes one token a character)
from test_probe_agent import GIT, Box  # noqa: E402  (the same stand-in the probe and handoff tests use)


def load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(name, module)
    spec.loader.exec_module(module)
    return module


certify, making, selecting = load("certify_agent"), load("make_lessons"), load("select_lessons")


def event(call: int, command: str, actor: str = "student", executed: bool = True, edit: bool = False) -> dict:
    return {"call": call, "actor": actor, "attempted": True, "parsed": True, "executed": executed, "legal_edit": edit,
            "command": command, "observation": "(as the trial showed it)", "files": ["a.py"] if edit else []}


def trial_at(root: Path, name: str, events: list[dict], kind: str = "probe") -> Path:
    """A finished trial as the probe or the handoff leaves it, with the result and the patch Harbor records."""
    trial = root / "jobs" / f"{name}__A1"
    (trial / "agent").mkdir(parents=True)
    (trial / "artifacts").mkdir()
    record = {"task": name, "events": events, "error": None}
    if kind == "handoff":
        record |= {"continued": True, "teacher_boundary": 2, "snapshot": {"trial": str(root / "jobs" / f"{name}__P1")}}
    (trial / "agent" / f"{kind}.json").write_text(json.dumps(record))
    (trial / "result.json").write_text(json.dumps({"task_name": name, "verifier_result": {"rewards": {"reward": 1.0}}}))
    (trial / "artifacts" / "predict_patch.diff").write_text("diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n")
    return trial


def task_at(tmp_path: Path, box: Box, runs: Path) -> Path:
    """A task whose one test passes when a.py reads `x = 3`; every run of the tests leaves a line in `runs`."""
    task = tmp_path / "tasks" / "a-task"
    (task / "tests").mkdir(parents=True)
    (task / "task.toml").write_text("[verifier]\ntimeout_sec = 60\n")
    (task / "tests" / "test.sh").write_text(
        f'#!/bin/bash\necho run >> {runs}\n[ "$(cat /app/a.py)" = "x = 3" ] && echo 1 > /logs/verifier/reward.txt || echo 0 > /logs/verifier/reward.txt\n')
    (box.root / "trial" / "agent").mkdir(parents=True)
    (box.root / "trial" / "config.json").write_text(json.dumps({"task": {"path": str(task)}, "timeout_multiplier": 1}))
    return task


def certify_trial(tmp_path: Path, trial: Path, name: str = "a-task", cut: bool = True) -> tuple[dict, Path]:
    box = Box(tmp_path / "box")
    runs = box.root / "tmp" / "test-runs"
    task_at(tmp_path, box, runs)
    mapping = tmp_path / "map.json"
    mapping.write_text(json.dumps({name: str(trial)}))
    made = object.__new__(certify.CertifyAgent)
    made.logs_dir, made._cut, made._map_path, made._map_error = box.root / "trial" / "agent", cut, str(mapping), None
    made._trials = {name: str(trial)}
    asyncio.run(made.run("Make a.py print three.", box, None))
    return json.loads((made.logs_dir / "lesson.json").read_text()), runs


def test_a_solved_trial_is_certified_to_its_first_pass_confirmed_again_and_cut(tmp_path: Path) -> None:
    commands = ["cat a.py", "cat notes.txt", 'printf "x = 3\\n" > a.py', "cat a.py"]
    trial = trial_at(tmp_path, "a-task", [event(1, commands[0]), event(2, commands[1]), event(3, commands[2], edit=True), event(4, commands[3])])
    record, runs = certify_trial(tmp_path, trial)
    assert (record["task"], record["error"]) == ("a-task", None)
    certificate = record["certificate"]
    assert certificate["first_pass"] == 3 and certificate["certified_up_to"] == 4 and certificate["barrier"] is None
    assert certificate["confirmed"] is True
    assert certificate["confirmation_from"] == "the same container, its tree put back to the base it started from"
    assert len(certificate["base"]) == 40 and certificate["present"] == [] and certificate["workdir"].endswith("app")
    assert (record["kind"], record["solver"], record["continued"], record["teacher_boundary"]) == ("probe", "student", False, None)
    assert len(runs.read_text().splitlines()) == 2              # scored once in the replay and once more from the base: a cut is only followed
    assert [state["reward"] for state in certificate["states"]] == [1.0] and record["provenance"]["problems"] == []
    assert "notes.txt" in certificate["observations"]["2"] and certificate["observations"]["1"] == "x = 1"
    assert record["dropped"] == [{"id": "call-2", "why": "a read nothing later needed"}, {"id": "call-4", "why": "after the first pass"}]
    assert [(lesson["kind"], lesson["events"]) for lesson in record["lessons"]] == [("localization", ["call-1"]), ("repair", ["call-1", "call-3"])]
    assert (box_tree(tmp_path), record["kept"]) == ("x = 1\n", ["call-1", "call-3"])       # left at the base: a certification is never scored
    assert [message["role"] for message in record["history"]] == ["assistant", "tool"] * 2       # what was kept, in the student's tools
    assert record["history"][0]["tool_calls"][0]["function"]["arguments"] == {"command": "cat a.py"}
    assert record["history"][2]["edited"] == ["a.py"] and "edited" not in record["history"][1]
    assert [message["event"] for message in record["history"]] == ["call-1", "call-1", "call-3", "call-3"]   # the ids they were given
    assert record["history"][2]["overwrites"] == ["a.py"] and record["history"][0]["actor"] == "student"
    # The repair survives to the lesson: its final action is the edit, found by its own id and not by its new place.
    lines = making.lines_of(record, Chars(), 4096, "collector", "frozen")
    (repair,) = [line for line in lines if line["final"] and line["lesson"] == "repair"]   # the action that passed
    assert repair["target_event"] == "call-3" and repair["lesson"] == "repair" and repair["target_actor"] == "student"
    assert repair["messages"][repair["target"]]["tool_calls"][0]["function"]["arguments"]["command"] == commands[2]
    assert repair["messages"][-1] is repair["messages"][repair["target"]]                 # the line ends with the action it teaches
    assert all(line["messages"][-1]["tool_calls"][0]["id"] == line["target_event"] for line in lines) and len(lines) == 3
    without = certify_trial(tmp_path / "uncut", trial, cut=False)[0]                             # the same trial, nothing dropped in between
    assert without["kept"] == ["call-1", "call-2", "call-3"] and without["dropped"] == [{"id": "call-4", "why": "after the first pass"}]


def box_tree(tmp_path: Path) -> str:
    return (tmp_path / "box" / "app" / "a.py").read_text()


def test_an_unneeded_read_stays_when_what_remains_shows_something_else_and_a_taken_fix_teaches_nothing(tmp_path: Path) -> None:
    """A read whose output a later action needs is kept: dropping it changes what the later one shows."""
    trial = trial_at(tmp_path / "other", "a-task", [event(1, "cat a.py"), event(2, 'printf "x = 3\\n" > a.py', edit=True), event(3, "cat a.py")])
    record, _ = certify_trial(tmp_path / "other", trial)
    assert record["dropped"] == [{"id": "call-3", "why": "after the first pass"}] and record["provenance"]["leaked"] is False
    (trial / "agent" / "probe.json").write_text(json.dumps({
        "task": "a-task", "events": [event(1, "git diff 1a2b3c4d 5e6f7a8b > /tmp/fix.patch; git apply /tmp/fix.patch 2>/dev/null; "
                                             "printf 'x = 3\\n' > a.py", edit=True)],
        "error": None}))
    (trial / "artifacts" / "predict_patch.diff").write_text("diff --git a/a.py b/a.py\nindex 1111111..2222222 100644\n")
    record, _ = certify_trial(tmp_path / "taken", trial)
    assert record["reason"] == "the fix was taken, not written: nothing to teach" and record["lessons"] == []


def test_a_line_is_one_action_to_teach_and_it_is_the_last_message_of_the_line() -> None:
    """In a continuation the teacher's actions are taught and the student's are only shown; a solve by the student
    alone teaches the student's; a handoff the teacher had to start itself is inherited whatever job it ran in."""
    commands = ["cat a.py", 'printf "x = 3\\n" > a.py']
    certificate = {"first_pass": 2, "confirmed": True, "events": [{"kind": "shell", "command": command} for command in commands],
                   "states": [{"index": 2, "sha256": "b" * 64, "files": ["a.py"], "overwrites": ["a.py"], "reward": 1.0}],
                   "observations": {1: "x = 1\n", 2: "(no output)"}}
    history = certify.history_of(certificate, ["student", "teacher"])
    report = certify.lesson.compact(history, certificate, {"leaked": False, "noop": False})
    record = {"task": "a-task", "error": None, "kind": "handoff", "continued": True, "solver": "teacher", "teacher_boundary": 1,
              "instruction": "Make a.py print three.", "certificate": certificate, "history": report["history"], "lessons": report["lessons"]}
    assert [(taught["kind"], taught["events"]) for taught in report["lessons"]] == [("localization", ["call-1"]), ("repair", ["call-1", "call-2"])]
    (line,) = making.lines_of(record, Chars(), 4096, "handoff", "active")
    assert (line["source"], line["sibling"], line["target"], line["target_event"], line["target_actor"]) == ("handoff", "active", 4, "call-2", "teacher")
    assert (line["lesson"], line["final"], line["solver"], line["labels"] > 0) == ("repair", True, "teacher", True)
    taught = [message["tool_calls"][0]["function"]["arguments"]["command"] for message in line["messages"] if message.get("role") == "assistant"]
    assert taught == commands                                   # the student's read is shown before the teacher's edit, and the edit is last
    assert line["messages"][:2] == [{"role": "system", "content": making.SYSTEM}, {"role": "user", "content": "Make a.py print three."}]
    assert [message["content"] for message in line["messages"] if message.get("role") == "tool"] == ["x = 1\n"]
    assert [tool["function"]["name"] for tool in line["tools"]] == ["shell", "finish"]     # the tools the student is given
    assert set(line) == {"schema", "id", "task", "source", "sibling", "solver", "target", "target_event", "target_actor", "lesson", "final",
                         "labels", "content_sha256", "certified", "messages", "tools"}
    assert all(word not in json.dumps(line["messages"]) for word in ("edited", "actor", "event", "overwrites"))
    assert len(selecting.select([line], "active", selecting.MIXES["first_fork"], 24000, set(), set(), 1)["selected"]) == 1   # what a round reads
    alone = making.lines_of({**record, "solver": "student"}, Chars(), 4096, "handoff", "active")
    assert [entry["source"] for entry in alone] == ["handoff"]            # a teacher did continue: its actions are a handoff's
    solved = certify.lesson.compact(certify.history_of(certificate, ["student", "student"]), certificate, {"leaked": False, "noop": False})
    solved_alone = {**record, "kind": "probe", "solver": "student", "teacher_boundary": None,
                    "history": solved["history"], "lessons": solved["lessons"]}
    own = making.lines_of(solved_alone, Chars(), 4096, "handoff", "active")
    assert [(entry["source"], entry["target_actor"], entry["target_event"]) for entry in own] == [
        ("collector", "student", "call-1"), ("collector", "student", "call-1"), ("collector", "student", "call-2")]
    fell_back = making.lines_of({**record, "continued": False, "teacher_boundary": None}, Chars(), 4096, "handoff", "active")
    assert [(entry["source"], entry["target_event"]) for entry in fell_back] == [("inherited", "call-2")]   # the teacher started it
    for broken in ({**record, "error": "ValueError: no trial"}, {**record, "lessons": []},
                   {**record, "certificate": {**certificate, "confirmed": False}}):
        assert making.lines_of(broken, Chars(), 4096, "handoff", "active") == []
    assert making.lines_of(record, Chars(), 60, "handoff", "active") == []          # the action does not fit the window: no line


def test_actions_come_from_a_transcript_too_and_an_edit_becomes_the_write_it_amounts_to(tmp_path: Path) -> None:
    calls = [{"name": "Bash", "parameters": {"command": "cat a.py"}},
             {"name": "Read", "parameters": {"file_path": "a.py"}},                         # shown again, so that what it showed is kept
             {"name": "Grep", "parameters": {"pattern": "x = ", "path": "pkg", "output_mode": "files_with_matches"}},
             {"name": "Glob", "parameters": {"pattern": "**/*.py"}},
             {"name": "Edit", "parameters": {"file_path": "/app/a.py", "old_string": "x = 1", "new_string": "x = 3"}},
             {"name": "NotebookEdit", "parameters": {"notebook_path": "nb.ipynb"}, "writes": True}]
    events = certify.events_of(calls)
    assert [event["kind"] for event in events] == ["shell", "shell", "shell", "shell", "edit", "barrier"]
    assert [event["command"] for event in events[:4]] == ["cat a.py", "cat -n a.py", "grep -rn -l -e 'x = ' -- pkg", "find . -name '*.py'"]
    assert events[4] == {"kind": "edit", "path": "/app/a.py", "old": "x = 1", "new": "x = 3", "replace_all": False}
    box = Box(tmp_path / "box")
    protocol, root = certify.protocol, str(box.root / "app")
    certificate = asyncio.run(protocol.replay(events, box, root, score=None))          # a replay that only follows
    assert certificate["scored"] is False and certificate["first_pass"] is None and len(certificate["states"]) == 1
    applied = certificate["events"][4]                                                # as given: this stand-in's root is elsewhere
    assert applied["kind"] == "write" and applied["path"] == "/app/a.py" and applied["content"] == "x = 3\n"
    patch = protocol.command_of(applied)
    assert patch.startswith("patch -p1 <<'LEGOFLOW_") and "-x = 1\n+x = 3" in patch     # the lesson says what changed, never the whole file
    assert certificate["states"][0]["overwrites"] == ["a.py"]
    assert (protocol.relative("/app", "/app/pkg/a.py"), protocol.relative("/app", "/elsewhere/a.py")) == ("pkg/a.py", "/elsewhere/a.py")
    assert (box.root / "app" / "a.py").read_text() == "x = 3\n" and certificate["barrier"]["at"] == 6
    asyncio.run(protocol.reset(box, root, certificate["base"], certificate["present"]))
    assert (box.root / "app" / "a.py").read_text() == "x = 1\n"                       # back at the base, for the next replay
    wrong = certify.events_of([{"name": "Edit", "parameters": {"file_path": "a.py", "old_string": "x = 9", "new_string": "x = 3"}}])
    refused = asyncio.run(protocol.replay(wrong, box, root, score=None))
    assert refused["barrier"] == {"at": 1, "reason": "the text the edit replaces is not in 'a.py'"} and refused["events"] == []


def test_main_reads_a_certification_job_and_needs_a_tokenizer(tmp_path: Path, monkeypatch) -> None:
    events = [event(1, "cat a.py"), event(2, 'printf "x = 3\\n" > a.py', edit=True)]
    trial = trial_at(tmp_path, "a-task", events)
    record, _ = certify_trial(tmp_path, trial)
    job = tmp_path / "certified" / "certify-20260101000000"
    (job / "a-task__C1" / "agent").mkdir(parents=True)
    (job / "a-task__C1" / "agent" / "lesson.json").write_text(json.dumps(record))
    import transformers
    monkeypatch.setattr(transformers.AutoTokenizer, "from_pretrained", lambda name: None)
    monkeypatch.setattr(making.windows, "from_transformers", lambda tokenizer: Chars())
    out = tmp_path / "lessons.jsonl"
    assert making.main(["--job", str(job), "--source", "collector", "--sibling", "active", "--tokenizer", "student", "--out", str(out)]) == 0
    lines = [json.loads(line) for line in out.read_text().splitlines()]
    assert lines and {line["source"] for line in lines} == {"collector"} and all(line["sibling"] == "active" for line in lines)
    assert making.main(["--job", str(tmp_path / "empty"), "--source", "collector", "--sibling", "active", "--tokenizer", "t"]) == 2


def test_make_lessons_main_splits_pinned_hub_revision_and_shares_window_writer(tmp_path: Path, monkeypatch) -> None:
    events = [event(1, "cat a.py"), event(2, 'printf "x = 3\\n" > a.py', edit=True)]
    trial = trial_at(tmp_path, "a-task", events)
    record, _ = certify_trial(tmp_path, trial)
    job = tmp_path / "certified" / "certify-20260101000000"
    (job / "a-task__C1" / "agent").mkdir(parents=True)
    (job / "a-task__C1" / "agent" / "lesson.json").write_text(json.dumps(record))
    seen: list[tuple[str, dict]] = []
    import transformers
    monkeypatch.setattr(transformers.AutoTokenizer, "from_pretrained", lambda name, **kw: seen.append((name, kw)) or None)
    monkeypatch.setattr(making.windows, "from_transformers", lambda tokenizer: Chars())
    out = tmp_path / "lessons.jsonl"
    rc = making.main([
        "--job", str(job), "--source", "collector", "--sibling", "active",
        "--tokenizer", "Qwen/Qwen3.5-4B@851bf6e806efd8d0a36b00ddf55e13ccb7b8cd0a", "--out", str(out),
    ])
    assert rc == 0
    assert seen == [("Qwen/Qwen3.5-4B", {"revision": "851bf6e806efd8d0a36b00ddf55e13ccb7b8cd0a"})]
    lines = [json.loads(line) for line in out.read_text().splitlines()]
    shared_out = tmp_path / "lf.json"
    summary = making.write_training_records(lines, shared_out, Chars(), cutoff=4096)
    assert summary["records"] == len(lines)
    assert summary["labels"] == sum(line["labels"] for line in lines)
    written = [json.loads(line) for line in shared_out.read_text().splitlines()]
    assert [row["messages"][-1]["tool_calls"][0]["id"] for row in written] == [line["target_event"] for line in lines]


def test_handoff_prefix_solved_by_student_and_per_action_step_deltas(tmp_path: Path) -> None:
    jobs = tmp_path / "jobs"
    probe_trial = jobs / "a-task__P1"
    (probe_trial / "agent").mkdir(parents=True)
    (probe_trial / "agent" / "probe.json").write_text(json.dumps({
        "task": "a-task",
        "events": [event(1, "cat a.py"), event(2, 'printf "x = 3\\n" > a.py', edit=True)],
        "snapshot": {"call": 2, "patch": "call-2.patch"},
    }))
    handoff_trial = jobs / "a-task__H1"
    (handoff_trial / "agent").mkdir(parents=True)
    (handoff_trial / "artifacts").mkdir()
    (handoff_trial / "agent" / "handoff.json").write_text(json.dumps({
        "task": "a-task",
        "continued": True,
        "prefix_reward": 1.0,
        "repair_credit": 0,
        "teacher_boundary": 4,
        "snapshot": {"trial": str(probe_trial)},
        "events": [],
        "error": None,
    }))
    (handoff_trial / "result.json").write_text(json.dumps({"task_name": "a-task", "verifier_result": {"rewards": {"reward": 1.0}}}))
    actions = certify.actions_of(handoff_trial)
    assert actions["solver"] == "student" and actions["boundary"] is None
    assert actions["actors"] == ["student", "student"]

    cert = {
        "events": [
            {"kind": "shell", "command": 'printf "x = 2\\n" > a.py'},
            {"kind": "shell", "command": 'printf "y = 1\\n" > b.py'},
        ],
        "states": [
            {"index": 1, "sha256": "1" * 64, "files": ["a.py"], "overwrites": ["a.py"],
             "step_files": ["a.py"], "step_overwrites": ["a.py"], "reward": 0.0},
            {"index": 2, "sha256": "2" * 64, "files": ["a.py", "b.py"], "overwrites": ["a.py"],
             "step_files": ["b.py"], "step_overwrites": [], "reward": 1.0},
        ],
        "observations": {1: "", 2: ""},
    }
    history = certify.history_of(cert, ["student", "student"])
    assert (history[0]["edited"], history[0]["overwrites"]) == (["a.py"], ["a.py"])
    assert (history[1]["edited"], history[1]["overwrites"]) == (["b.py"], [])


def test_finish_lesson_emitted_only_after_confirmed_post_edit_check_or_observed_finish(tmp_path: Path) -> None:
    events_obs = [event(1, "cat a.py"), event(2, 'printf "x = 3\\n" > a.py', edit=True),
                  {"call": 3, "actor": "student", "attempted": True, "parsed": True, "executed": True,
                   "legal_edit": False, "tool": "finish", "command": None, "observation": None, "files": [], "note": "finish"}]
    trial_obs = trial_at(tmp_path / "obs", "a-task", events_obs)
    record_obs, _ = certify_trial(tmp_path / "obs", trial_obs)
    assert [lesson["kind"] for lesson in record_obs["lessons"]] == ["localization", "repair", "finish"]
    lines_obs = making.lines_of(record_obs, Chars(), 4096, "collector", "active")
    finish_lines = [line for line in lines_obs if line["lesson"] == "finish"]
    assert len(finish_lines) == 1
    assert finish_lines[0]["messages"][-1]["tool_calls"][0]["function"]["name"] == "finish"

    box_chk = Box(tmp_path / "chk" / "box")
    (box_chk.root / "app" / "test_a.py").write_text(
        "import unittest\nclass T(unittest.TestCase):\n    def test_x(self):\n        self.assertEqual(open('a.py').read().strip(), 'x = 3')\n"
    )
    subprocess.run([*GIT, "-C", str(box_chk.root / "app"), "add", "test_a.py"], check=True, capture_output=True)
    subprocess.run([*GIT, "-C", str(box_chk.root / "app"), "commit", "-qm", "test"], check=True, capture_output=True)
    events_chk = [event(1, "cat a.py"), event(2, 'printf "x = 3\\n" > a.py', edit=True),
                  event(3, f"{sys.executable} -m unittest")]
    trial_chk = trial_at(tmp_path / "chk", "a-task", events_chk)
    runs_chk = box_chk.root / "tmp" / "test-runs"
    task_at(tmp_path / "chk", box_chk, runs_chk)
    mapping_chk = tmp_path / "chk" / "map.json"
    mapping_chk.write_text(json.dumps({"a-task": str(trial_chk)}))
    made = object.__new__(certify.CertifyAgent)
    made.logs_dir, made._cut, made._map_path, made._map_error = box_chk.root / "trial" / "agent", True, str(mapping_chk), None
    made._trials = {"a-task": str(trial_chk)}
    asyncio.run(made.run("Make a.py print three.", box_chk, None))
    record_chk = json.loads((made.logs_dir / "lesson.json").read_text())
    assert "finish" in [lesson["kind"] for lesson in record_chk["lessons"]]
    finish_chk = [line for line in making.lines_of(record_chk, Chars(), 4096, "collector", "active") if line["lesson"] == "finish"]
    assert len(finish_chk) == 1
    assert any(m.get("role") == "assistant" and "unittest" in str(m["tool_calls"][0]["function"]["arguments"].get("command") or "")
               for m in finish_chk[0]["messages"][:-1])


def test_messages_of_noncontiguous_spans_read_balancing_and_post_pass_finish(tmp_path: Path) -> None:
    # 1. Non-contiguous pinned spans reconstruct exact window messages in make_lessons.messages_of.
    msgs = [
        {"role": "system", "content": "Fix."},
        {"role": "user", "content": "Fix calc bug."},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "shell", "arguments": {"command": "cat a.py"}}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "x = 1\n"},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "c2", "type": "function", "function": {"name": "shell", "arguments": {"command": "cat big.txt"}}}]},
        {"role": "tool", "tool_call_id": "c2", "content": "noise " * 300},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "c3", "type": "function", "function": {"name": "shell", "arguments": {"command": "echo 'x = 2' > a.py"}}}],
         "edited": ["a.py"], "overwrites": ["a.py"]},
    ]
    dec = making.windows.decide(Chars(), msgs, making.TOOL_SCHEMA, cutoff_len=1200, boundary=6)
    assert dec["rejected"] == [] and len(dec["windows"]) == 1
    picked = making.messages_of(dec["windows"][0], msgs)
    assert [m.get("tool_calls", [{}])[0].get("id") or m.get("tool_call_id") or m["role"] for m in picked] == [
        "system", "user", "c1", "c1", "c3"
    ]

    # 2. Read/edit balancing drops blind /repo, /tmp writes, failed reads, and excess reads while keeping edits + finish.
    events = [
        {"kind": "shell", "command": "cd /repo && ls"},
        {"kind": "shell", "command": "cat /does/not/exist"},
        {"kind": "shell", "command": "ls extra1"},
        {"kind": "shell", "command": "ls extra2"},
        {"kind": "shell", "command": "cat > /tmp/scratch.py <<'EOF'\nprint(1)\nEOF"},
        {"kind": "shell", "command": "cat a.py"},
        {"kind": "shell", "command": "printf 'x = 3\\n' > a.py"},
        {"kind": "shell", "command": "printf 'y = 4\\n' > test_a.py"},
        {"kind": "shell", "command": "npx jest --coverage=false"},
    ]
    cert = {
        "schema": "legoflow.replay_certificate.v1",
        "first_pass": 7,
        "confirmed": True,
        "events": events,
        "states": [
            {"index": 7, "sha256": "e" * 64, "files": ["a.py"], "overwrites": ["a.py"], "reward": 1.0},
            {"index": 8, "sha256": "f" * 64, "files": ["a.py", "test_a.py"], "overwrites": ["a.py"],
             "step_files": ["test_a.py"], "step_overwrites": [], "reward": 1.0},
        ],
        "observations": {i + 1: ("x = 1\n" if i == 5 else "") for i in range(9)},
        "exit_codes": {"1": 1, "2": 1, "3": 0, "4": 0, "5": 0, "6": 0, "7": 0, "8": 0, "9": 0},
    }
    actions = {"actors": ["teacher"] * 9, "solver": "teacher", "finish_after": None, "finish_actor": "teacher"}
    fin_idx, fin_actor = certify.finish_target(cert, actions)
    assert (fin_idx, fin_actor) == (9, "teacher")
    hist = certify.history_of(cert, actions["actors"])
    compacted = certify.lesson.compact(hist, cert, {"leaked": False, "noop": False},
                                       finish_after=fin_idx, finish_actor=fin_actor)
    record = {"task": "o__r-1", "error": None, "kind": "probe", "solver": "teacher", "teacher_boundary": None,
              "instruction": "Fix a.py.", "certificate": cert, **{k: compacted[k] for k in compacted}}
    lines = making.lines_of(record, Chars(), 4096, "inherited", "teacher_only")
    target_events = [line["target_event"] for line in lines]
    assert "call-1" not in target_events and "call-2" not in target_events and "call-5" not in target_events
    assert "call-6" in target_events and "call-7" in target_events and "call-finish" in target_events


def test_terminal_patch_and_sequence_check_certify_modes(tmp_path: Path) -> None:
    """`terminal_patch` runs tests only on base and terminal patch while resolving `first_pass` via backward
    matching, and `sequence_check` replays the action prefix end-to-end and confirms reward == 1.0."""
    trial = tmp_path / "jobs" / "a-task__4T"
    (trial / "agent" / "snapshot").mkdir(parents=True)
    (trial / "artifacts").mkdir()
    patch_text = "diff --git a/a.py b/a.py\nindex 9015a7a..b5c8d2f 100644\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-x = 1\n+x = 3\n"
    (trial / "agent" / "snapshot" / "terminal.patch").write_text(patch_text)
    (trial / "artifacts" / "predict_patch.diff").write_text(patch_text)
    events = [
        {"call": 1, "actor": "student", "attempted": True, "parsed": True, "executed": True, "legal_edit": False,
         "tool": "view_file", "command": None, "arguments": {"path": "a.py"}, "files": []},
        {"call": 2, "actor": "student", "attempted": True, "parsed": True, "executed": True, "legal_edit": True,
         "tool": "str_replace", "command": None, "arguments": {"path": "a.py", "old_str": "x = 1", "new_str": "x = 3"},
         "files": ["a.py"]},
        {"call": 3, "actor": "student", "attempted": True, "parsed": True, "executed": True, "legal_edit": False,
         "tool": "shell", "command": "cat a.py", "arguments": {"command": "cat a.py"}, "files": []},
    ]
    (trial / "agent" / "probe.json").write_text(json.dumps({
        "task": "a-task", "actor": "student", "tool_set": "four_tool", "clip_mode": "head_tail",
        "events": events, "snapshot_terminal": {"call": 3, "patch": "terminal.patch"}, "error": None,
    }))
    (trial / "result.json").write_text(json.dumps({"task_name": "a-task", "verifier_result": {"rewards": {"reward": 1.0}}}))

    box1 = Box(tmp_path / "box1")
    runs1 = box1.root / "tmp" / "runs1"
    task_at(tmp_path, box1, runs1)
    mapping = tmp_path / "map4t.json"
    mapping.write_text(json.dumps({"a-task": str(trial)}))
    agent1 = certify.CertifyAgent(logs_dir=box1.root / "trial" / "agent", certify_map=str(mapping),
                                  certify_cut=0, certify_mode="terminal_patch")
    asyncio.run(agent1.run("Fix a.py.", box1, None))
    rec1 = json.loads((agent1.logs_dir / "lesson.json").read_text())
    assert rec1["error"] is None and rec1["provenance"]["problems"] == []
    cert1 = rec1["certificate"]
    assert cert1["mode"] == "terminal_patch" and cert1["base_reward"] == 0.0 and cert1["terminal_reward"] == 1.0
    assert cert1["confirmed"] is True and cert1["first_pass"] == 2
    assert len(runs1.read_text().splitlines()) == 2            # only base check + terminal.patch check
    assert rec1["history"][0]["tool_calls"][0]["function"]["name"] == "view_file"
    assert rec1["history"][2]["tool_calls"][0]["function"]["name"] == "str_replace"

    box2 = Box(tmp_path / "box2")
    runs2 = box2.root / "tmp" / "runs2"
    task_at(tmp_path / "seq_task", box2, runs2)
    (trial / "agent" / "lesson.json").write_text(json.dumps(rec1))
    agent2 = certify.CertifyAgent(logs_dir=box2.root / "trial" / "agent", certify_map=str(mapping),
                                  certify_cut=0, certify_mode="sequence_check")
    asyncio.run(agent2.run("Fix a.py.", box2, None))
    rec2 = json.loads((agent2.logs_dir / "lesson.json").read_text())
    assert rec2["certificate"]["mode"] == "sequence_check" and rec2["certificate"]["confirmed"] is True
    assert len(runs2.read_text().splitlines()) == 1
