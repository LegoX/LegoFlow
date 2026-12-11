"""scripts/replay_container.py (the mechanics of a replay in a container) and scripts/replay_agent.py (the
Harbor agent): replaying a finished trial of its task and scoring each state.

A trial gives one outcome after a long rollout. The agent applies the trial's changes to the work, one by one,
in a fresh container of the task's image, and runs the task's own tests after each one. These tests run it
against a stand-in for Harbor's environment on a temporary directory, so that what it does in a container is
tried here: keeping and restoring each state, running a shell command from the right directory, a test run that
does not finish, files under an ignored path, the comparison with the agent's recorded patch, and a failure
of the container midway.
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
spec = importlib.util.spec_from_file_location("replay_agent", ROOT / "scripts" / "replay_agent.py")
agent = importlib.util.module_from_spec(spec)
sys.modules.setdefault(spec.name, agent)
spec.loader.exec_module(agent)
spec = importlib.util.spec_from_file_location("replay_container", ROOT / "scripts" / "replay_container.py")
container = importlib.util.module_from_spec(spec)
sys.modules.setdefault(spec.name, container)
spec.loader.exec_module(container)
_SETTLE = container.SETTLE_SECONDS          # a test that leaves a command in the background sets this to 0


class LocalEnvironment:
    """Stands in for Harbor's environment on one temporary directory.

    `/app`, `/tests` and `/logs` live under its root and a command has those paths mapped into it. It has the
    methods a replay uses and nothing else. `fail_on` makes a command that holds that text raise, as Harbor's
    environment does when a command runs out of time.
    """

    def __init__(self, root: Path, fail_on: str | None = None) -> None:
        self.root = root
        self.fail_on = fail_on
        self.is_mounted = True
        self.commands: list[str] = []
        for name in ("app", "tests", "logs/verifier", "logs/agent"):
            (root / name).mkdir(parents=True)

    def _local(self, path: str) -> Path:
        return self.root / str(path).lstrip("/")

    async def is_file(self, path, user=None):
        return self._local(path).is_file()

    async def is_dir(self, path, user=None):
        return self._local(path).is_dir()

    async def upload_dir(self, source_dir, target_dir):
        shutil.copytree(source_dir, self._local(target_dir), dirs_exist_ok=True)

    async def download_file(self, source_path, target_path):
        if not self._local(source_path).is_file():
            raise FileNotFoundError(source_path)
        shutil.copy(self._local(source_path), target_path)

    async def upload_file(self, source_path, target_path):
        if not self._local(target_path).parent.is_dir():      # as `docker cp`: a missing parent is an error
            raise FileNotFoundError(f"no directory for {target_path}")
        shutil.copy(source_path, self._local(target_path))

    async def exec(self, command, cwd=None, env=None, timeout_sec=None, user=None):
        self.commands.append(command)
        if command.strip() == "pwd":                  # the container's working directory, never the host's
            return SimpleNamespace(return_code=0, stdout="/app\n", stderr="")
        if self.fail_on and self.fail_on in command:
            raise RuntimeError(f"Command timed out after {timeout_sec} seconds")
        for name in ("app", "tests", "logs"):
            command = command.replace(f"/{name}/", f"{self.root / name}/").replace(f"/{name} ", f"{self.root / name} ")
        proc = await asyncio.create_subprocess_shell(
            command, cwd=self._local(cwd) if cwd else None,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout_sec or 120)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise
        return SimpleNamespace(stdout=out.decode(errors="replace"), stderr=err.decode(errors="replace"),
                               return_code=proc.returncode)


def mini_task(environment: LocalEnvironment, script: str | None = None, name: str = "task") -> Path:
    """A task whose test script says whether the tree is as wanted, writing its reward where the verifier does.

    The stand-in maps the paths of a command and not those inside a script, so the paths in a script are
    rewritten to the directory it will really run in. Without `script` the test passes once the tree's a.py
    reads `x = 3`.
    """
    task = environment.root / name
    (task / "tests").mkdir(parents=True)
    (task / "task.toml").write_text('[verifier]\ntimeout_sec = 600.0\n')
    reward = environment.root / "logs" / "verifier" / "reward.txt"
    source = environment.root / "app" / "a.py"
    if script:                                   # a script written with the container's paths, put into the stand-in's
        text = script.replace("/logs/", f"{environment.root / 'logs'}/").replace("/app/", f"{environment.root / 'app'}/")
    else:
        text = f'#!/bin/bash\n[ "$(cat {source})" = "x = 3" ] && echo 1 > {reward} || echo 0 > {reward}\n'
    (task / "tests" / "test.sh").write_text(text)
    return task


def write_trial(trial: Path, triples) -> Path:
    """A trial directory whose transcript holds one call per triple (id, name, input)."""
    lines = []
    for identifier, name, parameters in triples:
        lines.append({"type": "assistant", "message": {
            "id": f"msg_{identifier}", "usage": {"input_tokens": 10, "output_tokens": 5},
            "content": [{"type": "tool_use", "id": identifier, "name": name, "input": parameters}]}})
        lines.append({"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": identifier, "content": "ok"}]}})
    (trial / "agent").mkdir(parents=True)
    (trial / "agent" / "claude-code.txt").write_text("\n".join(json.dumps(e) for e in lines) + "\n")
    return trial


def plan(trial: Path) -> list[dict]:
    return container.progress.file_operations(container.progress.calls_with_tokens(trial))


def run(environment, trial, task, **options) -> dict:
    recorded = trial / "artifacts" / "predict_patch.diff"
    return asyncio.run(container.replay(environment, plan(trial), task, start="/app", settle=_SETTLE,
                                    recorded=recorded.read_text() if recorded.is_file() else None, **options))


EDIT_ONE = ("a", "Edit", {"file_path": "/app/a.py", "old_string": "x = 1", "new_string": "x = 2"})
EDIT_TWO = ("b", "Edit", {"file_path": "/app/a.py", "old_string": "x = 2", "new_string": "x = 3"})
RECORDED = """diff --git a/a.py b/a.py
index 1111111..2222222 100644
--- a/a.py
+++ b/a.py
@@ -1 +1 @@
-x = 1
+x = 3
"""


def test_replay_applies_the_agents_edits_and_scores_each_one(tmp_path):
    environment = LocalEnvironment(tmp_path / "box")
    (environment.root / "app" / "a.py").write_text("x = 1\n")
    trial = write_trial(tmp_path / "trial", [EDIT_ONE, EDIT_TWO])
    result = run(environment, trial, mini_task(environment))
    points = result["points"]
    assert [(p["index"], p["applied"], p["reward"]) for p in points] == [(0, True, 0.0), (1, True, 1.0)]
    assert [(p["prompt_tokens"], p["output_tokens"]) for p in points] == [(10, 5), (20, 10)]
    assert (result["error"], result["patch_match"]) == (None, None)        # no recorded patch to compare with
    assert (environment.root / "app" / "a.py").read_text() == "x = 3\n"      # scoring left the agent's tree as it was


def test_the_replay_says_whether_its_last_state_is_the_agents_recorded_patch(tmp_path):
    for recorded, expected in ((RECORDED, True), (RECORDED.replace("+x = 3", "+x = 9"), False)):
        environment = LocalEnvironment(tmp_path / f"box-{expected}")
        (environment.root / "app" / "a.py").write_text("x = 1\n")
        trial = write_trial(tmp_path / f"trial-{expected}", [EDIT_ONE, EDIT_TWO])
        (trial / "artifacts").mkdir()
        (trial / "artifacts" / "predict_patch.diff").write_text(recorded)
        assert run(environment, trial, mini_task(environment))["patch_match"] is expected


def test_replay_stops_at_a_change_it_cannot_reproduce(tmp_path):
    environment = LocalEnvironment(tmp_path / "box")
    (environment.root / "app" / "a.py").write_text("x = 1\n")
    trial = write_trial(tmp_path / "trial", [EDIT_ONE,
                                             ("n", "NotebookEdit", {"notebook_path": "/app/n.ipynb"})])
    points = run(environment, trial, mini_task(environment))["points"]
    assert [(p["kind"], p["applied"], p["reward"]) for p in points] == [("edit", True, 0.0), ("barrier", False, None)]

    environment = LocalEnvironment(tmp_path / "box-shell")
    (environment.root / "app" / "a.py").write_text("x = 1\n")
    trial = write_trial(tmp_path / "trial-shell", [("c", "Bash", {"command": "cp /app/missing.txt /app/other.txt"})])
    points = run(environment, trial, mini_task(environment))["points"]
    assert [(p["kind"], p["applied"], p["reward"]) for p in points] == [("shell", True, 0.0)]
    # it copied nothing, so the work is still the agent's and the replay goes on
    assert "changed nothing" in points[0]["note"]


def mark_failed(trial: Path, identifier: str, code: int) -> None:
    """Make the result of one call in a trial's transcript the one the scaffold gives a command that failed."""
    lines = (trial / "agent" / "claude-code.txt").read_text().splitlines()
    for number, line in enumerate(lines):
        result = json.loads(line)
        block = ((result.get("message") or {}).get("content") or [{}])[0]
        if block.get("tool_use_id") == identifier:
            block.update({"is_error": True, "content": f"Exit code {code}\nfailed"})
            lines[number] = json.dumps(result)
    (trial / "agent" / "claude-code.txt").write_text("\n".join(lines) + "\n")


