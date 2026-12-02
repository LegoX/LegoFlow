#!/usr/bin/env python3
"""The Harbor agent that qualifies a task on the host that will evaluate it.

    PYTHONPATH=scripts harbor run --dataset <name>@<version> --registry-path <registry.json> \\
        --agent-import-path qualify_agent:QualifyAgent --disable-verification --jobs-dir <jobs> --job-name <run>

A benchmark score means something on a host only for the tasks whose untouched base fails the task's own tests and
whose tree with the reference solution passes them. On a task whose reference solution fails, no agent can pass, and
its "failure" says nothing about the agent. This agent runs the task's tests twice in the container Harbor starts
for the trial, where Harbor's verifier runs them: on the untouched base, then on the tree with the reference
solution applied as Harbor's own oracle agent applies it. No model is called.

The trial written holds `agent/qualification.json`: the task, the reward the tests gave each tree (None when they
wrote none or did not finish), whether the solution script ran, the image platform the trial ran under, and `error`
when something failed. A trial that cannot be run leaves the record too, not an empty directory.
`blocks/evaluator/scripts/qualify_tasks.py` launches it and reads what it wrote.

Where this differs from Harbor's own oracle agent, whose step it mirrors: the solution script runs as root (the
oracle runs it as the image's default user, the same thing for an image that sets none) and with a budget of
3,600 s where the oracle's has none. It gets `DEBIAN_FRONTEND=noninteractive` as the oracle's does. shortcut: a
task's `[solution.env]` variables are not passed, because no task on this host sets any; pass them as the oracle
does, through `resolve_env_vars`, when one does. The reference tests run on a tree the base run has built once
already, which can only make a task look worse than it is.
"""
from __future__ import annotations

import importlib.util
import json
import logging
import os
import shlex
import sys
from pathlib import Path

try:
    from harbor.agents.base import BaseAgent
    from harbor.environments.base import BaseEnvironment
    from harbor.models.agent.context import AgentContext
except ImportError:                                  # a host that only reads records back has no Harbor
    BaseAgent = object

logger = logging.getLogger(__name__)

_SPEC = importlib.util.spec_from_file_location("replay_agent", Path(__file__).resolve().parent / "replay_agent.py")
assert _SPEC is not None and _SPEC.loader is not None
replay = importlib.util.module_from_spec(_SPEC)
sys.modules.setdefault(_SPEC.name, replay)
_SPEC.loader.exec_module(replay)
container = replay.container                    # the replay's way of running a task's tests where the verifier does
SOLUTION_DIR = "/solution"                      # where Harbor's oracle agent puts a task's solution
ORACLE_LOG = "/logs/agent/oracle.txt"
SOLUTION_TIMEOUT_SEC = 3600                     # the oracle's script has no budget; an hour is generous for a patch


def solution_of(task_dir: Path) -> tuple[Path, Path]:
    """The task's solution directory and its script, as Harbor's own oracle agent finds them; Harbor's defaults
    where Harbor is not importable."""
    try:
        from harbor.models.task.task import Task
    except ImportError:
        return task_dir / "solution", task_dir / "solution" / "solve.sh"
    paths = Task(task_dir).paths
    return Path(paths.solution_dir), Path(paths.solve_path)


class QualifyAgent(BaseAgent):                  # type: ignore[misc,valid-type]
    """Harbor agent that runs a task's own tests on its base and on its reference-fixed tree."""

    @staticmethod
    def name() -> str:
        return "qualify"

    def version(self) -> str:
        return "1.0.0"

    async def setup(self, environment: BaseEnvironment) -> None:
        return None

    async def run(self, instruction: str, environment: BaseEnvironment, context: AgentContext) -> None:
        """Qualify the task and write the record, whatever went wrong."""
        directory = self.logs_dir.parent
        record: dict = {"task": directory.name.rsplit("__", 1)[0], "base": None, "solution_exit": None,
                        "reference": None, "error": None, "platform": os.environ.get("DOCKER_DEFAULT_PLATFORM")}
        try:
            config = json.loads((directory / "config.json").read_text())
            task_dir = Path(config["task"]["path"])
            record["task"] = task_dir.name
            timeout_sec = replay.test_timeout(task_dir, float(config.get("timeout_multiplier") or 1))
            reward, seconds, note = await container.score(environment, task_dir, "base", timeout_sec)
            record["base"] = {"reward": reward, "seconds": seconds, "note": note}
            solution_dir, solve_script = solution_of(task_dir)
            await environment.upload_dir(source_dir=solution_dir, target_dir=SOLUTION_DIR)
            await environment.exec(command=f"chmod -R +x {SOLUTION_DIR}/", user="root")
            script = shlex.quote(f"{SOLUTION_DIR}/{solve_script.relative_to(solution_dir).as_posix()}")
            shown = await environment.exec(command=f"{script} > {shlex.quote(ORACLE_LOG)} 2>&1", user="root",
                                           env={"DEBIAN_FRONTEND": "noninteractive"}, timeout_sec=SOLUTION_TIMEOUT_SEC)
            record["solution_exit"] = shown.return_code
            if shown.return_code == 0:
                reward, seconds, note = await container.score(environment, task_dir, "reference", timeout_sec)
                record["reference"] = {"reward": reward, "seconds": seconds, "note": note}
        except Exception as failure:        # the record is written in either case
            logger.warning("task %s cannot be qualified: %s: %s", record["task"], type(failure).__name__, failure, exc_info=True)
            record["error"] = f"{type(failure).__name__}: {failure}"
        try:
            path = self.logs_dir / "qualification.json"
            if environment.is_mounted:
                path.touch()
            path.write_text(json.dumps(record, indent=1), encoding="utf-8")
        except OSError as failure:
            logger.error("the record of task %s could not be written: %s", record["task"], failure)
