"""scripts/qualify_agent.py: the Harbor agent that qualifies a task on the host that will evaluate it.

A task can judge an agent on a host only if its untouched base fails the task's own tests and the tree with the
reference solution passes them. The agent runs the tests on both trees, in the container Harbor starts for the
trial, and writes `agent/qualification.json`. These tests run it against a stand-in for Harbor's environment on a
temporary directory: a sound task, a reference solution that does not pass, a solution script that fails, tests that
do not finish, a container that fails midway, and the task's name.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("qualify_agent", ROOT / "scripts" / "qualify_agent.py")
assert spec is not None and spec.loader is not None
qualify = importlib.util.module_from_spec(spec)
sys.modules.setdefault(spec.name, qualify)
spec.loader.exec_module(qualify)


class LocalEnvironment:
    """Stands in for Harbor's environment on one temporary directory: `/app`, `/tests`, `/logs` and `/solution`
    live under its root and a command has those paths mapped into it. `fail_on` makes a command that holds that
    text raise, as Harbor's environment does when a command runs out of time; `die_on` makes one fail outright."""

    def __init__(self, root: Path, fail_on: str | None = None, die_on: str | None = None) -> None:
        self.root = root
        self.fail_on, self.die_on = fail_on, die_on
        self.is_mounted = True
        self.commands: list[str] = []
        for name in ("app", "tests", "logs/verifier", "logs/agent", "solution"):
            (root / name).mkdir(parents=True)

    def _local(self, path: str) -> Path:
        return self.root / str(path).lstrip("/")

    async def is_dir(self, path: str, user: str | None = None) -> bool:
        return self._local(path).is_dir()

    async def upload_dir(self, source_dir: Path, target_dir: str) -> None:
        shutil.copytree(source_dir, self._local(target_dir), dirs_exist_ok=True)

    async def upload_file(self, source_path: Path, target_path: str) -> None:
        shutil.copy(source_path, self._local(target_path))

    async def exec(self, command: str, cwd: str | None = None, env: dict[str, str] | None = None,
                   timeout_sec: float | None = None, user: str | None = None) -> SimpleNamespace:
        self.commands.append(command)
        if self.die_on and self.die_on in command:
            raise RuntimeError("the container is gone")
        if self.fail_on and self.fail_on in command:
            raise RuntimeError(f"Command timed out after {timeout_sec} seconds")
        for name in ("app", "tests", "logs", "solution"):
            command = command.replace(f"/{name}/", f"{self.root / name}/").replace(f"/{name} ", f"{self.root / name} ")
        proc = await asyncio.create_subprocess_shell(
            command, cwd=self._local(cwd) if cwd else None,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout_sec or 120)
        except TimeoutError:                       # what asyncio.wait_for raises when a command runs out of time
            proc.kill()
            await proc.wait()
            raise
        return SimpleNamespace(stdout=out.decode(errors="replace"), stderr=err.decode(errors="replace"),
                               return_code=proc.returncode)


def trial_of(root: Path, solve: str, test: str | None = None, name: str = "a-task__AbC123",
             test_timeout: float = 600.0) -> Path:
    """A trial directory with Harbor's `config.json` naming its task. The task's test passes once the tree's a.py
    reads `x = 3`; `solve` is the reference solution's script, written with the container's paths."""
    task = root / name.rsplit("__", 1)[0]            # as Harbor lays a task out: its directory bears its name
    (task / "tests").mkdir(parents=True)
    (task / "solution").mkdir()
    (task / "task.toml").write_text(f"[verifier]\ntimeout_sec = {test_timeout}\n")
    box = root / "box"
    reward = box / "logs" / "verifier" / "reward.txt"
    source = box / "app" / "a.py"
    source.write_text("x = 1\n")
    (task / "tests" / "test.sh").write_text(
        test.replace("/logs/", f"{box / 'logs'}/").replace("/app/", f"{box / 'app'}/") if test else
        f'#!/bin/bash\n[ "$(cat {source})" = "x = 3" ] && echo 1 > {reward} || echo 0 > {reward}\n')
    (task / "solution" / "solve.sh").write_text(solve.replace("/app/", f"{box / 'app'}/"))
    trial = root / "jobs" / name
    (trial / "agent").mkdir(parents=True)
    (trial / "config.json").write_text(json.dumps({"task": {"path": str(task)}, "timeout_multiplier": 1.0}))
    return trial