def test_a_command_that_failed_for_the_agent_is_allowed_to_fail_again(tmp_path):
    """Agents run commands that fail; one that failed for the agent leaves the replay on the agent's states."""
    environment = LocalEnvironment(tmp_path / "box")
    (environment.root / "app" / "a.py").write_text("x = 1\n")
    trial = write_trial(tmp_path / "trial", [EDIT_ONE,
                                             ("c", "Bash", {"command": "cp /app/missing.txt /app/other.txt"}), EDIT_TWO])
    mark_failed(trial, "c", 1)
    points = run(environment, trial, mini_task(environment))["points"]
    assert [(p["kind"], p["applied"], p["reward"]) for p in points] == [("edit", True, 0.0), ("shell", True, 0.0), ("edit", True, 1.0)]
    assert "as it did for the agent" in points[1]["note"]


def test_a_command_that_fails_in_the_replay_and_changes_nothing_does_not_end_it(tmp_path):
    """A reader of build output the replay skipped fails here and succeeded for the agent; the work is as it was."""
    environment = LocalEnvironment(tmp_path / "box")
    (environment.root / "app" / "a.py").write_text("x = 1\n")
    reading = "python3 -c 'import pathlib; print(pathlib.Path(\"build/x.json\").read_text())'"
    trial = write_trial(tmp_path / "trial", [EDIT_ONE, ("c", "Bash", {"command": reading}),
                                             ("d", "Bash", {"command": "cd build && python3 -c 'import json'"}), EDIT_TWO])
    points = run(environment, trial, mini_task(environment))["points"]
    assert [p["applied"] for p in points] == [True, True, True, True]
    assert all("changed nothing" in p["note"] for p in points[1:3])
    assert (environment.root / "app" / "a.py").read_text() == "x = 3\n"


