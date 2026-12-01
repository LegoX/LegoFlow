"""scripts/fork_agent.py: the Harbor agent that continues a finished trial of its task from where it stopped.

A trial ends with the agent declaring the task done, a patch in the tree and a conversation on disk. The fork
agent puts the last work and the conversation back into a fresh container and has the same agent continue from
a message. These tests run it against a stand-in for Harbor's environment on a temporary directory and a stand-in
for the block's own agent, which remembers what it was asked to run.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("fork_agent", ROOT / "scripts" / "fork_agent.py")
fork = importlib.util.module_from_spec(spec)
sys.modules.setdefault(spec.name, fork)
spec.loader.exec_module(fork)

PATCH = """diff --git a/a.py b/a.py
index 1111111..2222222 100644
--- a/a.py
+++ b/a.py
@@ -1 +1 @@
-x = 1
+x = 3
"""


class LocalEnvironment:
    """Stands in for Harbor's environment: `/app` is a git repository under a temporary root, and
    `/tmp/legoflow-fork.patch` a file under it."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.is_mounted = True
        (root / "app").mkdir(parents=True)
        (root / "tmp").mkdir()
        (root / "app" / "a.py").write_text("x = 1\n")
        for command in (["git", "init", "-q"], ["git", "add", "-A"],
                        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "baseline"]):
            subprocess.run(command, cwd=root / "app", check=True)

    async def exec(self, command, cwd=None, env=None, timeout_sec=None, user=None):
        """Run one of the agent's commands where the container would: the paths it names are mapped first."""
        command = re.sub(r"(?<![\w/.-])/app(?![\w.-])", str(self.root / "app"), command)
        command = re.sub(r"(?<![\w/.-])/tmp/", f"{self.root / 'tmp'}/", command)
        proc = await asyncio.create_subprocess_shell(command, cwd=self.root / "app" if cwd is None else cwd,
                                                     stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        out, err = await asyncio.wait_for(proc.communicate(), timeout_sec or 60)
        return SimpleNamespace(return_code=proc.returncode, stdout=out.decode(), stderr=err.decode())

    async def upload_file(self, source_path, target_path):
        (self.root / "tmp" / Path(target_path).name).write_text(Path(source_path).read_text())


class FakeBase:
    """Stands in for the block's Claude Code agent: it remembers the instruction it was given and the flags it
    would have run with."""

    asked: list = []

    def __init__(self, logs_dir: Path, model_name: str | None = None, **kwargs):
        self.logs_dir, self.model_name = logs_dir, model_name

    def build_cli_flags(self) -> str:
        return "--max-turns 8"

    async def run(self, instruction: str, environment, context) -> None:
        self.asked.append((instruction, self.build_cli_flags()))


def finished_trial(where: Path, patch: str = PATCH, session: str = "s-123") -> Path:
    """A trial that ended with a recorded patch and a conversation on disk."""
    (where / "artifacts").mkdir(parents=True)
    (where / "artifacts" / "predict_patch.diff").write_text(patch)
    (where / "agent" / "sessions" / "projects" / "-app").mkdir(parents=True)
    (where / "agent" / "sessions" / "projects" / "-app" / f"{session}.jsonl").write_text("{}\n")
    return where


def make(trial: Path | None, root: Path, message: str | None = None):
    """A fork agent over the stand-in base, whose map names `trial` for the task `task-x` (or nobody)."""
    agent = object.__new__(fork.fork_agent_class(FakeBase))
    agent.logs_dir = root / "logs" / "task-x__abc" / "agent"
    agent.logs_dir.mkdir(parents=True)
    (agent.logs_dir.parent / "config.json").write_text(json.dumps({"task": {"path": str(root / "task-x")}}))
    agent._trials = {"task-x": str(trial)} if trial else {}
    agent._map_path, agent._map_error, agent._message_error = "map.json", None, None
    agent._message = message or fork.DEFAULT_MESSAGE
    agent._messages, agent._message_map, agent._resume = None, "messages.json", None
    FakeBase.asked = []
    return agent


def test_the_fork_puts_the_agents_last_work_and_conversation_back_and_resumes_it(tmp_path):
    environment = LocalEnvironment(tmp_path / "box")
    trial = finished_trial(tmp_path / "trial")
    agent = make(trial, tmp_path, message="Test what you changed, including what depends on it.")
    asyncio.run(agent.run("solve the task", environment, None))
    assert (environment.root / "app" / "a.py").read_text() == "x = 3\n"          # the agent's last work
    kept = agent.logs_dir / "sessions" / "projects" / "-app" / "s-123.jsonl"
    assert kept.read_text() == "{}\n"
    assert agent.asked == [("Test what you changed, including what depends on it.", "--max-turns 8 --resume s-123")]
    written = json.loads((agent.logs_dir / "fork.json").read_text())
    assert (written["task"], written["session"], written["continued"], written["error"]) == ("task-x", "s-123", True, None)
    # left uncommitted on the baseline, as the agent left it: `git status` and `git diff` show it
    shown = subprocess.run(["git", "status", "--short"], cwd=environment.root / "app", capture_output=True, text=True)
    assert shown.stdout == " M a.py\n"
    assert not (agent.logs_dir / "sessions" / ".claude.json").exists()


def test_the_task_is_named_from_the_tasks_own_directory_however_harbor_shortened_the_trials(tmp_path):
    """Harbor cuts a trial directory's name to 32 characters; the map is keyed by the task's full name, which
    the trial's own configuration tells. A task looked up by the shortened name would run as a fresh trial and
    be counted as a fork."""
    environment = LocalEnvironment(tmp_path / "box")
    trial = finished_trial(tmp_path / "trial")
    full = "academysoftwarefoundation__openvdb-1234"
    agent = object.__new__(fork.fork_agent_class(FakeBase))
    agent.logs_dir = tmp_path / "logs" / "academysoftwarefoundatio__abc" / "agent"
    agent.logs_dir.mkdir(parents=True)
    (agent.logs_dir.parent / "config.json").write_text(json.dumps({"task": {"path": str(tmp_path / full)}}))
    agent._trials = {full: str(trial)}
    agent._map_path, agent._map_error, agent._message_error, agent._resume = "map.json", None, None, None
    agent._message, agent._messages = fork.DEFAULT_MESSAGE, None
    FakeBase.asked = []
    asyncio.run(agent.run("solve the task", environment, None))
    assert (environment.root / "app" / "a.py").read_text() == "x = 3\n" and agent.asked
    assert json.loads((agent.logs_dir / "fork.json").read_text())["task"] == full


def test_a_recorded_patch_with_a_binary_change_is_recorded_not_continued(tmp_path):
    """Harbor writes a binary change as `Binary files … differ`, which no `git apply` takes: the fork would
    fail in the container; it is refused before, and said so."""
    environment = LocalEnvironment(tmp_path / "box")
    trial = finished_trial(tmp_path / "trial", patch=PATCH + "diff --git a/i.png b/i.png\nBinary files a/i.png and b/i.png differ\n")
    agent = make(trial, tmp_path)
    try:
        asyncio.run(agent.run("solve the task", environment, None))
    except RuntimeError as error:
        assert "binary" in str(error)
    assert agent.asked == [] and (environment.root / "app" / "a.py").read_text() == "x = 1\n"
    written = json.loads((agent.logs_dir / "fork.json").read_text())
    assert "binary" in written["error"] and written["message"] is None      # no message was given: the key says so


def test_a_message_file_that_cannot_be_read_is_recorded_in_each_trial(tmp_path):
    environment = LocalEnvironment(tmp_path / "box")
    agent = make(None, tmp_path)
    agent._message_error = "OSError: the message file /nowhere/message.txt cannot be read"
    try:
        asyncio.run(agent.run("solve the task", environment, None))
    except RuntimeError as error:
        assert "/nowhere/message.txt" in str(error)
    assert agent.asked == []


def test_a_task_the_map_does_not_name_runs_as_a_fresh_trial(tmp_path):
    environment = LocalEnvironment(tmp_path / "box")
    agent = make(None, tmp_path)
    asyncio.run(agent.run("solve the task", environment, None))
    assert agent.asked == [("solve the task", "--max-turns 8")]
    written = json.loads((agent.logs_dir / "fork.json").read_text())
    assert (written["continued"], written["session"], written["error"]) == (False, None, None)
    assert (environment.root / "app" / "a.py").read_text() == "x = 1\n"


def test_a_recorded_patch_that_does_not_apply_ends_the_fork_without_running_the_agent(tmp_path):
    environment = LocalEnvironment(tmp_path / "box")
    (environment.root / "app" / "a.py").write_text("something else\n")
    trial = finished_trial(tmp_path / "trial")
    agent = make(trial, tmp_path)
    try:
        asyncio.run(agent.run("solve the task", environment, None))
    except RuntimeError as error:
        assert "does not apply" in str(error)
    else:
        raise AssertionError("a fork from a state that cannot be put back must not run the agent")
    assert agent.asked == [] and json.loads((agent.logs_dir / "fork.json").read_text())["error"]


def test_a_trial_whose_conversation_cannot_be_found_is_not_continued(tmp_path):
    environment = LocalEnvironment(tmp_path / "box")
    trial = finished_trial(tmp_path / "trial")
    for file in (trial / "agent" / "sessions").rglob("*.jsonl"):
        file.unlink()
    agent = make(trial, tmp_path)
    try:
        asyncio.run(agent.run("solve the task", environment, None))
    except RuntimeError as error:
        assert "conversation" in str(error)
    assert agent.asked == []


def test_the_conversation_is_found_from_the_transcript_or_from_its_single_file(tmp_path):
    trial = finished_trial(tmp_path / "one", session="from-file")
    assert fork.session_id(trial) == "from-file"
    (trial / "agent" / "claude-code.txt").write_text('{"type":"result","session_id":"from-transcript"}\n')
    assert fork.session_id(trial) == "from-transcript"
    assert fork.session_id(tmp_path / "nowhere") is None


def test_the_agent_refuses_to_start_without_a_map(tmp_path):
    try:
        fork.fork_agent_class(FakeBase)(tmp_path / "logs", fork_map=None)
    except ValueError as error:
        assert "fork_map" in str(error)
    else:
        raise AssertionError("a fork agent without a map must be refused")


def test_a_map_that_cannot_be_read_fails_every_trial_before_any_runs(tmp_path):
    """Every task would be continued from a map that is not there: a fresh trial run in its place would be
    counted as a fork, so none runs."""
    environment = LocalEnvironment(tmp_path / "box")
    agent = make(None, tmp_path)
    agent._map_error = "ValueError: map.json is not JSON"
    try:
        asyncio.run(agent.run("solve the task", environment, None))
    except RuntimeError as error:
        assert "map.json is not JSON" in str(error)
    assert agent.asked == []
    assert json.loads((agent.logs_dir / "fork.json").read_text())["error"] == "ValueError: map.json is not JSON"


def test_a_message_map_gives_each_continued_task_its_own_message(tmp_path):
    """Two arms of an experiment at one state differ only in the message. The map is keyed by the task's name, as
    the fork map is, and the record says which message was given, so that an arm can be checked afterwards."""
    environment = LocalEnvironment(tmp_path / "box")
    trial = finished_trial(tmp_path / "trial")
    agent = make(trial, tmp_path)
    own = "An account of a difficulty in another repository. Check what depends on what you changed."
    agent._messages = {"task-x": own}
    asyncio.run(agent.run("solve the task", environment, None))
    assert agent.asked == [(own, "--max-turns 8 --resume s-123")]
    written = json.loads((agent.logs_dir / "fork.json").read_text())
    assert written["message"] == hashlib.sha256(own.encode()).hexdigest()[:16]


def test_a_continued_task_the_message_map_does_not_name_is_not_run(tmp_path):
    """It would be continued from another arm's message, or from the default, and counted in that arm."""
    environment = LocalEnvironment(tmp_path / "box")
    trial = finished_trial(tmp_path / "trial")
    agent = make(trial, tmp_path)
    agent._messages = {}
    try:
        asyncio.run(agent.run("solve the task", environment, None))
    except RuntimeError as error:
        assert "no message for task 'task-x'" in str(error)
    else:
        raise AssertionError("a continued task without its own message must not run")
    assert agent.asked == [] and (environment.root / "app" / "a.py").read_text() == "x = 1\n"
    written = json.loads((agent.logs_dir / "fork.json").read_text())
    assert written["error"] == "LookupError: the message map messages.json names no message for task 'task-x'"
    assert written["message"] is None


def test_a_fresh_task_is_not_held_to_the_message_map(tmp_path):
    environment = LocalEnvironment(tmp_path / "box")
    agent = make(None, tmp_path)
    agent._messages = {}
    asyncio.run(agent.run("solve the task", environment, None))
    assert agent.asked == [("solve the task", "--max-turns 8")]


def test_a_message_map_that_cannot_be_read_fails_every_trial(tmp_path):
    """Read through the agent's own constructor: a file that is missing, is not JSON, or does not give each task
    a text of its own. A good one is kept, and an agent without one has none."""
    (tmp_path / "broken.json").write_text("{not json")
    (tmp_path / "wrong.json").write_text(json.dumps({"task-x": ["a", "list"]}))
    (tmp_path / "empty.json").write_text(json.dumps({"task-x": "  "}))
    (tmp_path / "list.json").write_text(json.dumps(["task-x"]))
    (tmp_path / "null.json").write_text("null")
    (tmp_path / "scalar.json").write_text('"a text"')
    for path in (tmp_path / "nowhere.json", tmp_path / "broken.json", tmp_path / "wrong.json", tmp_path / "empty.json",
                 tmp_path / "list.json", tmp_path / "null.json", tmp_path / "scalar.json"):
        agent = fork.fork_agent_class(FakeBase)(tmp_path / "logs", fork_map="map.json", fork_message_map=str(path))
        assert agent._message_error and path.name in agent._message_error and agent._messages == {}, path.name
    (tmp_path / "good.json").write_text(json.dumps({"task-x": "its own message", "task-y": "another"}))
    agent = fork.fork_agent_class(FakeBase)(tmp_path / "logs", fork_map="map.json", fork_message_map=str(tmp_path / "good.json"))
    assert agent._message_error is None and agent._messages == {"task-x": "its own message", "task-y": "another"}
    assert fork.fork_agent_class(FakeBase)(tmp_path / "logs", fork_map="map.json")._messages is None


def test_a_task_only_the_message_map_names_runs_as_a_fresh_trial(tmp_path):
    """The message map never decides what is continued; the fork map does."""
    environment = LocalEnvironment(tmp_path / "box")
    agent = make(None, tmp_path)
    agent._messages = {"task-x": "a message for a continuation"}
    asyncio.run(agent.run("solve the task", environment, None))
    assert agent.asked == [("solve the task", "--max-turns 8")]
    assert (environment.root / "app" / "a.py").read_text() == "x = 1\n"
