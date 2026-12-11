"""scripts/probe_agent.py: the Harbor agent that probes a student with a few calls, each one written down.

Before a small model is trusted inside a harness it has to learn from, it is asked to make a real edit through the
same proxy, with one shell tool and a finish, for a few calls. Every call is written down as attempted, then
whether it parsed and ran and whether it changed the source; the first real edit is kept as a snapshot a teacher
can continue from; and nothing of the grader enters the public history. These tests run the agent against a
stand-in for Harbor's environment on a small git repository and a scripted model.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("probe_agent", ROOT / "scripts" / "probe_agent.py")
assert spec is not None and spec.loader is not None
probe = importlib.util.module_from_spec(spec)
sys.modules.setdefault(spec.name, probe)
spec.loader.exec_module(probe)
handoff_spec = importlib.util.spec_from_file_location("handoff_agent", ROOT / "scripts" / "handoff_agent.py")
assert handoff_spec is not None and handoff_spec.loader is not None
handoff = importlib.util.module_from_spec(handoff_spec)
sys.modules.setdefault(handoff_spec.name, handoff)
handoff_spec.loader.exec_module(handoff)

GIT = ["git", "-c", "user.name=probe", "-c", "user.email=probe@example.invalid", "-c", "commit.gpgsign=false"]
PLACES = ("app", "tests", "logs", "tmp")
PATHS = re.compile(r"(?<![\w./-])/(app|tests|logs|tmp)(?=/|\s|$|'|\")")    # the container's places, not the tail of a mapped path


class Box:
    """Stands in for Harbor's environment: `/app` is a git repository with one committed file, under a temporary
    root, beside `/tests`, `/logs` and `/tmp`; a command has those places mapped into it and runs through a shell,
    as Harbor's Docker environment runs it."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.is_mounted = True
        self.commands: list[str] = []
        (root / "app").mkdir(parents=True)
        (root / "app" / "a.py").write_text("x = 1\n")
        for name in ("tests", "logs/verifier", "logs/agent", "tmp"):
            (root / name).mkdir(parents=True)
        for args in (["init", "-q"], ["add", "-A"], ["commit", "-q", "-m", "base"]):
            subprocess.run([*GIT, "-C", str(root / "app"), *args], check=True, capture_output=True)

    def _mapped(self, text: str) -> str:
        return PATHS.sub(lambda match: str(self.root / match.group(1)), text)

    async def upload_dir(self, source_dir, target_dir) -> None:
        """Copy a directory in, as Harbor mounts it; a script's own container paths are mapped like a command's."""
        copied = Path(self._mapped(str(target_dir)))
        shutil.copytree(source_dir, copied, dirs_exist_ok=True)
        for file in copied.rglob("*"):
            if file.is_file():
                file.write_text(self._mapped(file.read_text(errors="replace")))

    async def upload_file(self, source_path, target_path) -> None:
        shutil.copy(source_path, self._mapped(target_path))

    async def exec(self, command: str, cwd: str | None = None, env: dict | None = None, timeout_sec: float | None = None,
                   user: str | None = None) -> SimpleNamespace:
        self.commands.append(command)
        proc = await asyncio.create_subprocess_shell(self._mapped(command), cwd=self.root / "app",   # as the image's working directory
                                                     stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout_sec or 60)
        except TimeoutError:                      # Harbor's environment raises RuntimeError when a command runs out of time
            proc.kill()
            await proc.wait()
            raise RuntimeError(f"Command timed out after {timeout_sec} seconds") from None
        return SimpleNamespace(return_code=proc.returncode, stdout=out.decode(errors="replace"), stderr=err.decode(errors="replace"))


def call(arguments: str, name: str = "shell", identifier: str = "c1") -> dict:
    """What a model answers: one tool call."""
    return {"role": "assistant", "content": None, "_usage": {"prompt_tokens": 100, "completion_tokens": 10},
            "tool_calls": [{"id": identifier, "type": "function", "function": {"name": name, "arguments": arguments}}]}


def scripted(replies: list[dict]):
    """A model that answers the calls in order, then finishes; it also records what it was asked."""
    asked: list[list[dict]] = []

    async def transport(messages: list[dict], tools: list[dict]) -> dict:
        asked.append([dict(message) for message in messages])
        return replies[len(asked) - 1] if len(asked) <= len(replies) else call("{}", name="finish")
    return transport, asked


def agent_of(root: Path, replies: list[dict], max_calls: int = 6) -> tuple[object, list[list[dict]]]:
    transport, asked = scripted(replies)
    made = object.__new__(probe.ProbeAgent)
    made.logs_dir = root / "trial" / "agent"
    made._max_calls, made._transport, made._actor, made._record_name = max_calls, transport, "student", Path("probe.json")
    return made, asked


def run(made: object, box: Box) -> dict:
    asyncio.run(made.run("Make a.py print three.", box, None))
    return json.loads((made.logs_dir / made._record_name).read_text())


def teacher_of(root: Path, replies: list[dict], mapping: Path) -> tuple[object, list[list[dict]]]:
    """A handoff agent made without Harbor's constructor, continuing what the map names."""
    transport, asked = scripted(replies)
    made = object.__new__(handoff.HandoffAgent)
    made.logs_dir = root / "trial" / "agent"
    made._max_calls, made._transport, made._actor, made._record_name = 8, transport, "teacher", Path("handoff.json")
    made._map_path, made._map_error, made._trials = str(mapping), None, json.loads(mapping.read_text())
    return made, asked


def student_snapshot(tmp_path: Path, edit: str) -> tuple[Path, Path]:
    """A student's probe that made `edit` its one call; returns its trial directory and the map that names it."""
    home = tmp_path / "student"
    box = Box(home)
    (home / "trial" / "agent").mkdir(parents=True)
    (home / "trial" / "config.json").write_text(json.dumps({"task": {"path": str(tmp_path / "tasks" / "a-task")}}))
    made, _ = agent_of(home, [call(edit)], max_calls=1)
    assert run(made, box)["first_legal_edit"] == 1
    mapping = tmp_path / "handoff_map.json"
    mapping.write_text(json.dumps({"a-task": "trial"}))                # a path in the map may be relative to it
    mapping.write_text(json.dumps({"a-task": str(home / "trial")}))
    return home, mapping