class Refusing(LocalEnvironment):
    """Answers a command that holds a text with an exit status, without running it."""

    def __init__(self, root: Path, refuse: str, code: int) -> None:
        super().__init__(root)
        self.refuse, self.code = refuse, code

    async def exec(self, command, cwd=None, env=None, timeout_sec=None, user=None):
        if self.refuse in command:
            return SimpleNamespace(return_code=self.code, stdout="", stderr="")
        return await super().exec(command, cwd=cwd, env=env, timeout_sec=timeout_sec, user=user)


def test_a_failing_command_that_may_change_what_git_cannot_see_ends_the_replay(tmp_path):
    environment = Refusing(tmp_path / "box", "pip install", 1)
    (environment.root / "app" / "a.py").write_text("x = 1\n")
    trial = write_trial(tmp_path / "trial", [EDIT_ONE, ("c", "Bash", {"command": "pip install requests"}), EDIT_TWO])
    points = run(environment, trial, mini_task(environment))["points"]
    assert [p["applied"] for p in points] == [True, False]
    assert "exited with 1 in the replay and with 0 for the agent" in points[1]["note"]


def test_a_failing_command_that_changes_the_work_ends_the_replay(tmp_path):
    environment = LocalEnvironment(tmp_path / "box")
    (environment.root / "app" / "a.py").write_text("x = 1\n")
    trial = write_trial(tmp_path / "trial", [EDIT_ONE, ("c", "Bash", {"command": "cp a.py c.py && false"}), EDIT_TWO])
    points = run(environment, trial, mini_task(environment))["points"]
    assert [p["applied"] for p in points] == [True, False]
    assert "changed nothing" not in points[1]["note"] and (environment.root / "app" / "a.py").read_text() == "x = 2\n"


