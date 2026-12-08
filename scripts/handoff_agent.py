#!/usr/bin/env python3
"""The Harbor agent a teacher runs as when it continues a student's work.

A student that made a real edit and stopped there left a snapshot (`probe_agent.py`: the whole change from the
baseline, and the public conversation up to it). This agent starts a fresh container of the task's image, puts that
change back, checks that the tree is the snapshot's tree, and has a teacher continue the same conversation for a
bounded number of calls, in the harness the student used: one shell tool and a finish.

    PYTHONPATH=<repository>/scripts harbor run --path <task links> --agent-import-path handoff_agent:HandoffAgent \\
        --ak handoff_map=<map.json> [--ak handoff_max_calls=8] --ak probe_base_url=<proxy> --ak probe_model=<teacher> ...

`handoff_map` gives each task, by name, the trial directory of the student's probe. A task the map does not name
runs as a fresh start by the teacher, and so does one whose probe made no real edit and so kept no snapshot (the
record says so under `snapshot_note`: it is then the teacher's own repair, not a continuation). The trial writes `agent/handoff.json`: the snapshot's two hashes, whether the
tree came back as it was, the score of the student's prefix (the task's tests run on the restored tree before the
teacher starts; what the tests leave behind stays), where the teacher's part of the conversation begins
(`teacher_boundary`: everything before it is the student's and supervises nothing), every teacher call with its
cost, and `repair_credit`: 0 when the student's prefix already passed the tests, since the repair was not the
teacher's; null otherwise, until a scorer decides.

A snapshot that does not apply to the fresh tree, or whose tree does not come back as it was, is not continued:
the record says so and the trial fails. The prefix is scored in isolation (`replay_protocol.py`): what the tests
change or leave is undone before the teacher starts, the tree is checked again, and the task's tests, which the
scoring copied into the container, are removed before the teacher gets a shell there. shortcut: a change inside a
git submodule is carried by no snapshot, which is a `git diff`; such a snapshot is refused as unrestorable. The
`probe_*` arguments name the teacher's endpoint.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import json
import logging
import shlex
import sys
from pathlib import Path

logger = logging.getLogger(__name__)
HANDOFF_PATCH = "/tmp/legoflow-handoff.patch"
_PROBE = importlib.util.spec_from_file_location("probe_agent", Path(__file__).with_name("probe_agent.py"))
assert _PROBE is not None and _PROBE.loader is not None
probe = importlib.util.module_from_spec(_PROBE)
sys.modules.setdefault(_PROBE.name, probe)
_PROBE.loader.exec_module(probe)                  # the student's harness, which the teacher continues in
_REPLAY = importlib.util.spec_from_file_location("replay_agent", Path(__file__).with_name("replay_agent.py"))
assert _REPLAY is not None and _REPLAY.loader is not None
replay = importlib.util.module_from_spec(_REPLAY)
sys.modules.setdefault(_REPLAY.name, replay)
_REPLAY.loader.exec_module(replay)                # the task's tests, run where Harbor's verifier runs them
_PROTOCOL = importlib.util.spec_from_file_location("replay_protocol", Path(__file__).with_name("replay_protocol.py"))
assert _PROTOCOL is not None and _PROTOCOL.loader is not None
protocol = importlib.util.module_from_spec(_PROTOCOL)
sys.modules.setdefault(_PROTOCOL.name, protocol)
_PROTOCOL.loader.exec_module(protocol)            # the tests run on a tree that is put back afterwards
GRADER_FILES = ("/tests", "/logs/verifier/replay-prefix.txt", "/logs/verifier/reward.txt", "/logs/verifier/reward.json")


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def trials_of(mapping: object) -> dict:
    """The task-to-trial mapping a map file holds: either that mapping alone, or the record a map writer leaves,
    with the mapping under `tasks` and what it left out beside it."""
    if isinstance(mapping, dict) and isinstance(mapping.get("tasks"), dict) and "schema" in mapping:
        return {str(task): str(trial) for task, trial in mapping["tasks"].items()}
    if isinstance(mapping, dict):
        return {str(task): str(trial) for task, trial in mapping.items()}
    raise ValueError("the map is a task-to-trial mapping, or a record holding one under `tasks`")


def read_map(path: str) -> dict:
    """A map file as a task-to-trial mapping."""
    return trials_of(json.loads(Path(path).read_text(encoding="utf-8")))


class HandoffAgent(probe.ProbeAgent):
    """Harbor agent a teacher runs as to continue a student's work from its snapshot."""

    @staticmethod
    def name() -> str:
        return "handoff"

    def __init__(self, logs_dir: Path, model_name: str | None = None, handoff_map: str | None = None,
                 handoff_max_calls: int = 8, **kwargs):
        super().__init__(logs_dir=logs_dir, model_name=model_name, probe_max_calls=handoff_max_calls, **kwargs)
        self._actor, self._record_name = "teacher", Path("handoff.json")
        if not handoff_map:
            raise ValueError("handoff_map: the JSON file that gives each task the trial of the student's probe")
        self._map_path, self._map_error, self._trials = handoff_map, None, {}
        try:
            self._trials = trials_of(json.loads(Path(handoff_map).read_text(encoding="utf-8")))
        except (OSError, ValueError) as failure:
            self._map_error = f"{type(failure).__name__}: the map {handoff_map} cannot be read: {failure}"

    def _snapshot_of(self, task: str) -> Path | None:
        """The trial of the student's probe for a task, or None for a fresh start."""
        if self._map_error:
            raise RuntimeError(self._map_error)
        if task not in self._trials:                 # a task the map does not name: a fresh start by the teacher
            return None
        trial = Path(str(self._trials[task]))        # a path in the map may be relative to the map
        if not trial.is_absolute():
            trial = Path(self._map_path).resolve().parent / trial
        return trial

    @staticmethod
    def _kept_snapshot(trial: Path) -> bool:
        """Whether the student's probe of a trial made a real edit and kept it. A trial whose record cannot be read
        kept none."""
        try:
            return bool(json.loads((trial / "agent" / "probe.json").read_text(encoding="utf-8")).get("snapshot"))
        except (OSError, ValueError, AttributeError):
            return False

    async def _restore(self, environment, root: str, trial: Path, record: dict) -> tuple[list[dict], str, list[str]]:
        """Put the snapshot's change back and check the tree; return the public conversation it continues."""
        kept = trial / "agent" / "snapshot"
        probed = json.loads((trial / "agent" / "probe.json").read_text(encoding="utf-8"))
        if not probed.get("snapshot"):
            raise RuntimeError("the student's probe kept no snapshot: it made no real edit")
        history = json.loads((kept / "history.json").read_text(encoding="utf-8"))
        patch = kept / str(probed["snapshot"]["patch"])
        record["snapshot"] = {"trial": str(trial), "call": probed["snapshot"]["call"],
                              "patch_sha256": sha256_text(patch.read_text()), "history_sha256": sha256_text(json.dumps(history))}
        present = await probe.untracked(environment, root)            # what the image left here, as at the student's start
        await environment.upload_file(source_path=patch, target_path=HANDOFF_PATCH)
        shown = await environment.exec(command=f"git -C {shlex.quote(root)} apply --whitespace=nowarn {HANDOFF_PATCH}", user="root")
        if shown.return_code != 0:
            raise RuntimeError(f"the snapshot does not apply to the fresh tree: {(shown.stderr or '').strip()[:200]}")
        again = await probe.source_state(environment, root, "HEAD", present)
        if sha256_text(again["patch"]) != record["snapshot"]["patch_sha256"]:
            raise RuntimeError("the tree that came back is not the tree the snapshot left "
                               "(a change inside a git submodule is carried by no snapshot)")
        record["restored"] = True
        return history, patch.read_text(), present

    async def _score_prefix(self, environment, root: str, record: dict, patch: str, present: list[str]) -> None:
        """Run the task's tests on the restored tree, where Harbor's verifier runs them, in isolation: what the
        tests change or leave behind is undone, and the tree is checked to be the student's again afterwards."""
        config = json.loads((self.logs_dir.parent / "config.json").read_text(encoding="utf-8"))
        task_dir = Path(config["task"]["path"])
        if not (task_dir / "tests" / "test.sh").is_file():
            record["prefix_note"] = "the task has no tests to score the prefix with"
            return
        timeout_sec = replay.test_timeout(task_dir, float(config.get("timeout_multiplier") or 1))

        async def score(where) -> tuple[float | None, str | None]:
            reward, _, note = await replay.container.score(where, task_dir, "prefix", timeout_sec)
            return reward, note

        record["prefix_reward"], record["prefix_note"] = await protocol.isolated_score(environment, root, score, patch, present)
        # The tests and their output are the grader's: the teacher, which gets a shell in this container next, is
        # not shown them.
        await environment.exec(command="rm -rf " + " ".join(GRADER_FILES), user="root")
        record["tree_after_prefix"] = sha256_text((await probe.source_state(environment, root, "HEAD", present))["patch"]) \
            == record["snapshot"]["patch_sha256"]

    async def run(self, instruction: str, environment, context) -> None:
        """Continue the task from the student's snapshot, or start it fresh when the map does not name it."""
        record = self._record() | {"continued": False, "restored": False, "prefix_reward": None, "prefix_note": None,
                                   "teacher_boundary": None, "repair_credit": None, "snapshot_note": None}
        try:
            self._name_task(record)
            root = await self._repository(environment)
            base = (await probe.git(environment, root, "rev-parse", "HEAD"))[1].strip() or "HEAD"
            present = await probe.untracked(environment, root)
            patch = ""
            messages: list[dict] = [{"role": "system", "content": probe.SYSTEM}, {"role": "user", "content": instruction}]
            pending: list[dict] | None = messages
            trial = self._snapshot_of(record["task"]) if record["task"] else None
            if trial is not None and not self._kept_snapshot(trial):     # nothing to continue: the teacher starts it fresh
                record["snapshot_note"] = "the student's probe of this task kept no snapshot (it made no real edit): a fresh start"
                trial = None
            if trial is not None:
                messages, patch, present = await self._restore(environment, root, trial, record)
                pending = messages
                record["continued"] = True
                record["teacher_boundary"] = len(messages)        # the student's part ends here; it supervises nothing
                await self._score_prefix(environment, root, record, patch, present)
                if record.get("tree_after_prefix") is False:
                    raise RuntimeError("the prefix's tests left the tree changed, so it is not the student's any more")
                if record["prefix_reward"] == 1.0:
                    record["repair_credit"] = 0                    # the repair was the student's already: no teacher call
                    pending = None
            else:
                patch = (await probe.source_state(environment, root, base, present))["patch"]
            if pending is not None:
                await self._calls(environment, root, pending, record, stop_at_edit=False, snapshot=False,
                                  base=base, present=present, before=patch)
        except asyncio.CancelledError:
            record["error"] = "CancelledError: trial timed out"
            raise
        except Exception as failure:                  # the record is written in either case
            logger.warning("task %s cannot be continued: %s: %s", record["task"], type(failure).__name__, failure, exc_info=True)
            record["error"] = f"{type(failure).__name__}: {failure}"
        finally:
            try:
                self._write(environment, self._record_name, json.dumps(record, indent=1))
            except OSError as failure:
                logger.error("the record of task %s could not be written: %s", record["task"], failure)
        if record["error"] is not None:
            raise RuntimeError(record["error"])
