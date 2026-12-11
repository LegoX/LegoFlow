#!/usr/bin/env python3
"""The Harbor agent that continues a finished trial of its task from where it stopped.

A trial ends with the agent declaring the task done, a patch in the tree and a conversation on disk. This agent
starts a container of the task's image, puts the agent's last work back (the patch Harbor recorded for the
trial, uncommitted as the agent left it), puts its conversation back, and has the same agent continue it from a
message, for a bounded number of turns. The continuation runs exactly as the block runs a trial: the same
command, environment and gateway, because the agent is the block's own, resumed. The verifier then scores the
tree as it scores any trial. Nothing else of the trial reaches the container.

    PYTHONPATH=<repository>/scripts harbor run --path <task links> --agent-import-path fork_agent:ForkAgent \\
        --ak max_turns=8 --ak temperature=1.0 --ak fork_map=<map.json> [--ak fork_message_file=<file>] \\
        [--ak fork_message_map=<messages.json>] ... and the agent environment the block's launcher passes

`fork_map` gives each task, by the name of its directory, the directory of the trial to continue. A task the map
does not name runs as a fresh trial, with its instruction. `fork_message_file` holds the message the agent is
continued from; without it a default message asks the agent to test what it changed, including what depends on
it. `fork_message_map` holds a message for each task by name, for runs whose arms differ only in that message: a
continued task then has its own message and is not continued without one. The trial writes `agent/fork.json`:
what it continued from, the message it was given (by a hash of its text), or why it could not. A trial whose
recorded patch holds a binary change is not continued (Harbor writes such a change as a notice no `git apply`
takes), and a map or a message that cannot be read fails every trial, so that none runs as something it is not.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import shlex
import shutil
from pathlib import Path

try:
    from harbor.agents.custom.claude_code import CustomClaudeCode
except ImportError:                                  # a host that only tests the fork has no Harbor
    CustomClaudeCode = object                        # type: ignore[misc,assignment]

logger = logging.getLogger(__name__)

TRANSCRIPT = Path("agent") / "claude-code.txt"
CONVERSATIONS = Path("agent") / "sessions" / "projects"
PATCH = Path("artifacts") / "predict_patch.diff"
PATCH_IN_CONTAINER = "/tmp/legoflow-fork.patch"
BINARY = re.compile(r"^(?:GIT binary patch.*|Binary files .* differ)\s*$", re.M)   # no `git apply` takes these
DEFAULT_MESSAGE = ("Before you finish: test what you changed, including anything that depends on it, "
                   "and fix what the tests show.")


def session_id(trial: Path) -> str | None:
    """The id of the conversation a trial ran: from the last result of its transcript, or else from the name of
    the one conversation file it left. None when neither tells."""
    try:
        lines = (Path(trial) / TRANSCRIPT).read_text(errors="replace").splitlines()
    except OSError:
        lines = []
    for line in reversed(lines):
        if '"session_id"' not in line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("session_id"):
            return str(event["session_id"])
    folder = Path(trial) / CONVERSATIONS
    files = sorted(folder.glob("*/*.jsonl")) if folder.is_dir() else []
    return files[0].stem if len(files) == 1 else None


async def put_work_back(environment) -> None:
    """Apply the patch Harbor recorded for the trial to the container's repository, and leave it uncommitted on
    the baseline: that is how the agent left its work, and Harbor takes a trial's patch against the baseline
    whether it is committed or not."""
    found = await environment.exec(command="git rev-parse --show-toplevel", user="root")
    root = (found.stdout or "").strip()
    if found.return_code != 0 or not root:
        raise RuntimeError("the container has no repository to put the agent's work back into")
    shown = await environment.exec(command=f"git -C {shlex.quote(root)} apply --whitespace=nowarn {PATCH_IN_CONTAINER}",
                                   user="root")
    if shown.return_code != 0:
        raise RuntimeError("the agent's recorded patch does not apply to the container's repository: "
                           f"{(shown.stderr or '').strip()[:200]}")


def put_conversation_back(trial: Path, logs_dir: Path) -> None:
    """Copy the trial's conversation where the block's agent keeps its conversations (`CLAUDE_CONFIG_DIR`,
    which the container sees under `/logs/agent/sessions`). The agent's own settings are not copied: the
    block's agent writes them before it starts, as it did for the trial."""
    source = Path(trial) / CONVERSATIONS
    if not source.is_dir():
        raise FileNotFoundError(f"the trial at {trial} left no conversation on disk")
    shutil.copytree(source, logs_dir / "sessions" / "projects", dirs_exist_ok=True)


def message_map_is_well_formed(messages: object) -> bool:
    """Whether a message map gives each task's name a text of its own."""
    return isinstance(messages, dict) and all(isinstance(task, str) and isinstance(text, str) and text.strip()
                                              for task, text in messages.items())