FIXES = "#!/bin/bash\necho 'x = 3' > /app/a.py\n"
LEAVES_IT_WRONG = "#!/bin/bash\necho 'x = 2' > /app/a.py\n"


def run(environment: LocalEnvironment, trial: Path) -> dict:
    """Qualify the trial's task with an agent made without Harbor's constructor, which this host does not have."""
    made = object.__new__(qualify.QualifyAgent)
    made.logs_dir = trial / "agent"
    asyncio.run(made.run("Do the task.", environment, None))
    return json.loads((trial / "agent" / "qualification.json").read_text())


def test_a_sound_task_fails_on_its_base_and_passes_with_the_reference_solution(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("DOCKER_DEFAULT_PLATFORM", "linux/amd64")
    environment = LocalEnvironment(tmp_path / "box")
    record = run(environment, trial_of(tmp_path, FIXES))
    assert (record["task"], record["error"], record["solution_exit"]) == ("a-task", None, 0)
    assert (record["base"]["reward"], record["reference"]["reward"], record["platform"]) == (0.0, 1.0, "linux/amd64")
    assert (environment.root / "app" / "a.py").read_text() == "x = 3\n"        # the reference solution was applied
    assert any("chmod -R +x" in c and "/solution" in c for c in environment.commands)
    logs = sorted(path.name for path in (environment.root / "logs" / "verifier").glob("replay-*.txt"))
    assert logs == ["replay-base.txt", "replay-reference.txt"]                 # each tree's output is kept apart


def test_a_reference_solution_that_does_not_pass_is_recorded_as_such(tmp_path: Path) -> None:
    record = run(LocalEnvironment(tmp_path / "box"), trial_of(tmp_path, LEAVES_IT_WRONG))
    assert (record["base"]["reward"], record["reference"]["reward"]) == (0.0, 0.0)


def test_a_solution_script_that_fails_leaves_the_reference_unscored(tmp_path: Path) -> None:
    record = run(LocalEnvironment(tmp_path / "box"), trial_of(tmp_path, "#!/bin/bash\necho broken >&2\nexit 3\n"))
    assert (record["solution_exit"], record["reference"], record["error"]) == (3, None, None)


def test_tests_that_do_not_finish_score_nothing_and_the_record_is_still_written(tmp_path: Path) -> None:
    hanging = "#!/bin/bash\nsleep 20\n"
    record = run(LocalEnvironment(tmp_path / "box"), trial_of(tmp_path, FIXES, hanging, test_timeout=1.0))
    assert (record["base"]["reward"], record["base"]["note"]) == (None, "the tests did not finish")
    raising = LocalEnvironment(tmp_path / "raising" / "box", fail_on="test.sh")   # Harbor raises when a command runs out of time
    record = run(raising, trial_of(tmp_path / "raising", FIXES, hanging))
    assert (record["base"]["reward"], record["reference"]["reward"], record["error"]) == (None, None, None)   # and it goes on


def test_the_record_is_written_when_the_container_fails_midway(tmp_path: Path) -> None:
    dying = LocalEnvironment(tmp_path / "box", die_on="solve.sh")
    record = run(dying, trial_of(tmp_path, FIXES))
    assert (record["base"]["reward"], record["solution_exit"]) == (0.0, None)
    assert "RuntimeError" in record["error"]


def test_the_task_is_named_from_the_trial_directory_and_an_untouched_base_that_passes_is_seen(tmp_path: Path) -> None:
    passes_for_nothing = '#!/bin/bash\necho 1 > /logs/verifier/reward.txt\n'
    record = run(LocalEnvironment(tmp_path / "box"), trial_of(tmp_path, FIXES, passes_for_nothing, name="b-task__Zx9QwE"))
    assert (record["task"], record["base"]["reward"], record["reference"]["reward"]) == ("b-task", 1.0, 1.0)