def test_a_command_that_ends_otherwise_than_it_did_for_the_agent_stops_the_replay(tmp_path):
    """A command that succeeded only when run again changes the work to something the agent never had."""
    environment = LocalEnvironment(tmp_path / "box")
    (environment.root / "app" / "a.py").write_text("x = 1\n")
    trial = write_trial(tmp_path / "trial", [EDIT_ONE, ("c", "Bash", {"command": "cp a.py b.py"})])
    mark_failed(trial, "c", 1)
    points = run(environment, trial, mini_task(environment))["points"]
    assert [(p["applied"], p["note"]) for p in points] == [(True, "edit"), (False, "the command exited with 0 in the replay and with 1 for the agent")]


def test_a_shell_command_left_in_the_background_is_left_running_and_the_replay_goes_on(tmp_path, monkeypatch):
    monkeypatch.setattr(sys.modules[__name__], "_SETTLE", 0)
    environment = LocalEnvironment(tmp_path / "box")
    (environment.root / "app" / "a.py").write_text("x = 1\n")
    trial = write_trial(tmp_path / "trial", [("a", "Bash", {"command": "cp a.py b.py &"}), EDIT_ONE, EDIT_TWO])
    points = run(environment, trial, mini_task(environment))["points"]
    assert [p["applied"] for p in points] == [True, True, True]
    assert (environment.root / "app" / "b.py").read_text() == "x = 1\n"


def test_the_tests_may_write_their_reward_as_json(tmp_path):
    environment = LocalEnvironment(tmp_path / "box")
    (environment.root / "app" / "a.py").write_text("x = 1\n")
    trial = write_trial(tmp_path / "trial", [EDIT_ONE, EDIT_TWO])
    points = run(environment, trial, mini_task(environment, '#!/bin/bash\necho \'{"reward": 1.0}\' > /logs/verifier/reward.json\n'))["points"]
    assert [p["reward"] for p in points] == [1.0, 1.0]


def test_every_shell_command_runs_from_where_the_agent_started_and_a_cd_reaches_only_its_own_command(tmp_path):
    environment = LocalEnvironment(tmp_path / "box")
    (environment.root / "app" / "sub").mkdir()
    (environment.root / "app" / "a.py").write_text("x = 1\n")
    trial = write_trial(tmp_path / "trial", [
        ("a", "Bash", {"command": "cd sub"}),                                   # reaches nothing after it
        ("b", "Bash", {"command": "cat > b.py <<'EOF'\nx = 3\nEOF"}),
        ("c", "Bash", {"command": "cd sub && cat > a.py <<'EOF'\nx = 3\nEOF"})])
    points = run(environment, trial, mini_task(
        environment, '#!/bin/bash\n[ "$(cat /app/sub/a.py)" = "x = 3" ] && echo 1 > /logs/verifier/reward.txt '
                     '|| echo 0 > /logs/verifier/reward.txt\n'))["points"]
    assert [(p["applied"], p["reward"]) for p in points] == [(True, 0.0), (True, 1.0)]
    assert (environment.root / "app" / "b.py").read_text() == "x = 3\n"
    assert (environment.root / "app" / "sub" / "a.py").read_text() == "x = 3\n"


