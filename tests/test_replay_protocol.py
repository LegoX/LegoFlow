"""scripts/replay_protocol.py: a sequence of actions replayed again, each changed state scored, and a certificate
that stops where the replay can no longer follow.

A lesson is cut out of what a rollout did, and a cut is only allowed where a replay shows the rest still works the
same. The protocol takes neutral events (a shell command, a file written), applies them again, scores every state
that changed with the task's own tests in a copy of the actor's tree (so nothing the tests leave behind is ever
seen by the next action), names the first state that passed, and stops with a reason at an event it cannot run.
Nothing after that point is certified. These tests run it against a stand-in for the container.
"""

from __future__ import annotations

import asyncio
import importlib.util
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
from test_probe_agent import GIT, Box, task_at  # noqa: E402  (the same stand-in the probe and handoff tests use)

spec = importlib.util.spec_from_file_location("replay_protocol", ROOT / "scripts" / "replay_protocol.py")
assert spec is not None and spec.loader is not None
protocol = importlib.util.module_from_spec(spec)
sys.modules.setdefault(spec.name, protocol)
spec.loader.exec_module(protocol)


def scorer_of(task: Path):
    """The task's own tests, as Harbor's verifier runs them."""
    async def score(environment) -> tuple[float | None, str | None]:
        reward, _, note = await protocol.tools.container.score(environment, task, "protocol", 60.0)
        return reward, note
    return score


def go(events: list[dict], box, score, freshen=None) -> dict:
    """Run the protocol's coroutine."""
    return asyncio.run(protocol.replay(events, box, str(box.root / "app"), score, freshen))


def events() -> list[dict]:
    return [{"kind": "write", "path": "a.py", "content": "x = 2\n"},          # fails
            {"kind": "write", "path": "a.py", "content": "x = 3\n"},          # passes
            {"kind": "write", "path": "a.py", "content": "x = 1\n"},          # fails again
            {"kind": "browser", "url": "https://example.invalid"}]            # not something a replay can do


def test_fail_pass_fail_is_certified_to_the_middle_and_nothing_beyond_the_barrier(tmp_path: Path) -> None:
    box = Box(tmp_path / "box")
    task = tmp_path / "tasks" / "a-task"
    (task / "tests").mkdir(parents=True)
    (task / "task.toml").write_text("[verifier]\ntimeout_sec = 60\n")
    reward, source = box.root / "logs" / "verifier" / "reward.txt", box.root / "app" / "a.py"
    leftover = box.root / "app" / "made_by_tests.txt"                     # what the verifier leaves in the tree
    cache = box.root / "app" / ".venv" / "left-by-tests"                  # and leaves where git does not look
    (task / "tests" / "test.sh").write_text(
        f'#!/bin/bash\necho seen > {leftover}\nmkdir -p {cache.parent} && echo x > {cache}\n'
        f'[ "$(cat {source})" = "x = 3" ] && echo 1 > {reward} || echo 0 > {reward}\n')
    (box.root / "app" / ".gitignore").write_text(".venv/\n")
    certificate = go(events(), box, scorer_of(task))
    assert [state["reward"] for state in certificate["states"]] == [0.0, 1.0]           # the third write undoes the change
    assert (certificate["first_pass"], certificate["certified_up_to"]) == (2, 3)
    assert certificate["barrier"]["at"] == 4 and "browser" in certificate["barrier"]["reason"]
    assert [state["index"] for state in certificate["states"]] == [1, 2]                # nothing is certified past the barrier
    assert (box.root / "app" / "a.py").read_text() == "x = 1\n"                       # the actor's last state is back
    assert not leftover.exists() and not cache.exists()                               # nor anything the tests left, even ignored
    assert len({state["sha256"] for state in certificate["states"]}) == 2
    assert (certificate["confirmed"], certificate["confirmation"]) == (None, None)    # no fresh base was given