def fork_agent_class(base):
    """The fork agent over `base`, the block's own Claude Code agent: the continuation runs through its `run`,
    with the flags it builds and one more, `--resume`."""

    class ForkAgent(base):                          # type: ignore[misc,valid-type]
        """Harbor agent that continues a finished trial of its task from where it stopped."""

        def __init__(self, logs_dir: Path, model_name: str | None = None, fork_map: str | None = None,
                     fork_message_file: str | None = None, fork_message_map: str | None = None, **kwargs):
            super().__init__(logs_dir=logs_dir, model_name=model_name, **kwargs)
            if not fork_map:
                raise ValueError("fork_map: the JSON file that gives each task the trial it continues")
            self._map_path = fork_map
            self._map_error: str | None = None      # said in each trial's record, where it can be read
            try:
                self._trials: dict = json.loads(Path(fork_map).read_text())
            except (OSError, ValueError) as failure:
                self._trials, self._map_error = {}, f"{type(failure).__name__}: the map {fork_map} cannot be read: {failure}"
            self._message, self._message_error = DEFAULT_MESSAGE, None
            if fork_message_file:
                try:
                    self._message = Path(fork_message_file).read_text()
                except OSError as failure:
                    self._message_error = f"{type(failure).__name__}: the message file {fork_message_file} cannot be read: {failure}"
            self._messages: dict | None = None       # a message a task, when the run's arms differ only in it
            self._message_map: str | None = fork_message_map
            if fork_message_map:
                try:
                    self._messages = json.loads(Path(fork_message_map).read_text())
                    if not message_map_is_well_formed(self._messages):
                        raise ValueError("it must map each task's name to a text that is not empty")
                except (OSError, ValueError) as failure:
                    self._messages = {}
                    self._message_error = f"{type(failure).__name__}: the message map {fork_message_map} cannot be read: {failure}"
            self._resume: str | None = None

        def build_cli_flags(self) -> str:
            flags = super().build_cli_flags()
            return f"{flags} --resume {shlex.quote(self._resume)}" if self._resume else flags

        def _trial_for(self, task: str) -> Path:
            trial = Path(self._trials[task])            # a path in the map may be relative to the map
            if not trial.is_absolute():
                trial = Path(self._map_path).resolve().parent / trial
            if not (trial / "agent").is_dir():
                raise FileNotFoundError(f"the trial to continue for task {task!r} is not at {trial}: no agent directory")
            return trial

        async def _fork(self, environment, trial: Path) -> dict:
            """Put the trial's last work and its conversation back; say what will be continued."""
            session = session_id(trial)
            if not session:
                raise RuntimeError(f"the trial at {trial} left no conversation to continue")
            patch = trial / PATCH
            recorded = patch.read_text(errors="replace") if patch.is_file() else ""
            if BINARY.search(recorded):
                raise RuntimeError("the agent's recorded patch holds a binary change, written as a notice no "
                                   "`git apply` takes")
            if recorded.strip():
                await environment.upload_file(source_path=patch, target_path=PATCH_IN_CONTAINER)
                await put_work_back(environment)
            put_conversation_back(trial, self.logs_dir)
            self._resume = session
            return {"trial": str(trial), "session": session, "continued": True}

        def _record(self, environment, record: dict) -> None:
            """Write `agent/fork.json` in the trial's logs, which the container sees under `/logs/agent`."""
            path = self.logs_dir / "fork.json"
            if getattr(environment, "is_mounted", False):
                path.touch()
            path.write_text(json.dumps(record, indent=1), encoding="utf-8")

        async def run(self, instruction: str, environment, context) -> None:
            """Continue the task's trial from the message, or run the task as a fresh trial when the map does
            not name it. With a message map, a continued task has its own message or is not continued. A trial
            that cannot be put back is not continued: the fork is recorded as failed. A
            map or a message that cannot be read fails every trial, so none runs."""
            task = self.logs_dir.parent.name.rsplit("__", 1)[0]      # a trial directory is named `<task>__<id>`
            record: dict = {"task": task, "trial": None, "session": None, "continued": False,
                            "error": self._map_error or self._message_error, "message": None}
            named = None
            if record["error"] is None:
                try:
                    config = json.loads((self.logs_dir.parent / "config.json").read_text())
                    task = record["task"] = Path(config["task"]["path"]).name   # Harbor shortens the directory's name
                    named = self._trials.get(task)
                except (OSError, ValueError, KeyError, TypeError) as failure:
                    record["error"] = f"{type(failure).__name__}: the trial's configuration cannot be read: {failure}"
            message = self._message
            if record["error"] is None and named is not None:
                try:
                    if self._messages is not None:        # the run's arms differ in the message: none falls back
                        if task not in self._messages:
                            raise LookupError(f"the message map {self._message_map} names no message for task {task!r}")
                        message = self._messages[task]
                    record.update(await self._fork(environment, self._trial_for(task)))
                except (RuntimeError, OSError, ValueError, LookupError) as failure:
                    logger.warning("task %s cannot be continued: %s: %s", task, type(failure).__name__, failure,
                                   exc_info=True)
                    record["error"] = f"{type(failure).__name__}: {failure}"
                    self._record(environment, record)
                    raise RuntimeError(record["error"]) from failure
            given = message if record["continued"] else instruction
            record["message"] = hashlib.sha256(given.encode("utf-8")).hexdigest()[:16]
            self._record(environment, record)
            if record["error"] is not None:
                raise RuntimeError(record["error"])
            await super().run(given, environment, context)

    return ForkAgent


ForkAgent = fork_agent_class(CustomClaudeCode)