def test_a_test_run_that_does_not_finish_scores_nothing_and_the_replay_goes_on(tmp_path):
    environment = LocalEnvironment(tmp_path / "box")
    (environment.root / "app" / "a.py").write_text("x = 1\n")
    trial = write_trial(tmp_path / "trial", [EDIT_ONE, EDIT_TWO])
    result = run(environment, trial, mini_task(environment, "#!/bin/bash\nsleep 20\n"), timeout_sec=1)
    assert [(p["applied"], p["reward"]) for p in result["points"]] == [(True, None), (True, None)]
    assert all("did not finish" in p["note"] for p in result["points"])
    assert (environment.root / "app" / "a.py").read_text() == "x = 3\n"

    raising = LocalEnvironment(tmp_path / "box-raising", fail_on="test.sh")   # Harbor raises when a command runs out of time
    (raising.root / "app" / "a.py").write_text("x = 1\n")
    result = run(raising, trial, mini_task(raising))
    assert [(p["applied"], p["reward"]) for p in result["points"]] == [(True, None), (True, None)]


def test_a_json_reward_left_by_an_earlier_state_is_not_read_again(tmp_path):
    environment = LocalEnvironment(tmp_path / "box")
    (environment.root / "app" / "a.py").write_text("x = 1\n")
    trial = write_trial(tmp_path / "trial", [EDIT_ONE, EDIT_TWO])
    script = ('#!/bin/bash\n[ -f /logs/verifier/stopped ] && exit 1\necho \'{"reward": 1.0}\' > /logs/verifier/reward.json; '
              'touch /logs/verifier/stopped\n')
    points = run(environment, trial, mini_task(environment, script))["points"]
    assert [p["reward"] for p in points] == [1.0, None]              # the second run died before writing


def test_a_command_left_in_the_background_is_run_whatever_it_ends_with(tmp_path, monkeypatch):
    """A trailing comment would swallow the closing parenthesis on the same line; so would a here-document."""
    monkeypatch.setattr(sys.modules[__name__], "_SETTLE", 0)
    for ending in (" # done", " <<'EOF'\nx\nEOF"):
        environment = LocalEnvironment(tmp_path / f"box{len(ending)}")
        (environment.root / "app" / "a.py").write_text("x = 1\n")
        trial = write_trial(tmp_path / f"trial{len(ending)}", [("a", "Bash", {"command": "cp a.py b.py &" + ending})])
        points = run(environment, trial, mini_task(environment))["points"]
        assert [p["applied"] for p in points] == [True]
        assert (environment.root / "app" / "b.py").read_text() == "x = 1\n"


def test_what_the_tests_add_to_the_tree_does_not_reach_the_next_state(tmp_path):
    environment = LocalEnvironment(tmp_path / "box")
    (environment.root / "app" / "sub").mkdir()                    # an empty directory of the image must stay
    (environment.root / "app" / "a.py").write_text("x = 1\n")
    trial = write_trial(tmp_path / "trial", [EDIT_ONE, EDIT_TWO])
    (trial / "artifacts").mkdir()
    (trial / "artifacts" / "predict_patch.diff").write_text(RECORDED)
    script = ('#!/bin/bash\nmkdir -p /app/test_artifacts && echo junk > /app/test_artifacts/x.txt\n'
              '[ "$(cat /app/a.py)" = "x = 3" ] && echo 1 > /logs/verifier/reward.txt || echo 0 > /logs/verifier/reward.txt\n')
    result = run(environment, trial, mini_task(environment, script))
    assert result["patch_match"] is True and not (environment.root / "app" / "test_artifacts").exists()
    assert (environment.root / "app" / "sub").is_dir()


def test_without_a_baseline_to_diff_against_the_last_state_is_not_called_a_mismatch():
    """With no baseline the replay's last state would be diffed against its own keeping commit: always equal.
    Nothing is asked of the container."""

    class Nowhere:
        async def exec(self, *args, **kwargs):
            raise AssertionError("a tree cannot be read without a baseline to compare it with")

    assert asyncio.run(container.compare_patch(Nowhere(), "/app", None, RECORDED)) is None


def test_the_points_survive_a_failure_of_the_final_comparison(tmp_path):
    environment = LocalEnvironment(tmp_path / "box", fail_on="git diff --cached")
    (environment.root / "app" / "a.py").write_text("x = 1\n")
    trial = write_trial(tmp_path / "trial", [EDIT_ONE, EDIT_TWO])
    (trial / "artifacts").mkdir()
    (trial / "artifacts" / "predict_patch.diff").write_text(RECORDED)
    result = run(environment, trial, mini_task(environment))
    assert [p["applied"] for p in result["points"]] == [True, True] and result["patch_match"] is None