def test_the_first_pass_is_confirmed_from_a_fresh_base_and_an_unchanged_tree_is_not_scored_again(tmp_path: Path) -> None:
    box, fresh = Box(tmp_path / "box"), Box(tmp_path / "fresh")
    score = scorer_of(task_at(tmp_path / "elsewhere", fresh, passes_when="x = 3"))
    asked: list[int] = []

    async def counting(environment) -> tuple[float | None, str | None]:
        asked.append(1)
        return await score(environment)

    plan = [{"kind": "shell", "command": "true"},                                    # changes nothing: no state to score
            {"kind": "write", "path": "a.py", "content": "x = 3\n"}, {"kind": "write", "path": "a.py", "content": "x = 1\n"}]
    certificate = go(plan, box, counting, freshen=lambda: (fresh, str(fresh.root / "app")))
    assert (certificate["first_pass"], certificate["confirmed"], certificate["confirmation"]) == (2, True, 1.0)
    assert [state["index"] for state in certificate["states"]] == [2] and len(asked) == 2   # the last write undid the change: no state
    assert (fresh.root / "app" / "a.py").read_text() == "x = 3\n"                     # the fresh tree holds the first pass
    assert (box.root / "app" / "a.py").read_text() == "x = 1\n"                       # and the first tree is as it ended
    assert go([], box, counting, freshen=lambda: (fresh, str(fresh.root / "app")))["first_pass"] is None
    again = go([{"kind": "write", "path": "a.py", "content": "x = 1\n"}], box, counting)
    assert again["states"] == [] and again["certified_up_to"] == 1                   # a tree the base already holds


def test_a_command_that_ran_and_failed_is_no_barrier(tmp_path: Path) -> None:
    box = Box(tmp_path / "box")

    async def score(environment) -> tuple[float | None, str | None]:
        return 1.0, None

    certificate = go([{"kind": "shell", "command": "exit 3"},                      # it ran and failed: the actor went on
                      {"kind": "write", "path": "src/b.py", "content": "b = 1\n"}], box, score)
    assert (certificate["first_pass"], certificate["certified_up_to"], certificate["barrier"]) == (2, 2, None)
    assert certificate["states"][0]["files"] == ["src/b.py"] and (box.root / "app" / "src" / "b.py").read_text() == "b = 1\n"


def test_a_barrier_in_the_middle_stops_the_replay_and_nothing_after_it_happens(tmp_path: Path) -> None:
    box = Box(tmp_path / "box")
    plan = [{"kind": "write", "path": "b.py", "content": "b = 1\n"}, {"kind": "teleport"},      # the barrier
            {"kind": "write", "path": "c.py", "content": "c = 1\n"}]
    certificate = go(plan, box, scorer_of(task_at(tmp_path / "elsewhere", box, passes_when=None)))
    assert (certificate["barrier"]["at"], certificate["certified_up_to"]) == (2, 1)
    assert not (box.root / "app" / "c.py").exists() and certificate["states"][0]["index"] == 1


def test_confirmation_is_about_the_same_state_and_survives_a_fresh_container_that_cannot_be_had(tmp_path: Path) -> None:
    box = Box(tmp_path / "box")
    (box.root / "app" / "b.py").write_text("b = 1\n")                        # in the first image's base, not in the fresh one
    subprocess.run([*GIT, "-C", str(box.root / "app"), "add", "-A"], check=True, capture_output=True)
    subprocess.run([*GIT, "-C", str(box.root / "app"), "commit", "-qm", "base"], check=True, capture_output=True)
    other = Box(tmp_path / "other")
    task = tmp_path / "tasks" / "a-task"
    (task / "tests").mkdir(parents=True)
    (task / "task.toml").write_text("[verifier]\ntimeout_sec = 60\n")
    (task / "tests" / "test.sh").write_text(
        '#!/bin/bash\n[ "$(cat /app/a.py)" = "x = 3" ] && [ -f /app/b.py ] && echo 1 > /logs/verifier/reward.txt '
        '|| echo 0 > /logs/verifier/reward.txt\n')
    certificate = go([{"kind": "write", "path": "a.py", "content": "x = 3\n"}], box, scorer_of(task),
                     freshen=lambda: (other, str(other.root / "app")))
    assert (certificate["first_pass"], certificate["confirmation"], certificate["confirmed"]) == (1, 0.0, False)   # passed once, not again

    def broken() -> tuple:
        raise RuntimeError("no container left")
    certificate = go([{"kind": "write", "path": "a.py", "content": "x = 3\n"}], box, scorer_of(task), freshen=broken)
    assert (certificate["confirmed"], certificate["confirmation"]) == (None, None) and "no container left" in certificate["confirmation_note"]
    assert len(certificate["states"]) == 1                                   # the certificate itself is kept