def task_at(tmp_path: Path, fresh: Box, passes_when: str | None) -> Path:
    """A task whose one test passes when a.py reads `passes_when`, never when it is None."""
    task = tmp_path / "tasks" / "a-task"
    (task / "tests").mkdir(parents=True)
    (task / "task.toml").write_text("[verifier]\ntimeout_sec = 60\n")
    reward, source = "/logs/verifier/reward.txt", "/app/a.py"                 # the container's paths, as a task names them
    verdict = f'[ "$(cat {source})" = "{passes_when}" ] && echo 1 > {reward} || echo 0 > {reward}' if passes_when \
        else f"echo 0 > {reward}"
    (task / "tests" / "test.sh").write_text(f"#!/bin/bash\n{verdict}\n")
    (fresh.root / "trial" / "agent").mkdir(parents=True)
    (fresh.root / "trial" / "config.json").write_text(json.dumps({"task": {"path": str(task)}}))
    return task


def test_a_teacher_continues_from_a_students_snapshot_in_a_fresh_container(tmp_path: Path) -> None:
    _, mapping = student_snapshot(tmp_path, '{"command": "mkdir -p /app/tools && printf \\"ok\\\\n\\" > /app/tools/helper.py"}')
    fresh = Box(tmp_path / "fresh")
    task_at(tmp_path, fresh, passes_when=None)
    made, asked = teacher_of(fresh.root, [call('{"command": "cat tools/helper.py"}')], mapping)
    record = run(made, fresh)
    assert (record["task"], record["restored"], record["continued"], record["error"]) == ("a-task", True, True, None)
    (first, last) = record["events"]
    assert (first["actor"], first["observation"]) == ("teacher", "ok\n(exit status 0)")      # byte for byte what the student wrote
    assert last["note"] == "finish" and record["cost"] == {"prompt_tokens": 200, "completion_tokens": 20, "seconds": 0.0}
    history = json.loads((tmp_path / "student" / "trial" / "agent" / "snapshot" / "history.json").read_text())
    assert record["teacher_boundary"] == len(history) and asked[0][:len(history)] == history   # the student's prefix, unchanged
    patch = (tmp_path / "student" / "trial" / "agent" / "snapshot" / "call-1.patch").read_text()
    assert record["snapshot"]["patch_sha256"] == handoff.sha256_text(patch)
    assert (record["prefix_reward"], record["repair_credit"]) == (0.0, None)                 # not the teacher's yet
    assert (fresh.root / "app" / "tools" / "helper.py").read_text() == "ok\n"


def test_a_prefix_that_already_passes_earns_the_teacher_no_repair_credit_and_an_unrestorable_one_is_refused(tmp_path: Path) -> None:
    _, mapping = student_snapshot(tmp_path, '{"command": "printf \\"x = 3\\\\n\\" > /app/a.py"}')
    passing = Box(tmp_path / "passing")
    task_at(tmp_path / "first", passing, passes_when="x = 3")
    made, asked = teacher_of(passing.root, [call('{"command": "ls"}')], mapping)
    record = run(made, passing)
    assert (record["restored"], record["prefix_reward"], record["repair_credit"]) == (True, 1.0, 0)
    assert record["events"] == [] and asked == []                                              # nothing left to repair: no teacher call
    moved = Box(tmp_path / "moved")
    (moved.root / "app" / "a.py").write_text("x = 9\n")                                         # a tree the snapshot was not made on
    subprocess.run([*GIT, "-C", str(moved.root / "app"), "commit", "-qam", "elsewhere"], check=True, capture_output=True)
    task_at(tmp_path / "second", moved, passes_when=None)
    made, asked = teacher_of(moved.root, [call('{"command": "ls"}')], mapping)
    with pytest.raises(RuntimeError, match="does not apply"):
        asyncio.run(made.run("Fix it.", moved, None))
    record = json.loads((moved.root / "trial" / "agent" / "handoff.json").read_text())
    assert (record["restored"], record["continued"], asked) == (False, False, [])            # refused, and nothing was asked
    assert "does not apply" in record["error"]


def test_four_calls_are_counted_and_the_first_real_edit_is_kept_as_a_snapshot(tmp_path: Path) -> None:
    box = Box(tmp_path)
    made, asked = agent_of(tmp_path, [
        call("{not json"), call('{"command": "cat /app/a.py"}'), call('{"command": "ls /app"}'),
        call('{"command": "printf \\"x = 3\\\\n\\" > /app/a.py"}')], max_calls=4)
    record = run(made, box)
    events = record["events"]
    assert (record["task"], record["error"], record["solved"]) == (None, None, None)      # no Harbor config in the stand-in
    assert len(events) == 4 and all(event["attempted"] for event in events)
    assert [(event["parsed"], event["executed"], event["legal_edit"]) for event in events] == [
        (False, False, False), (True, True, False), (True, True, False), (True, True, True)]
    assert "not JSON" in events[0]["note"] and "x = 1" in asked[2][-1]["content"]        # what it read is shown back
    assert record["first_legal_edit"] == 4 and record["snapshot"] == {"call": 4, "patch": "call-4.patch"}
    snapshot = made.logs_dir / "snapshot"
    history = json.loads((snapshot / "history.json").read_text())
    assert [message["role"] for message in history] == ["system", "user"] + ["assistant", "tool"] * 4
    assert "reward" not in (snapshot / "history.json").read_text() and record["cost"] == {"prompt_tokens": 400, "completion_tokens": 40, "seconds": 0.0}
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    (fresh / "a.py").write_text("x = 1\n")
    applied = subprocess.run(["patch", "-p1", "-d", str(fresh), "-i", str(snapshot / "call-4.patch")],
                             capture_output=True, text=True, check=False)
    assert applied.returncode == 0, applied.stdout + applied.stderr
    assert (fresh / "a.py").read_text() == "x = 3\n"                                      # restorable on a fresh tree


