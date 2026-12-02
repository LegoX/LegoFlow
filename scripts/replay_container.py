#!/usr/bin/env python3
"""What a replay does in the container of a task.

For every change the agent made, in order: apply it, keep the state, run the task's tests where Harbor's
verifier runs them, read the reward, and put the state back. `replay_progress.py` and `replay_shell.py` say
which calls are replayed and how; `replay_agent.py` is the Harbor agent that calls `replay` here.

Each state is kept by a commit and then left uncommitted in the working tree, as the agent's own changes were,
so that the agent's commands see what they saw (`git diff`, `git stash`, `git log`). The tests copy their own
files over the tree and leave what a build wrote; a file the agent put under an ignored path is in no commit,
and an edit or a write is put back from the copy the replay made (a file a shell command put there is not,
which the recorded-patch comparison does not see). An empty directory is in no commit either: the ones that were
there before the tests ran are made again. When every change was applied, the replay's tree is compared with
the patch Harbor recorded for the trial (`patch_match`). If the container fails midway, the points made before
are kept, with what failed.
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
import posixpath
import shlex
import shutil
import sys
import tempfile
import time
from pathlib import Path

logger = logging.getLogger(__name__)

_SPEC = importlib.util.spec_from_file_location(
    "replay_container_progress", Path(__file__).resolve().parent / "replay_progress.py")
progress = importlib.util.module_from_spec(_SPEC)
sys.modules.setdefault(_SPEC.name, progress)
_SPEC.loader.exec_module(progress)
shell = progress.shell

TESTS_DIR = "/tests/"
TEST_SCRIPT = "/tests/test.sh"
REWARD_FILE = "/logs/verifier/reward.txt"
JSON_REWARD = "/logs/verifier/reward.json"           # the other form Harbor's verifier accepts
START_DIRECTORY = "/app"                             # where the agent's shell began, when the container tells of none
TEST_TIMEOUT = 600                                   # a task.toml without [verifier] timeout_sec
SHELL_TIMEOUT = 600                                  # one command run again
BACKGROUND_LOG = "/logs/verifier/replay-background.log"   # where a command left running writes its output
SETTLE_SECONDS = 3                                   # seconds the replay gives a command left in the background
GIT_AUTHOR = "-c user.email=replay@local -c user.name=replay -c commit.gpgsign=false"



def point(index: int, op: dict, applied: bool, reward: float | None = None, seconds: float | None = None,
          note: str | None = None) -> dict:
    """One scored state: the change that made it, where its call sits in the trial, and what the tests said."""
    return {"index": index, "kind": op["kind"], "path": op.get("path"), "call": op["call"],
            "prompt_tokens": op.get("prompt_tokens"), "output_tokens": op.get("output_tokens"),
            "cached_tokens": op.get("cached_tokens"),
            "applied": applied, "reward": reward, "seconds": seconds, "note": note}


def inside(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip("/") + "/")


async def repository(environment, path: str) -> str:
    """The repository of the trial's container at the top of the directory `path`.

    Harbor makes one over the task's files when the trial starts, so that an agent's patch can be captured
    against it. Where it could not, one is made here the same way, since each state is kept and restored
    through it.
    """
    await environment.exec(command=f"mkdir -p {shlex.quote(path)}", user="root")
    found = await environment.exec(command="git rev-parse --show-toplevel", cwd=path, user="root")
    if found.return_code == 0 and (found.stdout or "").strip():
        return (found.stdout or "").strip()
    logger.warning("no repository at %s; making one", path)
    await environment.exec(command=f"git init -q && git add -A && git {GIT_AUTHOR} commit -q --allow-empty -m baseline",
                           cwd=path, user="root")
    return path


async def head(environment, root: str) -> str | None:
    """The commit the container's repository is on before the replay changes anything: the trial's baseline."""
    found = await environment.exec(command="git rev-parse HEAD", cwd=root, user="root")
    return (found.stdout or "").strip() if found.return_code == 0 and (found.stdout or "").strip() else None


async def mode_of(environment, path: str) -> str | None:
    """A file's permissions as the container reports them (GNU `stat`), or None when it is not there."""
    found = await environment.exec(command=f"[ ! -e {shlex.quote(path)} ] || stat -c %a {shlex.quote(path)}", user="root")
    text = (found.stdout or "").strip()
    return text if found.return_code == 0 and text.isdigit() else None


async def put(environment, path: str, content: Path, mode: str | None) -> None:
    """Put a file into the container with the permissions it had. Its directory is made first: a clean may have
    taken an untracked one away, and `docker cp` does not make one."""
    await environment.exec(command=f"mkdir -p {shlex.quote(posixpath.dirname(path))}", user="root")
    await environment.upload_file(source_path=content, target_path=path)
    if mode:
        await environment.exec(command=f"chmod {mode} {shlex.quote(path)}", user="root")