def test_the_commands_of_a_replay_see_the_agents_work_uncommitted_as_the_agent_did(tmp_path):
    """An agent works with its changes uncommitted on top of the trial's baseline. A replay that left each
    state committed would change what `git diff`, `git log` and `git stash` tell its commands."""
    environment = LocalEnvironment(tmp_path / "box")
    (environment.root / "app" / "a.py").write_text("x = 1\n")
    trial = write_trial(tmp_path / "trial", [EDIT_ONE,
                                             ("c", "Bash", {"command": "git diff --quiet && exit 3; git log --oneline | wc -l | grep -qx 1; "
                                                                      "git stash -q && git stash pop -q"}),
                                             EDIT_TWO])
    (trial / "artifacts").mkdir()
    (trial / "artifacts" / "predict_patch.diff").write_text(RECORDED)
    result = run(environment, trial, mini_task(environment))
    assert [p["applied"] for p in result["points"]] == [True, True, True] and result["patch_match"] is True
    assert (environment.root / "app" / "a.py").read_text() == "x = 3\n"


def test_the_tests_cannot_leave_the_agents_files_changed_even_under_an_ignored_path(tmp_path):
    environment = LocalEnvironment(tmp_path / "box")
    (environment.root / "app" / ".gitignore").write_text("gen/\n")
    kept = environment.root / "app" / "gen" / "x.txt"
    trial = write_trial(tmp_path / "trial", [("a", "Write", {"file_path": "/app/gen/x.txt", "content": "right\n"})])
    points = run(environment, trial, mini_task(
        environment, '#!/bin/bash\n[ "$(cat /app/gen/x.txt)" = "right" ] && echo 1 > /logs/verifier/reward.txt '
                     '|| echo 0 > /logs/verifier/reward.txt\necho clobbered > /app/gen/x.txt\n'))["points"]
    assert [(p["applied"], p["reward"]) for p in points] == [(True, 1.0)]
    assert kept.read_text() == "right\n"                                   # put back after the tests ran


def test_a_kept_file_whose_directory_the_tests_took_away_is_put_back_with_its_directory(tmp_path):
    """A file ignored by its name sits in a directory git does not track; a clean removes that directory."""
    environment = LocalEnvironment(tmp_path / "box")
    (environment.root / "app" / ".gitignore").write_text("*.log\n")
    trial = write_trial(tmp_path / "trial", [("a", "Write", {"file_path": "/app/out/x.log", "content": "right\n"})])
    points = run(environment, trial, mini_task(
        environment, '#!/bin/bash\n[ "$(cat /app/out/x.log)" = "right" ] && echo 1 > /logs/verifier/reward.txt '
                     '|| echo 0 > /logs/verifier/reward.txt\necho clobbered > /app/out/x.log\n'))["points"]
    assert [p["reward"] for p in points] == [1.0]
    assert (environment.root / "app" / "out" / "x.log").read_text() == "right\n"


def test_the_task_is_named_from_the_trial_directory_up_to_its_last_marker(tmp_path):
    """A trial directory is `<owner>__<repo>-<n>__<id>`: the task's own name holds a double underscore."""
    environment = LocalEnvironment(tmp_path / "box")
    task = mini_task(environment, name="apache__maven-11400")
    logs = environment.root / "logs" / "apache__maven-11400__zbpnurq" / "agent"
    logs.mkdir(parents=True)
    made = make_agent({"apache__maven-11400": "/nowhere"}, logs, task)
    (logs.parent / "config.json").unlink()                 # so that only the directory's name tells the task
    asyncio.run(made.run("unused", environment, None))
    assert json.loads((environment.root / "logs" / "apache__maven-11400__zbpnurq" / "agent" / "replay.json").read_text())["task"] == "apache__maven-11400"