def test_a_new_file_in_a_subdirectory_is_part_of_the_edit_and_a_failed_command_is_not_one(tmp_path: Path) -> None:
    box = Box(tmp_path)
    made, _ = agent_of(tmp_path, [call('{"command": "python missing.py"}'),
                                  call('{"command": "mkdir -p /app/tools && printf \\"ok\\\\n\\" > /app/tools/helper.py"}')],
                       max_calls=2)
    record = run(made, box)
    first, second = record["events"]
    assert (first["parsed"], first["executed"], first["legal_edit"], first["note"]) == (True, True, False, None)
    assert (second["legal_edit"], second["files"], record["first_legal_edit"]) == (True, ["tools/helper.py"], 2)
    patch = (made.logs_dir / "snapshot" / "call-2.patch").read_text()
    assert "new file" in patch and "+ok" in patch


def test_a_finish_ends_the_probe_and_a_model_that_cannot_be_reached_is_one_attempt(tmp_path: Path) -> None:
    box = Box(tmp_path)
    made, _ = agent_of(tmp_path, [call('{"summary": "done"}', name="finish"), call('{"command": "ls"}')], max_calls=6)
    record = run(made, box)
    assert len(record["events"]) == 1 and record["events"][0]["note"] == "finish"
    assert record["first_legal_edit"] is None and record["snapshot"] is None

    async def unreachable(messages: list[dict], tools: list[dict]) -> dict:
        raise ConnectionRefusedError("the proxy is down")

    made, _ = agent_of(tmp_path, [])
    made._transport = unreachable
    record = run(made, box)
    assert len(record["events"]) == 1 and record["events"][0]["attempted"] and not record["events"][0]["parsed"]
    assert "ConnectionRefusedError" in record["error"]


def test_what_running_code_leaves_behind_is_no_edit_and_the_calls_left_stay_right_when_a_command_raises(tmp_path: Path) -> None:
    box = Box(tmp_path)
    made, _ = agent_of(tmp_path, [call('{"command": "mkdir -p /app/pkg/__pycache__ /app/.pytest_cache /app/tools/node_modules/jq && '
                                             'touch /app/pkg/__pycache__/m.cpython-312.pyc /app/.pytest_cache/state /app/a.pyo '
                                             '/app/tools/node_modules/jq/left.js"}')], max_calls=3)
    record = run(made, box)
    assert (record["events"][0]["executed"], record["events"][0]["legal_edit"], record["events"][0]["files"]) == (True, False, [])
    assert (record["first_legal_edit"], record["calls_left"]) == (None, 1)           # no edit: the probe went on, and the model finished
    assert [event["note"] for event in record["events"][1:]] == ["finish"]
    assert [probe.is_source(name) for name in ("a.py", "src/b.py", "pkg/__pycache__/m.cpython-312.pyc", "x.pyc", "tools/node_modules/jq/i.js",
                                               "tests/t.py", "logs/agent/x", "pkg/node_modules.json", ".pytest_cache.ini")] == [
        True, True, False, False, False, True, True, True, True]                  # the repository's own tests are source; a name that merely looks like one is too

    original = Box.exec

    async def gone(self, command: str, **kwargs):
        if command.strip() == "true":                        # only the agent's own command, not git's
            raise OSError("the container is gone")
        return await original(self, command, **kwargs)

    made, _ = agent_of(tmp_path / "gone", [call('{"command": "true"}')], max_calls=4)
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(Box, "exec", gone)
        record = run(made, Box(tmp_path / "gone"))
    assert len(record["events"]) == 1 and record["error"].startswith("OSError") and record["calls_left"] == 3


def test_a_task_whose_student_probe_kept_no_snapshot_is_started_fresh_by_the_teacher(tmp_path: Path) -> None:
    home = tmp_path / "student"
    box = Box(home)
    (home / "trial" / "agent").mkdir(parents=True)
    (home / "trial" / "config.json").write_text(json.dumps({"task": {"path": str(tmp_path / "tasks" / "a-task")}}))
    made, _ = agent_of(home, [call('{"command": "cat /app/a.py"}')], max_calls=1)            # it read, and never edited
    assert run(made, box)["snapshot"] is None
    mapping = tmp_path / "handoff_map.json"
    mapping.write_text(json.dumps({"a-task": str(home / "trial")}))
    fresh = Box(tmp_path / "fresh")
    task_at(tmp_path, fresh, passes_when=None)
    made, asked = teacher_of(fresh.root, [call('{"command": "cat /app/a.py"}')], mapping)
    record = run(made, fresh)
    assert (record["continued"], record["restored"], record["teacher_boundary"], record["error"]) == (False, False, None, None)
    assert [message["role"] for message in asked[0]] == ["system", "user"]                  # a fresh start: the teacher's own repair
    assert "kept no snapshot" in record["snapshot_note"] and record["events"][0]["actor"] == "teacher"


def test_observations_are_bounded(tmp_path: Path) -> None:
    assert probe.bounded("x" * (probe.OUTPUT_CAP + 500)).startswith("x" * 10)
    assert len(probe.bounded("x" * (probe.OUTPUT_CAP + 500))) < probe.OUTPUT_CAP + 200
    assert probe.bounded("") == "(no output)" and probe.bounded("short") == "short"


def applies_on_a_fresh_tree(tmp_path: Path, snapshot: Path, name: str) -> Box:
    fresh = Box(tmp_path / f"fresh-{name}")
    subprocess.run(["git", "-C", str(fresh.root / "app"), "apply", "--whitespace=nowarn", str(snapshot)],
                   check=True, capture_output=True)
    return fresh