async def apply_operation(environment, op: dict, scratch: Path, start: str, settle: int,
                         root: str | None = None) -> tuple[bool, str, dict | None]:
    """Put one of the agent's changes into the container.

    Returns whether it could be, a note, and what to put back after the tests run (None for a command). An edit
    is applied to the file as the container holds it: when the text the agent replaced is not there, the
    container is not in the state the agent saw, and the replay says so instead of guessing. A command is run
    from where the agent's commands started; one that ends otherwise than it did for the agent ends the replay.
    """
    kind, path = op.get("kind"), op.get("path")
    if kind == "shell":
        return await run_command(environment, op, start, settle, root)
    if not isinstance(path, str) or not path:
        return False, "no path", None
    if kind == "write":
        if not isinstance(op.get("content"), str):
            return False, "no content", None
        await environment.exec(command=f"mkdir -p {shlex.quote(posixpath.dirname(path))}", user="root")
        content = scratch / "after"
        content.write_bytes(op["content"].encode("utf-8", errors="surrogateescape"))
    else:
        if not isinstance(op.get("old"), str) or not isinstance(op.get("new"), str):
            return False, "no text to replace", None
        if not await environment.is_file(path, user="root"):
            return False, "the file is not there", None
        before = scratch / "before"
        await environment.download_file(source_path=path, target_path=before)
        edited = progress.edit_text(before.read_bytes().decode("utf-8", errors="surrogateescape"), op["old"],
                                    op["new"], bool(op.get("replace_all")))
        if edited is None:
            return False, "the file is not what the agent saw", None
        content = scratch / "after"
        content.write_bytes(edited.encode("utf-8", errors="surrogateescape"))
    mode = await mode_of(environment, path)
    await put(environment, path, content, mode)
    return True, kind, {"path": path, "content": content, "mode": mode}


def as_the_agent_ran_it(command: str, background: bool, settle: int) -> str:
    """The command as a shell gets it again: in a subshell with nothing to read, so that nothing waits for an
    answer, and with its output sent to a file when the agent left it in the background. The closing
    parenthesis stands on a line of its own, so that it ends neither a comment nor a here-document."""
    prefix = "export DEBIAN_FRONTEND=noninteractive; "
    if not background:
        return f"( {prefix}{command}\n) </dev/null"
    return f"( {prefix}{command}\n) </dev/null >{BACKGROUND_LOG} 2>&1; sleep {settle}"


async def tree(environment, root: str | None) -> str | None:
    """What the work holds at this moment, tracked or not: the tree git would commit. The index is left as it
    was. None when it cannot be read."""
    if not root:
        return None
    shown = await environment.exec(command="git add -A && git write-tree && git reset -q", cwd=root, user="root")
    text = (shown.stdout or "").strip()
    return text if shown.return_code == 0 and text else None


async def run_command(environment, op: dict, start: str, settle: int, root: str | None = None) -> tuple[bool, str, None]:
    """Run one of the agent's shell commands again, from where the agent's commands started.

    A command left in the background is left in the background. A command that ends otherwise than it ended for
    the agent means the container is not in the agent's state, and the replay stops; one that failed for the
    agent is allowed to fail again. A command that succeeded for the agent and fails here does not end the
    replay when it changed nothing and is no installer or builder: a reader of build output the replay skipped
    fails that way, and the work is still the agent's.
    """
    command = op.get("command")
    if not isinstance(command, str) or not command.strip():
        return False, "no command", None
    background = bool(op.get("background"))
    options: dict = {"cwd": start} if await environment.is_dir(start, user="root") else {}
    before = await tree(environment, root)
    try:
        ran = await environment.exec(command=as_the_agent_ran_it(command, background, settle), user="root",
                                     timeout_sec=SHELL_TIMEOUT, **options)
    except (RuntimeError, asyncio.TimeoutError) as failure:       # Harbor raises when a command runs out of time
        return False, f"the command did not finish in the replay: {failure}", None
    code, original = ran.return_code, op.get("exit_code")
    if background:                              # the wrapper ends at once; what it returns is not the command's
        if code != 0:
            return False, f"the command could not be run again: exit {code}", None
        return True, "the command was left running, as the agent left it", None
    if original is not None and (code == 0) != (original == 0):
        if code != 0 and before is not None and not shell.unseen(command) and await tree(environment, root) == before:
            return True, "the command failed in the replay and succeeded for the agent, but changed nothing", None
        return False, f"the command exited with {code} in the replay and with {original} for the agent", None
    if original is None and code != 0:
        return False, f"the command exited with {code} in the replay", None
    if code != 0:
        return True, "the command failed in the replay as it did for the agent", None
    return True, "shell", None