def test_an_empty_directory_the_actor_made_is_kept_and_an_ignored_one_the_tests_made_is_not(tmp_path: Path) -> None:
    box = Box(tmp_path / "box")
    (box.root / "app" / ".gitignore").write_text("build/\n")
    (box.root / "app" / "keep-me").mkdir()                                   # the actor's, empty: git keeps no record of it
    (box.root / "app" / "note.txt").write_text("the actor's, ignored\n")
    leftover = box.root / "app" / "build" / "obj.o"

    async def score(environment) -> tuple[float | None, str | None]:
        leftover.parent.mkdir(parents=True, exist_ok=True)
        leftover.write_text("made by the tests, in a directory git ignores\n")
        return 0.0, None
    certificate = go([{"kind": "write", "path": "a.py", "content": "x = 2\n"}], box, score)
    assert (box.root / "app" / "keep-me").is_dir() and (box.root / "app" / "note.txt").read_text() == "the actor's, ignored\n"
    assert not leftover.exists() and not leftover.parent.exists()
    assert (box.root / "app" / "a.py").read_text() == "x = 2\n" and certificate["states"][0]["reward"] == 0.0


def test_an_ignored_file_the_tests_rewrote_or_deleted_is_put_back_as_it_was(tmp_path: Path) -> None:
    box = Box(tmp_path / "box")
    (box.root / "app" / ".gitignore").write_text("cache/\n")
    state, gone = box.root / "app" / "cache" / "state", box.root / "app" / "cache" / "gone"
    state.parent.mkdir()
    state.write_text("before\n")
    gone.write_text("shipped by the image\n")                       # the image's own, ignored: gone once the tests ran

    async def score(environment) -> tuple[float | None, str | None]:
        state.write_text("after the tests\n")
        gone.unlink()
        (state.parent / "made-by-tests").write_text("new\n")
        return 0.0, None
    certificate = go([{"kind": "write", "path": "a.py", "content": "x = 2\n"}], box, score)
    assert state.read_text() == "before\n" and gone.read_text() == "shipped by the image\n"
    assert not (state.parent / "made-by-tests").exists() and (box.root / "app" / "a.py").read_text() == "x = 2\n"
    assert certificate["states"][0]["reward"] == 0.0


def test_a_write_is_the_command_a_person_would_make_whenever_it_can_be(tmp_path: Path) -> None:
    plain = protocol.command_of({"kind": "write", "path": "src/a.py", "content": "x = 1\n"})
    assert plain == "mkdir -p src && cat > src/a.py <<'LEGOFLOW_" + plain.split("LEGOFLOW_")[1][:8] + "'\nx = 1\nLEGOFLOW_" + plain.split("LEGOFLOW_")[1][:8]
    box = Box(tmp_path / "box")
    certificate = go([{"kind": "write", "path": "src/a.py", "content": "x = 1\n"}], box, scorer_of(task_at(tmp_path / "t", box, passes_when=None)))
    assert (box.root / "app" / "src" / "a.py").read_text() == "x = 1\n" and certificate["states"][0]["files"] == ["src/a.py"]
    odd = {"kind": "write", "path": "a.py", "content": "x = 1"}                      # no final newline: byte for byte
    assert "base64" in protocol.command_of(odd)
    box = Box(tmp_path / "odd")
    go([odd], box, scorer_of(task_at(tmp_path / "t2", box, passes_when=None)))
    assert (box.root / "app" / "a.py").read_text() == "x = 1"
    # The marker is derived from the content, so a file can never contain its own end marker.