def test_what_the_student_staged_or_committed_is_still_seen_and_carries_in_the_snapshot(tmp_path: Path) -> None:
    box = Box(tmp_path)
    made, _ = agent_of(tmp_path, [call('{"command": "printf \\"x = 3\\\\n\\" > /app/a.py && git -C /app add -A"}')], max_calls=4)
    record = run(made, box)
    assert (record["events"][0]["legal_edit"], record["events"][0]["files"]) == (True, ["a.py"])   # staged, not left in the tree
    fresh = applies_on_a_fresh_tree(tmp_path, made.logs_dir / "snapshot" / "call-1.patch", "staged")
    assert (fresh.root / "app" / "a.py").read_text() == "x = 3\n"
    committed = Box(tmp_path / "committed")
    made, _ = agent_of(tmp_path / "committed", [call('{"command": "printf \\"x = 3\\\\n\\" > /app/a.py && git -C /app add -A '
                                                     '&& git -C /app commit -qm fix"}')], max_calls=4)
    made.logs_dir = tmp_path / "committed" / "trial" / "agent"
    record = run(made, committed)
    assert record["events"][0]["legal_edit"] and len(record["base_commit"]) == 40      # from where the tree started
    fresh = applies_on_a_fresh_tree(tmp_path, made.logs_dir / "snapshot" / "call-1.patch", "committed")
    assert (fresh.root / "app" / "a.py").read_text() == "x = 3\n"


def test_a_name_git_quotes_and_a_binary_edit_are_carried_whole(tmp_path: Path) -> None:
    box = Box(tmp_path)
    made, _ = agent_of(tmp_path, [call('{"command": "printf ok > \\"/app/new caf\\u00e9.py\\""}')], max_calls=2)
    record = run(made, box)
    assert record["events"][0]["files"] == ["new café.py"]
    fresh = applies_on_a_fresh_tree(tmp_path, made.logs_dir / "snapshot" / "call-1.patch", "odd")
    assert (fresh.root / "app" / "new café.py").read_text() == "ok"
    other = Box(tmp_path / "binary")
    made, _ = agent_of(tmp_path / "binary", [call('{"command": "printf \\"CA\\\\000\\\\377\\" > /app/bin.dat && echo t > /app/b.txt"}')],
                       max_calls=2)
    made.logs_dir = tmp_path / "binary" / "trial" / "agent"
    record = run(made, other)
    assert sorted(record["events"][0]["files"]) == ["b.txt", "bin.dat"]
    assert "GIT binary patch" in (made.logs_dir / "snapshot" / "call-1.patch").read_text()
    fresh = applies_on_a_fresh_tree(tmp_path, made.logs_dir / "snapshot" / "call-1.patch", "binary")
    assert (fresh.root / "app" / "bin.dat").read_bytes() == b"CA\x00\xff" and (fresh.root / "app" / "b.txt").read_text() == "t\n"


def test_several_calls_reasoning_and_a_command_that_runs_out_of_time(tmp_path: Path) -> None:
    box = Box(tmp_path)
    twice = call('{"command": "cat /app/a.py"}', identifier="c1")
    twice["tool_calls"].append({"id": "c2", "type": "function", "function": {"name": "shell", "arguments": '{"command": "ls"}'}})
    twice["content"] = "<think>which file? a.py</think>Reading the file first."
    made, asked = agent_of(tmp_path, [twice, call('{"command": "sleep 5"}', identifier="c3"), call('{"command": "true"}', identifier="c4")],
                           max_calls=6)
    made._command_timeout = 1
    record = run(made, box)
    first, second, third, fourth = record["events"]
    assert (first["executed"], first["note"]) == (True, "only the first of 2 calls was run")
    assert "x = 1" in first["observation"]
    assert (second["executed"], second["note"]) == (False, "the command did not finish: Command timed out after 1 seconds")
    assert (third["executed"], third["note"], fourth["note"]) == (True, None, "finish")       # the probe went on
    echoed = asked[1][-2]
    assert echoed["content"] == "Reading the file first." and len(echoed["tool_calls"]) == 1   # no reasoning, the one call answered
    assert [message["role"] for message in asked[1]] == ["system", "user", "assistant", "tool"]
    assert "<think>" not in json.dumps(asked)


def test_without_an_edit_the_probe_ends_at_its_last_call(tmp_path: Path) -> None:
    box = Box(tmp_path)
    made, asked = agent_of(tmp_path, [call('{"command": "ls"}', identifier=f"c{n}") for n in range(4)], max_calls=4)
    record = run(made, box)
    assert len(record["events"]) == 4 and len(asked) == 4 and record["calls_left"] == 0
    assert (record["first_legal_edit"], record["snapshot"]) == (None, None)