async def score(environment, task_dir: Path, index: str | int, timeout_sec: int) -> tuple[float | None, float | None, str | None]:
    """Run the task's own tests where Harbor's verifier does, as root from the image's working directory.

    The output of each run is kept beside the verifier's, as `replay-<index>.txt`. The reward is None when the
    tests wrote none: they did not finish, or they failed before reaching their last line. A task's tests answer
    with a number in a text file or, as Harbor's verifier also accepts, with JSON.
    """
    await environment.upload_dir(source_dir=task_dir / "tests", target_dir=TESTS_DIR)
    await environment.exec(command=f"chmod -R +x {TESTS_DIR}", user="root")
    await environment.exec(command=f"rm -f {REWARD_FILE} {JSON_REWARD}", user="root")   # an earlier state's would be read as this one's
    started = time.monotonic()
    note = None
    try:
        await environment.exec(command=f"{TEST_SCRIPT} > /logs/verifier/replay-{index}.txt 2>&1", user="root",
                               timeout_sec=timeout_sec)
    except (RuntimeError, asyncio.TimeoutError) as failure:       # Harbor raises when a command runs out of time
        logger.info("the tests of state %s did not finish: %s", index, failure)
        note = "the tests did not finish"
    seconds = round(time.monotonic() - started, 1)
    text = await _reward_text(environment, REWARD_FILE)
    if not text:
        try:
            text = str(json.loads(await _reward_text(environment, JSON_REWARD)).get("reward"))
        except (ValueError, AttributeError):
            text = ""
    try:
        return (float(text), seconds, note) if text else (None, seconds, note or "the tests wrote no reward")
    except ValueError:
        logger.warning("the tests of state %s wrote no number as their reward", index)
        return None, seconds, note or "the tests wrote no reward"


async def _reward_text(environment, path: str) -> str:
    read = await environment.exec(command=f"cat {path} 2>/dev/null", user="root")
    return (read.stdout or "").strip() if read.return_code == 0 else ""


async def empty_directories(environment, root: str) -> list[str]:
    """The empty directories of the container's repository. Git keeps none, so a reset to a commit would not
    bring one back, and one that the agent made and a later command enters must still be there."""
    found = await environment.exec(command="find . -type d -empty -not -path './.git/*'", cwd=root, user="root")
    return found.stdout.split() if found.return_code == 0 and found.stdout else []


async def leave_uncommitted(environment, root: str, baseline: str | None) -> None:
    """Put the repository's HEAD back on the trial's baseline, with the agent's changes left in the working
    tree, unstaged: that is how the agent's commands found them (`git diff`, `git stash`, `git log`)."""
    if baseline:
        await environment.exec(command=f"git reset -q --mixed {shlex.quote(baseline)}", cwd=root, user="root")


async def restore(environment, root: str, kept: dict | None, empties: list[str], state: str | None,
                  baseline: str | None) -> None:
    """Put the state back as it was before the tests ran: through its commit, with what the tests added
    untracked removed, the empty directories made again, the file under an ignored path put back, and the
    changes left uncommitted for the commands after it. What the tests wrote under an ignored path stays: a
    clean leaves ignored files, as it must for an image's own dependencies."""
    await environment.exec(command=f"git reset -q --hard {shlex.quote(state or 'HEAD')} && git clean -fdq", cwd=root, user="root")
    if empties:
        await environment.exec(command="mkdir -p " + " ".join(shlex.quote(path) for path in empties), cwd=root, user="root")
    if kept:
        await put(environment, kept["path"], kept["content"], kept["mode"])
    await leave_uncommitted(environment, root, baseline)


async def undo_and_score(environment, point: dict, op: dict, scratch: Path, task_dir: Path, root: str,
                         state: str | None, baseline: str | None, empties: list[str], timeout_sec: int) -> dict:
    """Score the trial's final tree with one of its edits undone, and put the final state back.

    An edit that a later change overwrote cannot be undone: its text is no longer in the file.
    """
    record: dict = {"undo": point["index"], "applied": False, "reward": None, "seconds": None}
    path = op.get("path")
    if op.get("kind") != "edit" or not isinstance(path, str) or not await environment.is_file(path, user="root"):
        return record
    before = scratch / f"before-{point['index']}"
    await environment.download_file(source_path=path, target_path=before)
    text = before.read_bytes().decode("utf-8", errors="surrogateescape")
    undone = progress.edit_text(text, op["new"], op["old"])
    if undone is None:
        return record
    (scratch / "undone").write_bytes(undone.encode("utf-8", errors="surrogateescape"))
    await put(environment, path, scratch / "undone", await mode_of(environment, path))
    record["applied"] = True
    reward, seconds, _ = await score(environment, task_dir, f"menu-{point['index']}", timeout_sec)
    record.update(reward=reward, seconds=seconds)
    await restore(environment, root, None, empties, state, baseline)
    return record


