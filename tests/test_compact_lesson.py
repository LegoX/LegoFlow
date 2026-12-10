"""scripts/compact_lesson.py: what a rollout still teaches once what it did not need is cut out.

A solved rollout is long: it searches, reads what turns out to matter, reads what does not, repairs, and talks
about it afterwards. The lesson keeps what later work needed: the search that exposed the path the repair edits,
the reads of that path and the repair up to the first state that passed. Everything after that is cut. A read in
between is dropped only when a replay of what remains shows the same observations and reaches the same passing
state. The model's private reasoning is never part of a lesson, and a fix that was taken rather than written
gives none.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
from test_probe_agent import GIT, Box  # noqa: E402  (the same stand-in the other agent tests use)


def load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(name, module)
    spec.loader.exec_module(module)
    return module


protocol, compact = load("replay_protocol"), load("compact_lesson")

FIXED = "def add(a, b):\n    return a + b\n"
EVENTS = [{"kind": "shell", "command": "grep -rn 'def add' pkg"},      # the search that exposes the needed path
          {"kind": "shell", "command": "cat README.md"},              # a read nothing later needs
          {"kind": "shell", "command": "cat pkg/calc.py"},            # the read of the file the repair edits
          {"kind": "write", "path": "pkg/calc.py", "content": FIXED},  # the repair
          {"kind": "shell", "command": "echo all tests pass, done"}]  # the narration after the pass


def repository(root: Path) -> tuple[Box, Path]:
    """A repository with the bug, and a task whose test passes once the repair is in."""
    box = Box(root / "box")
    repo = box.root / "app"
    (repo / "pkg").mkdir()
    (repo / "pkg" / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    (repo / "README.md").write_text("usage: import pkg.calc\n")
    subprocess_run = __import__("subprocess").run
    subprocess_run([*GIT, "-C", str(repo), "add", "-A"], check=True, capture_output=True)
    subprocess_run([*GIT, "-C", str(repo), "commit", "-qm", "bug"], check=True, capture_output=True)
    task = root / "tasks" / "calc-1"
    (task / "tests").mkdir(parents=True, exist_ok=True)
    (task / "task.toml").write_text("[verifier]\ntimeout_sec = 60\n")
    (task / "tests" / "test.sh").write_text(
        '#!/bin/bash\n[ "$(cat /app/pkg/calc.py)" = "$(printf "def add(a, b):\\n    return a + b\\n")" ] '
        '&& echo 1 > /logs/verifier/reward.txt || echo 0 > /logs/verifier/reward.txt\n')
    return box, task


def scorer_of(task: Path):
    async def score(environment) -> tuple[float | None, str | None]:
        reward, _, note = await protocol.tools.container.score(environment, task, "protocol", 60.0)
        return reward, note
    return score


def replayer_of(root: Path, task: Path):
    """A fresh container of the image for every replay the lesson asks for."""
    count = [0]

    def replay(events: list[dict]) -> dict:
        count[0] += 1
        box, _ = repository(root / f"fresh-{count[0]}")
        return asyncio.run(protocol.replay(events, box, str(box.root / "app"), scorer_of(task)))
    return replay


def history_of(events: list[dict], certificate: dict, reasoning_at: set[int] | None = None) -> list[dict]:
    """The public history as a rollout leaves it: one entry an event, with the state it left."""
    reasoning_at = reasoning_at or set()
    return [{"id": 100 + index, "index": index, "actor": "teacher", "replay": events[index - 1],
             "observation": certificate["observations"][index],
             "edited": next((state["files"] for state in certificate["states"] if state["index"] == index), []),
             "reasoning": "<think>which file? the one grep showed</think>" if index in reasoning_at else None}
            for index in range(1, len(events) + 1)]


def test_the_search_and_the_repair_survive_and_a_read_nothing_needs_goes_only_when_a_replay_agrees(tmp_path: Path) -> None:
    box, task = repository(tmp_path)
    certificate = asyncio.run(protocol.replay(EVENTS, box, str(box.root / "app"), scorer_of(task)))
    assert certificate["first_pass"] == 4 and "all tests pass" in certificate["observations"][5]
    history = history_of(EVENTS, certificate, reasoning_at={3})

    kept = compact.compact(history, certificate, {"leaked": False})
    assert [event for event in kept["kept"]] == [101, 102, 103, 104]              # no replay given: nothing in between is dropped
    assert kept["dropped"] == [{"id": 105, "why": "after the first pass"}]

    cut = compact.compact(history, certificate, {"leaked": False}, replayer=replayer_of(tmp_path, task))
    assert (cut["kept"], cut["required_evidence"]) == ([101, 103, 104], {"pkg/calc.py": 1})
    assert cut["dropped"] == [{"id": 102, "why": "a read nothing later needed"}, {"id": 105, "why": "after the first pass"}]
    assert [(lesson["kind"], lesson["events"]) for lesson in cut["lessons"]] == [
        ("localization", [101]), ("repair", [101, 103, 104])]                     # one of each, with the complete repair
    assert cut["lessons"][1]["actors"] == ["teacher"] and cut["reasoning_dropped"] == 1
    shown = json.dumps(cut["history"])
    assert "<think>" not in shown and "usage: import" not in shown and "all tests pass" not in shown   # nothing private or cut
    assert [message["content"] for message in cut["history"] if message["role"] == "tool"] == [
        certificate["observations"][1], certificate["observations"][3], certificate["observations"][4]]


def test_a_read_that_later_work_needs_stays_and_a_taken_fix_teaches_nothing(tmp_path: Path) -> None:
    box, task = repository(tmp_path)
    events = [EVENTS[0], EVENTS[2], EVENTS[3], EVENTS[4]]                  # the search, the read of the path, the repair, the talk
    certificate = asyncio.run(protocol.replay(events, box, str(box.root / "app"), scorer_of(task)))
    history = history_of(events, certificate)
    kept = compact.compact(history, certificate, {"leaked": False}, replayer=replayer_of(tmp_path, task))
    assert kept["kept"] == [101, 102, 103]                                 # the look at the path is evidence: it stays
    assert kept["dropped"] == [{"id": 104, "why": "after the first pass"}]
    assert [(lesson["kind"], lesson["events"]) for lesson in kept["lessons"]] == [("localization", [101]), ("repair", [101, 102, 103])]
    gone = compact.compact(history, certificate, {"leaked": True})
    assert (gone["lessons"], gone["kept"], gone["history"]) == ([], [], [])
    assert "taken" in gone["reason"]
    nothing = compact.compact(history, {**certificate, "first_pass": None}, {"leaked": False})
    assert nothing["lessons"] == [] and "passed" in nothing["reason"]
    with pytest.raises(ValueError, match="history has"):
        compact.compact([], certificate, {})


def test_a_lesson_s_calls_are_the_student_s_tools_and_a_replay_that_cannot_be_had_drops_nothing(tmp_path: Path) -> None:
    box, task = repository(tmp_path)
    events = [EVENTS[0], EVENTS[1], EVENTS[2], EVENTS[3], EVENTS[4]]
    certificate = asyncio.run(protocol.replay(events, box, str(box.root / "app"), scorer_of(task)))
    history = history_of(events, certificate, reasoning_at={3})
    calls = [message for message in compact.compact(history, certificate, {"leaked": False})["history"] if message["role"] == "assistant"]
    assert [message["tool_calls"][0]["function"]["name"] for message in calls] == ["shell"] * 4     # the student has no write tool
    assert calls[3]["edited"] == ["pkg/calc.py"]                                       # the arguments, as every endpoint takes them
    command = calls[3]["tool_calls"][0]["function"]["arguments"]["command"]        # the arguments, as a mapping
    assert command.startswith("mkdir -p pkg && cat > pkg/calc.py <<'LEGOFLOW_") and "return a + b" in command
    assert "<think>" not in json.dumps(calls)

    def broken(events: list[dict]) -> dict:
        raise RuntimeError("no container")
    kept = compact.compact(history, certificate, {"leaked": False}, replayer=broken)
    assert kept["kept"] == [101, 102, 103, 104]                                   # a replay that cannot be had drops nothing
    bare = {**certificate, "states": [{"index": 4, "sha256": "f" * 64, "reward": 1.0}]}    # no files, no note
    assert compact.compact(history, bare, {"leaked": False})["required_evidence"] == {}


def test_multifile_repair_preserves_full_prefix_newly_created_files_and_finish_target() -> None:
    events = [
        {"kind": "shell", "command": "grep -rn bug a.py"},
        {"kind": "write", "path": "a.py", "content": "x = 2\n"},
        {"kind": "shell", "command": "grep -rn helper b.py"},
        {"kind": "write", "path": "b.py", "content": "y = 3\n"},
        {"kind": "shell", "command": "pytest -q"},
    ]
    certificate = {
        "schema": "legoflow.replay_certificate.v1",
        "first_pass": 4,
        "confirmed": True,
        "events": events,
        "states": [
            {"index": 2, "sha256": "a" * 64, "files": ["a.py"], "overwrites": ["a.py"],
             "step_files": ["a.py"], "step_overwrites": ["a.py"], "reward": 0.0},
            {"index": 4, "sha256": "b" * 64, "files": ["a.py", "b.py"], "overwrites": ["a.py"],
             "step_files": ["b.py"], "step_overwrites": [], "reward": 1.0},
        ],
        "observations": {1: "a.py:1", 2: "(no output)", 3: "b.py?", 4: "(no output)", 5: "1 passed\n(exit status 0)"},
    }
    history = [
        {"id": 101, "index": 1, "actor": "teacher", "replay": events[0], "observation": certificate["observations"][1],
         "edited": [], "overwrites": [], "reasoning": None},
        {"id": 102, "index": 2, "actor": "teacher", "replay": events[1], "observation": certificate["observations"][2],
         "edited": ["a.py"], "overwrites": ["a.py"], "reasoning": None},
        {"id": 103, "index": 3, "actor": "teacher", "replay": events[2], "observation": certificate["observations"][3],
         "edited": [], "overwrites": [], "reasoning": None},
        {"id": 104, "index": 4, "actor": "teacher", "replay": events[3], "observation": certificate["observations"][4],
         "edited": ["b.py"], "overwrites": [], "reasoning": None},
        {"id": 105, "index": 5, "actor": "teacher", "replay": events[4], "observation": certificate["observations"][5],
         "edited": [], "overwrites": [], "reasoning": None},
    ]
    report = compact.compact(history, certificate, {"leaked": False, "noop": False}, finish_after=5, finish_actor="teacher")
    by_kind = {item["kind"]: item["events"] for item in report["lessons"]}
    assert by_kind["localization"] == [101]
    assert by_kind["repair"] == [101, 102, 103, 104]
    assert by_kind["finish"][:5] == [101, 102, 103, 104, 105]
    finish_id = by_kind["finish"][-1]
    assistants = [m for m in report["history"] if m["role"] == "assistant"]
    b_edit = next(m for m in assistants if m["event"] == 104)
    assert "overwrites" in b_edit and b_edit["overwrites"] == []
    finish_msg = assistants[-1]
    assert finish_msg["event"] == finish_id and finish_msg["tool_calls"][0]["function"] == {"name": "finish", "arguments": {}}


def test_touches_recognizes_subdir_cd_for_required_evidence() -> None:
    events = [
        {"kind": "shell", "command": "cat README.md"},
        {"kind": "shell", "command": "cd /app/pkg && cat calc.py"},
        {"kind": "write", "path": "pkg/calc.py", "content": FIXED},
    ]
    certificate = {
        "schema": "legoflow.replay_certificate.v1",
        "first_pass": 3,
        "confirmed": True,
        "events": events,
        "states": [{"index": 3, "sha256": "c" * 64, "files": ["pkg/calc.py"], "overwrites": ["pkg/calc.py"],
                    "step_files": ["pkg/calc.py"], "step_overwrites": ["pkg/calc.py"], "reward": 1.0}],
        "observations": {1: "usage: import pkg.calc\n", 2: "def add(a, b):\n", 3: "(no output)"},
    }
    history = [
        {"id": 101, "index": 1, "actor": "teacher", "replay": events[0], "observation": certificate["observations"][1], "edited": [], "overwrites": []},
        {"id": 102, "index": 2, "actor": "teacher", "replay": events[1], "observation": certificate["observations"][2], "edited": [], "overwrites": []},
        {"id": 103, "index": 3, "actor": "teacher", "replay": events[2], "observation": certificate["observations"][3], "edited": ["pkg/calc.py"], "overwrites": ["pkg/calc.py"]},
    ]
    report = compact.compact(history, certificate, {"leaked": False, "noop": False})
    assert report["required_evidence"].get("pkg/calc.py") == 2


def test_compact_emits_bounded_thoughts_while_dropping_private_reasoning() -> None:
    events = [
        {"kind": "shell", "command": "cat a.py"},
        {"kind": "write", "path": "a.py", "content": "x = 3\n"},
        {"kind": "shell", "command": "pytest -q"},
    ]
    certificate = {
        "schema": "legoflow.replay_certificate.v1",
        "first_pass": 2,
        "confirmed": True,
        "events": events,
        "states": [
            {"index": 2, "sha256": "d" * 64, "files": ["a.py"], "overwrites": ["a.py"], "reward": 1.0},
            {"index": 3, "sha256": "d" * 64, "files": ["a.py"], "overwrites": ["a.py"], "reward": 1.0},
        ],
        "observations": {1: "x = 1\n", 2: "(no output)", 3: "1 passed\n(exit status 0)"},
    }
    history = [
        {"id": "call-1", "index": 1, "actor": "teacher", "replay": events[0], "observation": "x = 1\n",
         "edited": [], "overwrites": [], "reasoning": "<think>private</think>", "thought": "Inspecting a.py first."},
        {"id": "call-2", "index": 2, "actor": "teacher", "replay": events[1], "observation": "(no output)",
         "edited": ["a.py"], "overwrites": ["a.py"], "reasoning": None, "thought": "Updating a.py to x = 3."},
        {"id": "call-3", "index": 3, "actor": "teacher", "replay": events[2], "observation": "1 passed",
         "edited": [], "overwrites": [], "reasoning": None, "thought": "Running tests."},
    ]
    report = compact.compact(history, certificate, {"leaked": False, "noop": False},
                             finish_after=3, finish_actor="teacher", finish_thought="All tests pass; finishing.")
    assert report["reasoning_dropped"] == 1
    assistants = [m for m in report["history"] if m["role"] == "assistant"]
    assert [m.get("content") for m in assistants] == [
        "Inspecting a.py first.",
        "Updating a.py to x = 3.",
        "Running tests.",
        "All tests pass; finishing.",
    ]
    assert "<think>" not in json.dumps(report["history"])


def test_compact_preserves_native_four_tool_calls_and_view_file_visibility() -> None:
    events = [
        {"kind": "view_file", "path": "a.py", "start_line": 1, "end_line": 20},
        {"kind": "str_replace", "path": "a.py", "old_str": "x = 1", "new_str": "x = 3"},
    ]
    certificate = {
        "schema": "legoflow.replay_certificate.v1",
        "first_pass": 2,
        "confirmed": True,
        "events": events,
        "states": [{"index": 2, "sha256": "e" * 64, "files": ["a.py"], "overwrites": ["a.py"], "reward": 1.0}],
        "observations": {1: "1: x = 1\n[showing lines 1-1 of 1 in a.py]", 2: "--- a/a.py\n+++ b/a.py\n(exit status 0)"},
    }
    history = [
        {"id": "call-1", "index": 1, "actor": "teacher", "replay": events[0], "observation": certificate["observations"][1],
         "edited": [], "overwrites": []},
        {"id": "call-2", "index": 2, "actor": "teacher", "replay": events[1], "observation": certificate["observations"][2],
         "edited": ["a.py"], "overwrites": ["a.py"]},
    ]
    report = compact.compact(history, certificate, {"leaked": False, "noop": False})
    assert report["required_evidence"]["a.py"] == 1
    fns = [m["tool_calls"][0]["function"] for m in report["history"] if m["role"] == "assistant"]
    assert fns == [
        {"name": "view_file", "arguments": {"path": "a.py", "start_line": 1, "end_line": 20}},
        {"name": "str_replace", "arguments": {"path": "a.py", "old_str": "x = 1", "new_str": "x = 3"}},
    ]