def test_a_task_the_map_does_not_name_starts_fresh_and_a_test_that_rewrites_source_cannot_reach_the_teacher(tmp_path: Path) -> None:
    fresh = Box(tmp_path / "fresh")
    task_at(tmp_path / "elsewhere", fresh, passes_when=None)
    empty = tmp_path / "empty-map.json"
    empty.write_text("{}")
    made, asked = teacher_of(fresh.root, [call('{"command": "cat /app/a.py"}')], empty)
    record = run(made, fresh)
    assert (record["continued"], record["restored"], record["teacher_boundary"], record["error"]) == (False, False, None, None)
    assert [message["role"] for message in asked[0]] == ["system", "user"] and "x = 1" in record["events"][0]["observation"]

    _, mapping = student_snapshot(tmp_path, '{"command": "printf \\"x = 3\\\\n\\" > /app/a.py"}')
    rewriting = Box(tmp_path / "rewriting")
    task = tmp_path / "tasks2" / "a-task"
    (task / "tests").mkdir(parents=True)
    (task / "task.toml").write_text("[verifier]\ntimeout_sec = 60\n")
    reward, source = rewriting.root / "logs" / "verifier" / "reward.txt", rewriting.root / "app" / "a.py"
    (task / "tests" / "test.sh").write_text(                       # a formatter among the tests rewrites what it tests
        f'#!/bin/bash\necho "x = 99" > {source}\nmkdir -p {rewriting.root / "app" / ".venv"} && echo x > {rewriting.root / "app" / ".venv" / "left"}\n'
        f'echo 0 > {reward}\n')
    (rewriting.root / "app" / ".gitignore").write_text(".venv/\n")
    subprocess.run([*GIT, "-C", str(rewriting.root / "app"), "add", ".gitignore"], check=True, capture_output=True)
    subprocess.run([*GIT, "-C", str(rewriting.root / "app"), "commit", "-qm", "ignore"], check=True, capture_output=True)
    (rewriting.root / "app" / "shipped-untracked.txt").write_text("left by the image, never committed\n")
    (rewriting.root / "trial" / "agent").mkdir(parents=True)
    (rewriting.root / "trial" / "config.json").write_text(json.dumps({"task": {"path": str(task)}}))
    made, _ = teacher_of(rewriting.root, [call('{"command": "cat /app/a.py"}')], mapping)
    record = run(made, rewriting)
    assert (record["restored"], record["tree_after_prefix"], record["prefix_reward"]) == (True, True, 0.0)
    assert record["events"][0]["observation"] == "x = 3\n(exit status 0)"           # the student's tree, not the tests' doing
    assert not (rewriting.root / "app" / ".venv" / "left").exists()
    assert (rewriting.root / "app" / "shipped-untracked.txt").is_file()       # the image's own file is left alone
    (task / "tests" / "test.sh").unlink()
    bare = Box(tmp_path / "bare")                                                  # a fresh container, a task without tests
    (bare.root / "trial" / "agent").mkdir(parents=True)
    (bare.root / "trial" / "config.json").write_text(json.dumps({"task": {"path": str(task)}}))
    made, _ = teacher_of(bare.root, [call('{"command": "true"}')], mapping)
    record = run(made, bare)
    assert (record["prefix_reward"], record["prefix_note"]) == (None, "the task has no tests to score the prefix with")


def test_the_model_goes_on_after_its_first_edit_and_the_snapshot_is_still_the_first_edit(tmp_path: Path) -> None:
    """A teacher continues from the first real edit, so that state is kept; the model itself is left to finish the
    task, so that a solve by the model alone is a solve. `probe_stop_at_edit` stops it there instead."""
    commands = ['printf "x = 2\\n" > /app/a.py', "cat /app/a.py", 'printf "x = 3\\n" > /app/a.py']
    box = Box(tmp_path)
    made, asked = agent_of(tmp_path, [call(json.dumps({"command": command}), identifier=f"c{n}") for n, command in enumerate(commands)],
                           max_calls=4)
    record = run(made, box)
    assert [(event["call"], event["legal_edit"]) for event in record["events"]] == [(1, True), (2, False), (3, True), (4, False)]
    assert record["events"][3]["note"] == "finish"                                   # it used its calls until the model said it was done
    assert (record["first_legal_edit"], record["snapshot"], record["calls_left"]) == (1, {"call": 1, "patch": "call-1.patch"}, 0)
    assert (box.root / "app" / "a.py").read_text() == "x = 3\n" and record["workdir"].endswith("app")
    kept = json.loads((made.logs_dir / "snapshot" / "history.json").read_text())
    assert [message["role"] for message in kept] == ["system", "user", "assistant", "tool"]     # up to the first edit, no further
    assert asked[2][-1]["content"] == "x = 2\n(exit status 0)"                                   # what the second call showed
    made, _ = agent_of(tmp_path / "stopped", [call('{"command": "echo x > /app/a.py"}')], max_calls=4)
    made._stop_at_edit = True
    record = run(made, Box(tmp_path / "stopped"))
    assert len(record["events"]) == 1 and record["calls_left"] == 3 and record["first_legal_edit"] == 1


def test_a_teacher_works_in_the_same_harness_and_says_so(tmp_path: Path) -> None:
    """The teacher's own repairs are collected with the student's two tools, so that what the teacher did is
    already what the student is shown; the record names who was at work."""
    made, asked = agent_of(tmp_path, [call('{"command": "cat /app/a.py"}', identifier="c1"),
                                       call('{"command": "printf \\"x = 3\\\\n\\" > /app/a.py"}', identifier="c2")], max_calls=4)
    made._actor = "teacher"
    record = run(made, Box(tmp_path))
    assert record["actor"] == "teacher" and {event["actor"] for event in record["events"]} == {"teacher"}
    assert record["first_legal_edit"] == 2 and record["events"][-1]["note"] == "finish"       # it used the harness as the student does
    assert [tool["function"]["name"] for tool in probe.TOOLS] == ["shell", "finish"]   # the two tools the lessons carry


def test_handoff_read_only_on_restored_snapshot_is_not_attributed_as_legal_edit(tmp_path: Path) -> None:
    _, mapping = student_snapshot(tmp_path, '{"command": "printf \\"x = 2\\\\n\\" > /app/a.py"}')
    rewriting = Box(tmp_path / "restored")
    task_at(tmp_path / "tasks", rewriting, passes_when="x = 3")
    (rewriting.root / "app" / "shipped-untracked.txt").write_text("from base image\n")
    made, _ = teacher_of(
        rewriting.root,
        [call('{"command": "cat /app/a.py"}', identifier="t1"),
         call('{"command": "printf \\"x = 3\\\\n\\" > /app/a.py"}', identifier="t2")],
        mapping,
    )
    record = run(made, rewriting)
    first, second = record["events"][:2]
    assert first["legal_edit"] is False and "shipped-untracked.txt" not in first["files"]
    assert second["legal_edit"] is True and "a.py" in second["files"]
    assert not (made.logs_dir / "snapshot").exists() and record["first_legal_edit"] == 2


