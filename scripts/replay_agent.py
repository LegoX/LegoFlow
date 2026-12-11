#!/usr/bin/env python3
"""The Harbor agent that replays a finished trial of its task and scores each state with the task's own tests.

What a replay does in the container is in `replay_container.py`; what it does with each of a trial's calls is
in `replay_progress.py` and `replay_shell.py`.

    PYTHONPATH=scripts harbor run --path <task links> --agent-import-path replay_agent:ReplayAgent \
        --disable-verification --jobs-dir <jobs> --job-name <run> --ak replay_map=<map.json>

`replay_map` names a JSON file that gives each task, by the name of its directory, the trial to replay (a
path in it may be relative to the map). `menu` (a number, 0 without it) has a failed trial's last edits scored
undone, one at a time, on its final tree. No model is called, and the container gets nothing of the trial but
its changes. The trial the replay writes holds `agent/replay.json`: its points, its `menu`, `patch_match` and,
when something failed, `error`; a trial that cannot be replayed leaves the record too, not an empty directory.
"""
from __future__ import annotations

import importlib.util
import json
import logging
import sys
import tomllib
from pathlib import Path

try:
    from harbor.agents.base import BaseAgent
    from harbor.environments.base import BaseEnvironment
    from harbor.models.agent.context import AgentContext
except ImportError:                                  # a host that only reads replays back has no Harbor
    BaseAgent = object

logger = logging.getLogger(__name__)

_SPEC = importlib.util.spec_from_file_location(
    "replay_agent_container", Path(__file__).resolve().parent / "replay_container.py")
container = importlib.util.module_from_spec(_SPEC)
sys.modules.setdefault(_SPEC.name, container)
_SPEC.loader.exec_module(container)
progress = container.progress

def test_timeout(task_dir: Path, multiplier: float) -> int:
    """How long one scoring run may take: the task's own limit for its tests, times the trial's multiplier."""
    try:
        limit = tomllib.loads((task_dir / "task.toml").read_text()).get("verifier", {}).get("timeout_sec")
    except (OSError, tomllib.TOMLDecodeError, AttributeError):
        limit = None
    return int((limit if isinstance(limit, (int, float)) and limit > 0 else container.TEST_TIMEOUT) * multiplier)


class ReplayAgent(BaseAgent):                     # type: ignore[misc,valid-type]
    """Harbor agent that replays a finished trial of its task and writes `agent/replay.json`.

    `replay_map` names a JSON file that gives each task, by the name of its directory, the directory of the
    trial to replay. No model is called and the container gets nothing of the trial but its changes.
    """

    @staticmethod
    def name() -> str:
        return "replay"

    def __init__(self, logs_dir: Path, model_name: str | None = None, replay_map: str | None = None,
                 menu: int | str = 0, **kwargs):
        super().__init__(logs_dir=logs_dir, model_name=model_name, **kwargs)
        if not replay_map:
            raise ValueError("replay_map: the JSON file that gives each task the trial it replays")
        self._menu = int(menu)                        # how many of a failed trial's last edits to score undone
        self._map_path = replay_map
        self._map_error: str | None = None       # said in each trial's record, where it can be read
        try:
            self._trials: dict = json.loads(Path(replay_map).read_text())
        except (OSError, ValueError) as failure:
            self._trials, self._map_error = {}, f"{type(failure).__name__}: the map {replay_map} cannot be read: {failure}"

    def version(self) -> str:
        return "2.1.0"

    async def setup(self, environment: BaseEnvironment) -> None:
        return None

    def _trial_for(self, task: str) -> Path:
        named = self._trials.get(task)
        if named is None:
            raise ValueError(f"no trial to replay for task {task!r} in the map {self._map_path}, "
                             f"which gives {len(self._trials)} task(s)")
        trial = Path(named)                           # a path in the map may be relative to the map
        if not trial.is_absolute():
            trial = Path(self._map_path).resolve().parent / trial
        if not (trial / "agent").is_dir():
            raise FileNotFoundError(f"the trial to replay for task {task!r} is not at {trial}: no agent directory")
        return trial

    async def run(self, instruction: str, environment: BaseEnvironment, context: AgentContext) -> None:
        """Replay the task's trial and write the record, whatever went wrong: a trial that cannot be replayed
        leaves `points` and an `error`, not an empty directory."""
        task = self.logs_dir.parent.name.rsplit("__", 1)[0]      # a trial directory is named `<task>__<id>`
        trial = None
        result: dict = {"points": [], "patch_match": None, "error": self._map_error}
        if result["error"] is None:
            try:
                config = json.loads((self.logs_dir.parent / "config.json").read_text())
                task_dir = Path(config["task"]["path"])
                task, trial = task_dir.name, self._trial_for(task_dir.name)
                started = await environment.exec(command="pwd", user="root")
                start = (started.stdout or "").strip() if started.return_code == 0 and (started.stdout or "").strip() else container.START_DIRECTORY
                recorded_file = trial / "artifacts" / "predict_patch.diff"
                calls = progress.calls_with_tokens(trial)
                result = await container.replay(environment, progress.file_operations(calls), task_dir, start=start,
                                      timeout_sec=test_timeout(task_dir, float(config.get("timeout_multiplier") or 1)),
                                      recorded=recorded_file.read_text(errors="replace") if recorded_file.is_file() else None,
                                      menu=self._menu)
            except Exception as failure:        # the record is written in either case
                logger.warning("task %s cannot be replayed: %s: %s", task, type(failure).__name__, failure, exc_info=True)
                result["error"] = f"{type(failure).__name__}: {failure}"
        try:
            path = self.logs_dir / "replay.json"
            if environment.is_mounted:
                path.touch()
            path.write_text(json.dumps({"task": task, "trial": str(trial), **result}, indent=1), encoding="utf-8")
        except OSError as failure:
            logger.error("the record of task %s could not be written: %s", task, failure)
