"""scripts/qualify_agent.py: the Harbor agent that qualifies a task on the host that will evaluate it.

A benchmark score means something on a host only for the tasks whose untouched base fails the task's own tests and
whose tree with the reference solution passes them. The agent runs the tests twice in the container Harbor starts
for the trial: on the untouched base, in isolation, and on the tree with the reference solution applied as Harbor's
own oracle applies it. These tests run it against a stand-in for the environment.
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

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("qualify_agent", ROOT / "scripts" / "qualify_agent.py")
assert spec is not None and spec.loader is not None
qualify = importlib.util.module_from_spec(spec)
sys.modules.setdefault(spec.name, qualify)
spec.loader.exec_module(qualify)


class LocalEnvironment:
    """Stands in for Harbor's environment on one temporary directory: `/app`, `/tests`, `/logs`, `/solution` and
    `/tmp` live under its root and a command has those paths mapped into it. `fail_on` makes a command that holds
    that text raise, as Harbor's environment does when a command runs out of time; `die_on` makes one fail outright."""

    def __init__(self, root: Path, fail_on: str | None = None, die_on: str | None = None) -> None:
        self.root = root
        self.fail_on, self.die_on = fail_on, die_on
        self.is_mounted = True
        self.commands: list[str] = []
        for name in ("app", "tests", "logs/verifier", "logs/agent", "solution", "tmp"):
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
        if command.strip() == "pwd":                  # it answers as the container would, in the container's own names
            return SimpleNamespace(return_code=0, stdout="/app\n", stderr="")
        command = PLACES.sub(lambda match: str(self.root / match.group(1)), command)   # the container's places, not a tail
        proc = await asyncio.create_subprocess_shell(     # a command starts where the image's does: never outside the box
            command, cwd=self._local(cwd) if cwd else self._local("/app"),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout_sec or 120)
        except TimeoutError:                       # what asyncio.wait_for raises when a command runs out of time
            proc.kill()
            await proc.wait()
            raise
        return SimpleNamespace(stdout=out.decode(errors="replace"), stderr=err.decode(errors="replace"),
                               return_code=proc.returncode)


PLACES = re.compile(r"(?<![\w./-])/(app|tests|logs|solution|tmp)(?=/|\s|$|['\"])")     # the container's places, not a path's tail
GIT = ["git", "-c", "user.name=qualify", "-c", "user.email=qualify@example.invalid", "-c", "commit.gpgsign=false"]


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
    for args in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "base"]):    # as Harbor does: a repository over the task's files
        subprocess.run([*GIT, "-C", str(box / "app"), *args], check=True, capture_output=True)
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


def test_a_task_from_a_repository_is_found_where_harbor_downloaded_it(monkeypatch, tmp_path: Path) -> None:
    """A benchmark's task is downloaded into Harbor's cache when its trial starts; the trial's configuration keeps
    the repository's relative path. The task is asked of Harbor's client, not looked up under that path."""
    import types

    asked: list = []

    class TaskConfig:
        def __init__(self, **fields: object) -> None:
            self.__dict__.update(fields)

        @classmethod
        def model_validate(cls, value: dict) -> "TaskConfig":
            return cls(**value)

        def get_task_id(self) -> str:
            return f"{self.git_url}#{self.git_commit_id}:{self.path}"

    class TaskClient:
        async def download_tasks(self, task_ids: list, overwrite: bool = False, output_dir=None):
            asked.append((task_ids, overwrite, output_dir))
            return SimpleNamespace(paths=[tmp_path / "cache" / "datasets" / "verified" / "x__y-1"])

    for name in ("harbor", "harbor.models", "harbor.models.trial", "harbor.models.trial.config", "harbor.tasks", "harbor.tasks.client"):
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    sys.modules["harbor.models.trial.config"].TaskConfig = TaskConfig       # type: ignore[attr-defined]
    sys.modules["harbor.tasks.client"].TaskClient = TaskClient               # type: ignore[attr-defined]
    config = {"task": {"path": "datasets/verified/x__y-1", "git_url": "https://example.invalid/datasets.git",
                       "git_commit_id": "86723674", "download_dir": None, "overwrite": False}}
    found = asyncio.run(qualify.task_directory(config))
    assert found == tmp_path / "cache" / "datasets" / "verified" / "x__y-1"
    assert asked == [(["https://example.invalid/datasets.git#86723674:datasets/verified/x__y-1"], False, None)]
    local = tmp_path / "pool" / "z__w-2"
    assert asyncio.run(qualify.task_directory({"task": {"path": str(local)}})) == local      # a local task: where it says


def test_what_the_base_run_of_the_tests_left_behind_is_undone_before_the_reference_is_scored(tmp_path: Path) -> None:
    """A test suite that leaves a marker behind would fail its own second run for nothing; the base is scored in
    isolation, so the reference tests start from the tree a trial would start from."""
    marks = ('#!/bin/bash\nif [ -f /app/.ran ]; then echo 0 > /logs/verifier/reward.txt; exit 0; fi\n'
             'echo built > /app/made-by-tests.txt && touch /app/.ran && echo changed >> /app/a.py\n'
             '[ "$(head -n 1 /app/a.py)" = "x = 3" ] && echo 1 > /logs/verifier/reward.txt || echo 0 > /logs/verifier/reward.txt\n')
    environment = LocalEnvironment(tmp_path / "box")
    record = run(environment, trial_of(tmp_path, FIXES, marks))
    assert (record["error"], record["base"]["reward"], record["reference"]["reward"]) == (None, 0.0, 1.0)   # sound, as it is
    assert environment.root.joinpath("app", "a.py").read_text().splitlines()[0] == "x = 3"   # the solution's, then its own tests'