def test_http_transport_defaults_max_tokens_to_4096_and_allows_override(monkeypatch, tmp_path: Path) -> None:
    """Default 4096 max_tokens prevents truncating multi-line patch heredocs, while probe_max_tokens overrides it."""
    seen: list[dict] = []

    def fake_post(base_url: str, body: dict, key: str | None, route: str = "") -> dict:
        seen.append(dict(body))
        return {"choices": [{"message": {"role": "assistant", "content": None, "tool_calls": []}}], "usage": {}}

    monkeypatch.setattr(probe, "_post", fake_post)
    transport = probe.http_transport("http://example.invalid/v1", "m", None, False)
    asyncio.run(transport([{"role": "user", "content": "hi"}], probe.TOOLS))
    assert seen[-1]["max_tokens"] == 4096

    agent = probe.ProbeAgent(
        logs_dir=tmp_path / "trial" / "agent",
        probe_base_url="http://example.invalid/v1",
        probe_model="m",
        probe_max_tokens=2048,
    )
    asyncio.run(agent._transport([{"role": "user", "content": "hi"}], probe.TOOLS))
    assert seen[-1]["max_tokens"] == 2048


def test_non_tool_empty_reply_uses_non_empty_whitespace_content_not_null(tmp_path: Path) -> None:
    """LiteLLM normalizes empty strings to null, so non-tool turns without visible text use a single space."""
    box = Box(tmp_path)
    empty_none = {"role": "assistant", "content": None, "_usage": {"prompt_tokens": 10, "completion_tokens": 1}}
    think_only = {"role": "assistant", "content": "<think>considering</think>  ",
                  "_usage": {"prompt_tokens": 10, "completion_tokens": 2}}
    made, asked = agent_of(tmp_path, [empty_none, think_only, call('{"command": "cat /app/a.py"}')], max_calls=4)
    record = run(made, box)
    assert len(record["events"]) == 4
    assert asked[1][-2] == {"role": "assistant", "content": " "}
    assert asked[2][-2] == {"role": "assistant", "content": " "}
    assert asked[2][-1] == {"role": "user", "content": "error: the model called no tool"}
    assert asked[3][-2]["content"] is None and len(asked[3][-2]["tool_calls"]) == 1