def test_a_failed_trials_menu_scores_its_last_edits_undone_one_at_a_time(tmp_path):
    """A failed trial may hold a passing change in its own history. Undoing the last edit only returns to the
    state before it, which the replay scored; undoing an earlier one while a later one stays gives a state the
    trial never reached: here the second edit was right and the first, still in the tree, is what fails."""
    environment = LocalEnvironment(tmp_path / "box")
    (environment.root / "app" / "a.py").write_text("x = 1\ny = 1\n")
    wrong = ("a", "Edit", {"file_path": "/app/a.py", "old_string": "y = 1", "new_string": "y = 9"})
    right = ("b", "Edit", {"file_path": "/app/a.py", "old_string": "x = 1", "new_string": "x = 2"})
    trial = write_trial(tmp_path / "trial", [wrong, right])
    task = mini_task(environment, '#!/bin/bash\n[ "$(cat /app/a.py | tr \'\\n\' \' \')" = "x = 2 y = 1 " ] '
                                       '&& echo 1 > /logs/verifier/reward.txt || echo 0 > /logs/verifier/reward.txt\n')
    result = run(environment, trial, task, menu=8)
    assert [p["reward"] for p in result["points"]] == [0.0, 0.0]                 # as the trial ended: a failure
    assert [(m["undo"], m["applied"], m["reward"]) for m in result["menu"]] == [(1, True, 0.0), (0, True, 1.0)]
    assert (environment.root / "app" / "a.py").read_text() == "x = 2\ny = 9\n"    # the final state is back
    assert result["error"] is None


def test_a_trial_that_passed_has_no_menu_and_an_overwritten_edit_cannot_be_undone(tmp_path):
    environment = LocalEnvironment(tmp_path / "box")
    (environment.root / "app" / "a.py").write_text("x = 1\n")
    trial = write_trial(tmp_path / "trial", [EDIT_ONE, EDIT_TWO])
    assert run(environment, trial, mini_task(environment), menu=8)["menu"] == []

    environment = LocalEnvironment(tmp_path / "box-menu")
    (environment.root / "app" / "a.py").write_text("x = 1\n")
    overwritten = ("b", "Edit", {"file_path": "/app/a.py", "old_string": "x = 2", "new_string": "x = 20\n"})
    later = ("c", "Edit", {"file_path": "/app/a.py", "old_string": "x = 20", "new_string": "x = 200\n"})
    trial = write_trial(tmp_path / "trial-menu", [EDIT_ONE, overwritten, later])
    result = run(environment, trial, mini_task(environment), menu=8)
    # `x = 2` is still the head of `x = 200`, so that one can be undone; `x = 20` followed by a new line cannot
    assert [(m["undo"], m["applied"], m["reward"]) for m in result["menu"]] == [(2, True, 0.0), (1, False, None), (0, True, 0.0)]


def test_an_edit_outside_the_first_repository_stops_the_replay(tmp_path):
    environment = LocalEnvironment(tmp_path / "box")
    (environment.root / "app" / "src").mkdir()
    (environment.root / "app" / "src" / "a.py").write_text("x = 1\n")
    (environment.root / "app" / "etc").mkdir()
    (environment.root / "app" / "etc" / "b.py").write_text("y = 1\n")
    trial = write_trial(tmp_path / "trial", [
        ("a", "Edit", {"file_path": "/app/src/a.py", "old_string": "x = 1", "new_string": "x = 2"}),
        ("b", "Edit", {"file_path": "/app/etc/b.py", "old_string": "y = 1", "new_string": "y = 2"})])
    points = run(environment, trial, mini_task(environment))["points"]
    assert [(p["applied"], p["note"]) for p in points] == [(True, "edit"), (False, "outside the repository")]


def make_agent(trials: dict, logs: Path, task_dir: Path) -> object:
    """A ReplayAgent made without Harbor's constructor, which this host does not have."""
    made = object.__new__(agent.ReplayAgent)
    made.logs_dir, made._trials, made._map_path, made._map_error, made._menu = logs, trials, "map.json", None, 0
    (logs.parent / "config.json").write_text(json.dumps({"task": {"path": str(task_dir)}, "timeout_multiplier": 5.0}))
    return made