async def patch_against(environment, root: str, baseline: str | None) -> str:
    """The changes in the container's tree against the trial's baseline, taken as Harbor takes an agent's patch:
    everything staged, untracked files included, then the index left as it was."""
    shown = await environment.exec(
        command=f"git add -A && git diff --cached {shlex.quote(baseline or 'HEAD')} && git reset -q HEAD -- .",
        cwd=root, user="root")
    return shown.stdout or ""


async def compare_patch(environment, root: str, baseline: str | None, recorded: str | None) -> bool | None:
    """Whether the replay's last state holds the changes of the agent's recorded patch; None when there is no
    recorded patch or the container's tree cannot be read."""
    if recorded is None or baseline is None:        # against HEAD the replay would be compared with its own keeping
        return None
    try:
        return progress.patch_signature(await patch_against(environment, root, baseline)) == progress.patch_signature(recorded)
    except (RuntimeError, OSError, asyncio.TimeoutError, ValueError) as failure:   # as Harbor's environment raises
        logger.warning("the replay's last state could not be compared with the recorded patch: %s", failure, exc_info=True)
        return None


async def replay(environment, ops: list[dict], task_dir: Path, start: str = START_DIRECTORY,
                 timeout_sec: int = TEST_TIMEOUT, recorded: str | None = None, settle: int = SETTLE_SECONDS,
                 menu: int = 0) -> dict:
    """Apply the changes in order and score after each one, in the container `environment` stands for.

    Each state is kept by a commit and then left uncommitted in the working tree, as the agent's own changes
    were, so that the agent's commands see what they saw.

    `recorded` is the patch Harbor wrote down for the trial; `patch_match` says whether the replay's last state
    holds the same changes (None when there is no recorded patch to compare with); `settle` is how long a
    command left in the background is given. `menu` is how many of a failed trial's last edits to score undone,
    one at a time, on its final tree (`menu` in the result). The replay stops at the
    first change it cannot apply: past it the states would be its own and not the agent's.
    """
    points: list[dict] = []
    menu_: list[dict] = []
    root: str | None = None
    baseline: str | None = None
    state: str | None = None
    empties: list[str] = []
    error: str | None = None
    scratch = Path(tempfile.mkdtemp(prefix="legoflow-replay-"))
    try:
        for index, op in enumerate(ops):
            if op["kind"] == "barrier":
                points.append(point(index, op, False, note="a change to the files that cannot be replayed"))
                break
            if root is None:
                root = await repository(environment, posixpath.dirname(op["path"]) if op.get("path") else start)
                baseline = await head(environment, root)
            elif op.get("path") and not inside(op["path"], root):
                points.append(point(index, op, False, note="outside the repository"))
                break
            applied, note, kept = await apply_operation(environment, op, scratch, start, settle, root)
            if not applied:
                points.append(point(index, op, False, note=note))
                break
            await environment.exec(command=f"git add -A && git {GIT_AUTHOR} commit -q --allow-empty -m 'state {index}'",
                                   cwd=root, user="root")
            state = await head(environment, root)
            await leave_uncommitted(environment, root, baseline)     # the commit only keeps the state; the agent never made it
            empties = await empty_directories(environment, root)
            reward, seconds, remark = await score(environment, task_dir, index, timeout_sec)
            points.append(point(index, op, True, reward, seconds, remark or note))
            await restore(environment, root, kept, empties, state, baseline)
        if error is None and menu > 0 and points and points[-1]["applied"] and not any(p["reward"] == 1 for p in points):
            edits = [(made, ops[made["index"]]) for made in points if made["kind"] == "edit"][-menu:]
            for made, edit in reversed(edits):         # the last edit first
                menu_.append(await undo_and_score(environment, made, edit, scratch, task_dir, root, state, baseline,
                                                  empties, timeout_sec))
    except Exception as failure:            # a failure of the container must not lose the states scored before it
        logger.warning("the replay stopped at change %d: %s: %s", len(points), type(failure).__name__, failure,
                       exc_info=True)
        error = f"{type(failure).__name__}: {failure}"
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    match = None
    if error is None and len(points) == len(ops) and (not points or points[-1]["applied"]):
        root = root or await repository(environment, start)
        match = await compare_patch(environment, root, baseline, recorded)
    return {"points": points, "menu": menu_, "patch_match": match, "error": error}