def test_concise_thought_and_trajectory_thoughts(tmp_path: Path) -> None:
    """`concise_thought` keeps bounded visible/concluding planning text while stripping thinking and tool XML."""
    msg_content = {
        "content": "<think>hidden</think>First I will inspect calc.py.<tool_call><function=shell></function></tool_call>",
        "reasoning_content": "Unused long reasoning",
    }
    assert probe.concise_thought(msg_content) == "First I will inspect calc.py."

    long_reasoning = (
        "Let me inspect the repository structure and check old commits first.\n\n"
        "Sentence one is just exploratory background fluff that we do not need when there is a clearer action sentence. "
        "Now I will edit pkg/calc.py to fix the sign bug in add()."
    )
    thought = probe.concise_thought({"content": "", "reasoning_content": long_reasoning}, max_chars=90)
    assert thought is not None and len(thought) <= 90
    assert thought == "Now I will edit pkg/calc.py to fix the sign bug in add()."
    assert "<think>" not in thought and "<tool_call>" not in thought

    trial = tmp_path / "trial"
    (trial / "agent").mkdir(parents=True)
    rows = [
        {
            "response_body": {
                "choices": [{
                    "message": {
                        "role": "assistant",
                        "content": "Checking a.py before editing.",
                        "tool_calls": [{"id": "c1", "type": "function",
                                        "function": {"name": "shell", "arguments": '{"command": "cat a.py"}'}}],
                    }
                }]
            }
        },
        {
            "response_body": {
                "choices": [{
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "reasoning_content": "Tests passed cleanly.\n\nEverything looks verified, calling finish now.",
                        "tool_calls": [{"id": "c2", "type": "function",
                                        "function": {"name": "finish", "arguments": "{}"}}],
                    }
                }]
            }
        },
    ]
    (trial / "agent" / "litellm-trajectory.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    extracted = probe.trajectory_thoughts(trial)
    assert extracted == [
        ("shell", "cat a.py", "Checking a.py before editing."),
        ("finish", "", "Everything looks verified, calling finish now."),
    ]


def test_cancelled_run_writes_probe_record_with_snapshot(tmp_path: Path) -> None:
    box = Box(tmp_path)
    made, _ = agent_of(
        tmp_path,
        [
            call('{"command": "printf \\"x = 3\\\\n\\" > /app/a.py"}', identifier="c1"),
            call('{"command": "sleep 30"}', identifier="c2"),
        ],
        max_calls=4,
    )

    async def run_timed() -> None:
        with pytest.raises((asyncio.TimeoutError, TimeoutError, asyncio.CancelledError)):
            await asyncio.wait_for(made.run("Edit a.py and test.", box, None), timeout=0.6)

    asyncio.run(run_timed())
    record = json.loads((made.logs_dir / made._record_name).read_text())
    assert record["first_legal_edit"] == 1
    assert record["snapshot"] == {"call": 1, "patch": "call-1.patch"}
    assert len(record["events"]) == 2
    assert record["error"].startswith("CancelledError:")
    assert (made.logs_dir / "snapshot" / "call-1.patch").is_file()


def test_four_tool_harness_head_tail_dual_snapshots_and_handoff_modes(tmp_path: Path) -> None:
    """Exercise 4-tool agent execution, grader path blocking, unique str_replace checks, head_tail clipping,
    dual snapshots (`snapshot_pre_edit` + `snapshot_terminal`), and `terminal_repair`/`pre_edit` handoffs."""
    task_root = tmp_path / "tasks" / "a-task"
    (task_root / "tests").mkdir(parents=True)
    (task_root / "task.toml").write_text("[verifier]\ntimeout_sec = 60\n")
    (task_root / "tests" / "test.sh").write_text('#!/bin/bash\n[ "$(cat /app/a.py)" = "x = 3" ] && echo 1 > /logs/verifier/reward.txt || echo 0 > /logs/verifier/reward.txt\n')

    s_home = tmp_path / "student4"
    s_box = Box(s_home)
    (s_box.root / "app" / "b.py").write_text("y = 1\ny = 1\n")
    subprocess.run([*GIT, "-C", str(s_box.root / "app"), "add", "b.py"], check=True, capture_output=True)
    subprocess.run([*GIT, "-C", str(s_box.root / "app"), "commit", "-qm", "add b"], check=True, capture_output=True)
    (s_home / "trial" / "agent").mkdir(parents=True)
    (s_home / "trial" / "config.json").write_text(json.dumps({"task": {"path": str(task_root)}}))

    long_py = "print('H' * 7000 + 'M' * 2000 + 'T' * 7000)"
    transport_s, asked_s = scripted([
        call('{"path": "/tests/test.sh"}', name="view_file", identifier="vf-blk"),
        call('{"path": "a.py"}', name="view_file", identifier="vf-ok"),
        call('{"path": "b.py", "old_str": "y = 1", "new_str": "y = 2"}', name="str_replace", identifier="sr-dup"),
        call('{"path": "a.py", "old_str": "x = 1", "new_str": "x = 2"}', name="str_replace", identifier="sr-wrong"),
        call(json.dumps({"command": f'python3 -c "{long_py}"', "timeout_sec": 30}), name="shell", identifier="sh-ht"),
    ])
    agent = probe.ProbeAgent(
        logs_dir=s_home / "trial" / "agent",
        probe_max_calls=5,
        probe_tool_set="four_tool",
        probe_clip_mode="head_tail",
        probe_transport=transport_s,
    )
    record = run(agent, s_box)
    assert record["tool_set"] == "four_tool" and record["clip_mode"] == "head_tail"
    assert len(asked_s) == 5
    assert "error: path not permitted" in record["events"][0]["observation"]
    assert "1: x = 1" in record["events"][1]["observation"]
    assert "matched 2 times" in record["events"][2]["observation"] and (s_box.root / "app" / "b.py").read_text() == "y = 1\ny = 1\n"
    assert record["events"][3]["legal_edit"] is True and record["events"][3]["tool"] == "str_replace"
    obs_ht = record["events"][4]["observation"]
    assert "truncated" in obs_ht and obs_ht.startswith("HHHH") and "TTTT\n(exit status 0)" in obs_ht
    assert record["snapshot_pre_edit"]["call"] == 3 and record["snapshot_terminal"]["call"] == 5
    pre_hist = json.loads((agent.logs_dir / "snapshot" / "pre_edit_history.json").read_text())
    assert [m["role"] for m in pre_hist] == ["system", "user", "assistant", "tool", "assistant", "tool", "assistant", "tool"]
    assert (agent.logs_dir / "snapshot" / "terminal.patch").is_file()

    mapping = tmp_path / "map4.json"
    mapping.write_text(json.dumps({"a-task": str(s_home / "trial")}))

    # 1. `terminal_repair` restores student's broken terminal patch & lets teacher repair via str_replace.
    h_home = Box(tmp_path / "fresh_term")
    task_at(tmp_path / "task_term", h_home, passes_when="x = 3")
    t_term, asked_term = scripted([call('{"path": "a.py", "old_str": "x = 2", "new_str": "x = 3"}', name="str_replace", identifier="t1")])
    h_term = handoff.HandoffAgent(
        logs_dir=h_home.root / "trial" / "agent",
        handoff_map=str(mapping),
        handoff_max_calls=4,
        handoff_mode="terminal_repair",
        probe_tool_set="four_tool",
        probe_clip_mode="head_tail",
        probe_transport=t_term,
    )
    rec_term = run(h_term, h_home)
    assert rec_term["continued"] is True and rec_term["restored"] is True and rec_term["prefix_reward"] == 0.0
    assert (h_home.root / "app" / "a.py").read_text() == "x = 3\n"
    assert "Prior diff:" in asked_term[0][rec_term["teacher_boundary"] - 1]["content"]

    # 2. `pre_edit` restores before student's wrong edit (a.py == x = 1) with clean reads intact.
    p_home = Box(tmp_path / "fresh_pre")
    task_at(tmp_path / "task_pre", p_home, passes_when="x = 3")
    t_pre, _ = scripted([call('{"path": "a.py", "old_str": "x = 1", "new_str": "x = 3"}', name="str_replace", identifier="p1")])
    h_pre = handoff.HandoffAgent(
        logs_dir=p_home.root / "trial" / "agent",
        handoff_map=str(mapping),
        handoff_max_calls=4,
        handoff_mode="pre_edit",
        probe_tool_set="four_tool",
        probe_clip_mode="head_tail",
        probe_transport=t_pre,
    )
    rec_pre = run(h_pre, p_home)
    assert rec_pre["continued"] is True and rec_pre["restored"] is True
    assert (p_home.root / "app" / "a.py").read_text() == "x = 3\n"


def test_http_transport_sampling_and_transient_retry(monkeypatch) -> None:
    """Verify sampling/reasoning fields and exponential-backoff retry on transient HTTP errors."""
    seen_bodies: list[dict] = []
    attempts = {"n": 0}

    def fake_post(base_url: str, body: dict, key: str | None, route: str = "") -> dict:
        attempts["n"] += 1
        seen_bodies.append(body)
        if attempts["n"] == 1:
            raise probe.urllib.error.HTTPError(base_url, 503, "busy", {}, None)
        return {"choices": [{"message": {"role": "assistant", "tool_calls": []}}], "usage": {"prompt_tokens": 5}}

    monkeypatch.setattr(probe, "_post", fake_post)
    transport = probe.http_transport(
        "http://127.0.0.1:4101/v1", "m", "k", False, "r", max_tokens=512,
        temperature=0.65, top_p=0.95, reasoning_effort="low",
        extra_body={"repetition_penalty": 1.05}, http_retries=2, retry_backoff_sec=0.0,
    )
    out = asyncio.run(transport([{"role": "user", "content": "hi"}], probe.FOUR_TOOLS))
    assert attempts["n"] == 2 and out["_usage"] == {"prompt_tokens": 5}
    assert seen_bodies[-1]["temperature"] == 0.65 and seen_bodies[-1]["top_p"] == 0.95
    assert seen_bodies[-1]["reasoning_effort"] == "low" and seen_bodies[-1]["repetition_penalty"] == 1.05


@pytest.mark.parametrize("disable_python", ["0", "1"])
def test_view_file_and_str_replace_python_and_perl_parity(tmp_path: Path, disable_python: str) -> None:
    """Verify view_file/str_replace commands behave identically under Python 3 and forced-Perl fallback."""
    import os

    spec = importlib.util.spec_from_file_location("replay_protocol", ROOT / "scripts" / "replay_protocol.py")
    assert spec is not None and spec.loader is not None
    replay_protocol = importlib.util.module_from_spec(spec)
    sys.modules["replay_protocol"] = replay_protocol
    spec.loader.exec_module(replay_protocol)

    assert "current working directory" in probe.SYSTEM_FOUR_TOOL
    assert "verified" in probe.SYSTEM_FOUR_TOOL

    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_secret.py").write_text("SECRET = 1\n")
    (repo / "src").mkdir()

    src_file = repo / "src" / "app.txt"
    src_file.write_bytes(b"line1\r\nline2 [a-z].* caf\xc3\xa9\r\ndup\n")
    src_file.chmod(0o755)
    (repo / "empty.txt").write_text("")
    (repo / "blank_tail.txt").write_text("alpha\n\n")
    (repo / "binary.bin").write_bytes(b"ELF\x00\x01\x02")
    (repo / "bad_utf8.txt").write_bytes(b"hi\xffworld\n")
    (repo / "long.txt").write_text("x" * 13000 + "\n")
    (repo / "dup.txt").write_text("same\nsame\n")

    env = {**os.environ, "LEGOFLOW_DISABLE_PYTHON": disable_python}

    def sh(cmd: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["sh", "-c", cmd], check=False, cwd=str(repo), env=env, text=True, capture_output=True)

    # Windowed reads, CRLF/blank-tail line counting, empty file, beyond EOF, and long line truncation.
    r_win = sh(probe.view_file_command("src/app.txt", 2, 3, root=str(repo)))
    assert r_win.returncode == 0
    assert "2: line2 [a-z].* café\n3: dup\n[showing lines 2-3 of 3 in src/app.txt]" == r_win.stdout.strip()

    assert sh(probe.view_file_command("empty.txt", root=str(repo))).stdout.strip() == "[empty file: empty.txt]"
    assert "[showing lines 1-2 of 2 in blank_tail.txt]" in sh(probe.view_file_command("blank_tail.txt", root=str(repo))).stdout
    r_eof = sh(probe.view_file_command("src/app.txt", 10, root=str(repo)))
    assert r_eof.returncode == 0 and r_eof.stdout.strip() == "[start_line 10 beyond EOF (3 lines) in src/app.txt]"
    r_long = sh(probe.view_file_command("long.txt", 1, 1, root=str(repo)))
    assert r_long.returncode == 0 and len(r_long.stdout.splitlines()[0]) == 12000

    # Security and binary/missing/UTF-8 error gates.
    for blocked in (".git/HEAD", "../tests/test_secret.py"):
        r_blk = sh(probe.view_file_command(blocked, root=str(repo)))
        assert r_blk.returncode == 2 and f"error: path not permitted: {blocked}" in r_blk.stdout
        r_sblk = sh(probe.str_replace_command(blocked, "a", "b", root=str(repo)))
        assert r_sblk.returncode == 2 and f"error: path not permitted: {blocked}" in r_sblk.stdout

    r_miss = sh(probe.view_file_command("nope.txt", root=str(repo)))
    assert r_miss.returncode == 2 and "error: file not found: nope.txt" in r_miss.stdout
    assert sh(probe.view_file_command("src", root=str(repo))).returncode == 2
    r_bin = sh(probe.view_file_command("binary.bin", root=str(repo)))
    assert r_bin.returncode == 2 and "error: cannot view binary file: binary.bin" in r_bin.stdout
    r_bad_view = sh(probe.view_file_command("bad_utf8.txt", root=str(repo)))
    assert r_bad_view.returncode == 0 and "1: hi" in r_bad_view.stdout and "world" in r_bad_view.stdout
    r_bad_edit = sh(probe.str_replace_command("bad_utf8.txt", "hi", "bye", root=str(repo)))
    assert r_bad_edit.returncode == 2 and "error: file is not valid UTF-8: bad_utf8.txt" in r_bad_edit.stdout

    # str_replace validation and atomic edit with regex metacharacters, UTF-8, and mode preservation.
    assert sh(probe.str_replace_command("dup.txt", "", "x", root=str(repo))).returncode == 1
    assert "old_str not found" in sh(probe.str_replace_command("dup.txt", "absent", "x", root=str(repo))).stdout
    r_dup = sh(probe.str_replace_command("dup.txt", "same", "one", root=str(repo)))
    assert r_dup.returncode == 1 and "matched 2 times" in r_dup.stdout

    r_ok = sh(probe.str_replace_command("src/app.txt", "line2 [a-z].* café", "line2 fixed café!", root=str(repo)))
    assert r_ok.returncode == 0
    assert "--- a/src/app.txt" in r_ok.stdout and "+++ b/src/app.txt" in r_ok.stdout
    assert "-line2 [a-z].* café" in r_ok.stdout and "+line2 fixed café!" in r_ok.stdout
    assert (src_file.stat().st_mode & 0o777) == 0o755
    assert "line2 fixed café!" in src_file.read_text(encoding="utf-8")

    r_noop = sh(probe.str_replace_command("dup.txt", "same\nsame", "same\nsame", root=str(repo)))
    assert r_noop.returncode == 0 and r_noop.stdout.strip() == "updated dup.txt"

    # Verify replay_protocol dispatches through the exact same command builders.
    rp_view = replay_protocol.command_of(
        {"kind": "view_file", "path": "dup.txt", "start_line": 1, "end_line": 1},
    )
    assert rp_view is not None and "1: same" in sh(rp_view).stdout
    rp_edit = replay_protocol.command_of(
        {"kind": "str_replace", "path": "dup.txt", "old_str": "same\nsame", "new_str": "one\ntwo"},
    )
    assert rp_edit is not None and sh(rp_edit).returncode == 0
    assert (repo / "dup.txt").read_text() == "one\ntwo\n"