def test_the_agent_keeps_the_points_it_had_when_the_container_fails_midway(tmp_path):
    environment = LocalEnvironment(tmp_path / "box", fail_on="git add -A")
    (environment.root / "app" / "a.py").write_text("x = 1\n")
    task = mini_task(environment)
    trial = write_trial(tmp_path / "trial", [EDIT_ONE, EDIT_TWO])
    made = make_agent({"task-x": str(trial)}, environment.root / "logs" / "agent", task.rename(task.with_name("task-x")))
    asyncio.run(made.run("unused", environment, None))
    written = json.loads((environment.root / "logs" / "agent" / "replay.json").read_text())
    assert written["task"] == "task-x" and written["error"] and written["points"] == []


def test_the_agent_names_the_task_that_has_no_trial_to_replay(tmp_path):
    environment = LocalEnvironment(tmp_path / "box")
    task = mini_task(environment)
    made = make_agent({}, environment.root / "logs" / "agent", task)
    asyncio.run(made.run("unused", environment, None))        # no trial to replay: said by name in the record
    written = json.loads((environment.root / "logs" / "agent" / "replay.json").read_text())
    assert task.name in written["error"] and "map.json" in written["error"] and written["points"] == []



def test_a_trial_directory_that_is_not_one_is_recorded_as_an_error(tmp_path):
    environment = LocalEnvironment(tmp_path / "box")
    empty = tmp_path / "nowhere"
    empty.mkdir()
    task = mini_task(environment)
    made = make_agent({task.name: str(empty)}, environment.root / "logs" / "agent", task)
    asyncio.run(made.run("unused", environment, None))
    written = json.loads((environment.root / "logs" / "agent" / "replay.json").read_text())
    assert written["points"] == [] and written["error"]


def test_the_map_may_name_a_trial_by_a_path_relative_to_the_map(tmp_path):
    environment = LocalEnvironment(tmp_path / "box")
    (environment.root / "app" / "a.py").write_text("x = 1\n")
    trial = write_trial(tmp_path / "trial", [EDIT_ONE])
    task = mini_task(environment)
    made = make_agent({task.name: trial.name}, environment.root / "logs" / "agent", task)
    (tmp_path / "map.json").write_text(json.dumps(made._trials))
    made._map_path = str(tmp_path / "map.json")
    asyncio.run(made.run("unused", environment, None))
    assert json.loads((environment.root / "logs" / "agent" / "replay.json").read_text())["error"] is None


def test_a_map_that_cannot_be_read_is_recorded_as_the_error(tmp_path):
    environment = LocalEnvironment(tmp_path / "box")
    task = mini_task(environment)
    made = make_agent({}, environment.root / "logs" / "agent", task)
    made._map_error = "ValueError: map.json is not JSON"
    asyncio.run(made.run("unused", environment, None))
    assert json.loads((environment.root / "logs" / "agent" / "replay.json").read_text())["error"] == "ValueError: map.json is not JSON"


def test_a_task_whose_tests_set_no_time_limit_gets_the_default():
    """Every task of the pool sets one; a task without it must still be scored, not end the replay."""
    assert agent.test_timeout(Path("nowhere"), 5.0) == 3000


def test_the_replay_starts_from_the_default_directory_when_the_container_tells_of_none(tmp_path):
    class Mute(LocalEnvironment):
        async def exec(self, command, cwd=None, env=None, timeout_sec=None, user=None):
            if command.strip() == "pwd":
                return SimpleNamespace(return_code=1, stdout="", stderr="")
            return await super().exec(command, cwd=cwd, env=env, timeout_sec=timeout_sec, user=user)

    environment = Mute(tmp_path / "box")
    (environment.root / "app" / "a.py").write_text("x = 1\n")
    trial = write_trial(tmp_path / "trial", [("c", "Bash", {"command": "cp a.py b.py"})])
    task = mini_task(environment, name="task-x")
    logs = environment.root / "logs" / "task-x__abc" / "agent"
    logs.mkdir(parents=True)
    made = make_agent({"task-x": str(trial)}, logs, task)
    asyncio.run(made.run("unused", environment, None))
    assert (environment.root / "app" / "b.py").read_text() == "x = 1\n"       # run from the default directory