def test_replay_tracks_committed_staged_and_step_delta_edits(tmp_path: Path) -> None:
    box = Box(tmp_path / "box")

    async def score_with_cleanup(environment) -> tuple[float | None, str | None]:
        # Touch a tracked file during verification to confirm isolated_score restores even committed/staged edits from base.
        (box.root / "app" / "a.py").write_text("corrupted by tests\n")
        return (1.0, None) if (box.root / "app" / "b.py").exists() else (0.0, None)

    plan = [
        {"kind": "shell", "command": 'printf "x = 2\\n" > a.py && git add a.py && git commit -qm step1'},
        {"kind": "shell", "command": 'printf "b = 1\\n" > b.py && git add b.py'},
        {"kind": "edit", "path": "a.py", "old": "x = 2", "new": "x = 3", "replace_all": False},
    ]
    certificate = go(plan, box, score_with_cleanup)
    assert [state["index"] for state in certificate["states"]] == [1, 2, 3]
    assert [state["step_files"] for state in certificate["states"]] == [["a.py"], ["b.py"], ["a.py"]]
    assert [state["step_overwrites"] for state in certificate["states"]] == [["a.py"], [], ["a.py"]]
    assert (box.root / "app" / "a.py").read_text() == "x = 3\n"
    assert (box.root / "app" / "b.py").read_text() == "b = 1\n"


def test_isolated_score_and_reset_batch_many_ignored_files_in_constant_execs(tmp_path: Path) -> None:
    box = Box(tmp_path / "box")
    app = box.root / "app"
    (app / ".gitignore").write_text("node_modules/\n")
    mods = app / "node_modules"
    mods.mkdir()
    for i in range(300):
        (mods / f"pkg_{i}.js").write_text(f"module.exports = {i};\n")
    present_file = app / "present_untracked.txt"
    present_file.write_text("original\n")
    gone_present = app / "already_deleted.txt"
    empty_dirs = [app / f"empty_{i}" for i in range(20)]
    for d in empty_dirs:
        d.mkdir()
    subprocess.run([*GIT, "-C", str(app), "add", ".gitignore"], check=True, capture_output=True)
    subprocess.run([*GIT, "-C", str(app), "commit", "-qm", "ignore node_modules"], check=True, capture_output=True)

    async def score_mutating(environment) -> tuple[float | None, str | None]:
        (mods / "pkg_0.js").write_text("corrupted\n")
        (mods / "pkg_1.js").unlink()
        for i in range(50):
            (mods / f"test_artifact_{i}.tmp").write_text("leftover\n")
        return 0.0, None

    box.commands.clear()
    reward, _ = asyncio.run(
        protocol.isolated_score(box, str(box.root / "app"), score_mutating, "", [present_file.name, gone_present.name])
    )
    isolated_execs = len(box.commands)
    assert reward == 0.0
    assert isolated_execs < 20
    assert (mods / "pkg_0.js").read_text() == "module.exports = 0;\n"
    assert (mods / "pkg_1.js").read_text() == "module.exports = 1;\n"
    assert (mods / "pkg_299.js").read_text() == "module.exports = 299;\n"
    assert present_file.read_text() == "original\n"
    assert not any((mods / f"test_artifact_{i}.tmp").exists() for i in range(50))
    assert all(d.is_dir() for d in empty_dirs)

    present_list = [f"node_modules/pkg_{i}.js" for i in range(300)] + ["already_deleted.txt"]
    box.commands.clear()
    asyncio.run(protocol.reset(box, str(box.root / "app"), present=present_list))
    reset_execs = len(box.commands)
    assert reset_execs < 10
    assert (mods / "pkg_0.js").read_text() == "module.exports = 0;\n"
    assert (mods / "pkg_299.js").read_text() == "module.exports = 299;\n"


def test_replay_supports_view_file_and_str_replace_deterministically(tmp_path: Path) -> None:
    box = Box(tmp_path / "box")
    task = task_at(tmp_path / "tasks", box, passes_when="x = 3")
    events = [
        {"kind": "view_file", "path": "a.py", "start_line": 1, "end_line": 5},
        {"kind": "str_replace", "path": "a.py", "old_str": "x = 1", "new_str": "x = 3"},
    ]
    cert = protocol.replay(events, box, str(box.root / "app"), scorer_of(task))
    cert = asyncio.run(cert) if asyncio.iscoroutine(cert) else cert
    assert cert["first_pass"] == 2 and "1: x = 1" in cert["observations"][1]
    assert [s["step_files"] for s in cert["states"]] == [["a.py"]]
    assert [s["step_overwrites"] for s in cert["states"]] == [["a.py"]]
    assert (box.root / "app" / "a.py").read_text() == "x = 3\n"
