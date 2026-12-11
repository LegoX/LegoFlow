#!/usr/bin/env python3
"""A sequence of actions replayed again, each changed state scored, and a certificate that stops where the replay
can no longer follow.

A lesson is cut out of what a rollout did, and a cut is only allowed where a replay shows that the rest still
works the same. The protocol takes neutral events, applies them again in a container of the task's image, and
scores every state that changed with the task's own tests. The scoring is isolated: the actor's tree is put back
after the tests ran, so no file the tests leave behind is ever seen by the next action. The first state that
passed is named, and when a fresh container is given it is confirmed there again from the base. An event the
replay cannot run stops it with a reason, and nothing after that point is certified; a command that ran and
failed is no barrier, since the actor went on from whatever it left.

    replay(events, environment, root, score, freshen=None) -> certificate (legoflow.replay_certificate.v1)

An event is `{"kind": "shell", "command": "..."}` or `{"kind": "write", "path": "...", "content": "..."}`; anything
else is a barrier. `score(environment)` returns the reward the task's tests give the tree as it stands, and None
when they wrote none. A write with an absolute path or a `..` lands outside the repository, as the actor's would. `scripts/replay_agent.py` runs a finished Harbor trial in a container; this module is what
`scripts/compact_lesson.py` calls to test a cut. It has no command of its own: it runs inside a container.
"""

from __future__ import annotations

import base64
import difflib
import hashlib
import importlib.util
import re
import shlex
import sys
import tempfile
from pathlib import Path

SCHEMA = "legoflow.replay_certificate.v1"
STATE_PATCH = "/tmp/legoflow-replay-state.patch"
STASH = "/tmp/legoflow-replay-image"                  # where a copy of the image's own files is kept during a scoring


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(f"{name}.py"))
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(name, module)
    spec.loader.exec_module(module)
    return module


probe = _load("probe_agent")                  # the same tree-as-a-patch the probe's snapshots are made of
tools = _load("replay_agent")                 # the task's tests, run where Harbor's verifier runs them


def command_of(event: dict) -> str:
    """The shell command an event runs in the repository, or a ValueError saying why it cannot."""
    kind = event.get("kind")
    if kind == "shell" and str(event.get("command") or "").strip():
        return str(event["command"]).strip()
    if kind == "view_file" and str(event.get("path") or "").strip():
        return probe.view_file_command(
            str(event["path"]),
            int(event["start_line"]) if event.get("start_line") is not None else 1,
            int(event["end_line"]) if event.get("end_line") is not None else None,
        )
    if kind == "str_replace" and str(event.get("path") or "").strip():
        return probe.str_replace_command(
            str(event["path"]),
            str(event.get("old_str") if "old_str" in event else (event.get("old") or "")),
            str(event.get("new_str") if "new_str" in event else (event.get("new") or "")),
        )
    if event.get("shown"):                             # an edit: the patch that says what changed
        return str(event["shown"])
    if kind == "write" and str(event.get("path") or "").strip():
        folder = str(Path(str(event["path"])).parent)
        make = f"mkdir -p {shlex.quote(folder)} && " if folder not in (".", "") else ""
        target = shlex.quote(str(event["path"]))
        content = str(event.get("content") or "")
        marker = "LEGOFLOW_" + hashlib.sha256(content.encode("utf-8")).hexdigest()[:8].upper()
        if "\r" not in content and content.endswith("\n") and f"\n{marker}\n" not in "\n" + content:
            return f"{make}cat > {target} <<'{marker}'\n{content}{marker}"     # the command a person writes a file with
        encoded = base64.b64encode(content.encode("utf-8")).decode("ascii")     # no final newline, or a carriage return
        return f"{make}printf %s {shlex.quote(encoded)} | base64 -d > {target}"
    raise ValueError(f"no way to replay an event of kind {event.get('kind')!r}")


async def git(environment, root: str, *parts: str) -> tuple[int, str, str]:
    """A git command in the repository with names printed as they are: its status, output and errors."""
    shown = await environment.exec(command=f"git -C {shlex.quote(root)} -c core.quotePath=false "
                                           f"{' '.join(shlex.quote(part) for part in parts)}", user="root")
    return shown.return_code, shown.stdout or "", shown.stderr or ""


def names(text: str) -> list[str]:
    """The names in a `git -z` listing."""
    return [name for name in text.split("\0") if name]


async def put(environment, target: str, text: str) -> None:
    """Write a file into the container from the host, as Harbor's environments let one."""
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".tmp", delete=False) as handle:
        handle.write(text)
        name = handle.name
    try:
        await environment.upload_file(source_path=Path(name), target_path=target)
    finally:
        Path(name).unlink(missing_ok=True)


async def stash(environment, root: str, kept: list[str]) -> str:
    """Copy the existing files among `kept` into an archive without moving them: the tests may still need them
    where they are. Say where the archive is (empty when `kept` is empty)."""
    if not kept:
        return ""
    raw_list, existing_list, archive = f"{STASH}.raw", f"{STASH}.list", f"{STASH}.tar"
    await put(environment, raw_list, "".join(f"{name}\0" for name in kept))      # one a line will not do: a name may hold a newline
    cmd = (
        'bash -c \'cd "$1" && { while IFS= read -r -d "" f; do '
        'if [ -e "$f" ] || [ -L "$f" ]; then printf "%s\\0" "$f"; fi; done < "$2" > "$3"; '
        'if [ -s "$3" ]; then tar -cf "$4" --null -T "$3" 2>/dev/null || true; else rm -f "$4"; fi; '
        'rm -f "$2" "$3"; }\' _ '
        f"{shlex.quote(root)} {shlex.quote(raw_list)} {shlex.quote(existing_list)} {shlex.quote(archive)}"
    )
    await environment.exec(command=cmd, user="root")
    return archive


async def isolated_score(environment, root: str, score, patch: str, present: list[str] | None = None,
                         base: str = "HEAD") -> tuple[float | None, str | None]:
    """Score the tree as it stands, then put the actor's tree back: the tests may change tracked files and leave
    files of their own, and none of it may reach the next action. What was there before and git keeps no record of
    is copied aside first and put back as it was afterwards: the files the image left untracked (`present`), and
    every file git ignores, which the tests may rewrite or delete. What the tests left that was not there is
    removed. The copy is the price of a scoring: a tree with much that git ignores takes the longer."""
    async def listing(*flags: str) -> set[str]:
        return set(names((await git(environment, root, "ls-files", "--others", "-z", *flags))[1]))

    async def empty_directories() -> list[str]:
        """The repository's empty directories, git's own aside: an empty directory the actor made is kept by no
        patch and removed by `clean`, so they are noted and made again."""
        shown = await environment.exec(command=f"find {shlex.quote(root)} -mindepth 1 -type d -empty -not -path '*/.git/*'",
                                       user="root")
        return [line for line in (shown.stdout or "").splitlines() if line.strip()]

    ignored, emptied = await listing("--ignored", "--exclude-standard"), await empty_directories()
    archive = await stash(environment, root, sorted(set(present or ()) | ignored))
    reward, note = await score(environment)
    created_ignored = sorted(await listing("--ignored", "--exclude-standard") - ignored)   # what the tests made that git ignores
    if created_ignored:
        rm_list = f"{STASH}.rm"
        await put(environment, rm_list, "".join(f"{name}\0" for name in created_ignored))
        await environment.exec(
            command=f'bash -c \'cd "$1" && xargs -0 rm -f -- < "$2"; rm -f "$2"\' _ {shlex.quote(root)} {shlex.quote(rm_list)}',
            user="root",
        )
    await git(environment, root, "reset", "-q", "--hard", base)
    await git(environment, root, "clean", "-fdq")
    await environment.exec(command=f"find {shlex.quote(root)} -mindepth 1 -type d -empty -not -path '*/.git/*' -delete",
                           user="root")                           # and the directories the tests left behind
    if emptied:
        dir_list = f"{STASH}.dirs"
        await put(environment, dir_list, "".join(f"{name}\0" for name in emptied))
        await environment.exec(
            command=f'bash -c \'xargs -0 mkdir -p -- < "$1"; rm -f "$1"\' _ {shlex.quote(dir_list)}',
            user="root",
        )
    if archive:
        await environment.exec(
            command=f"[ ! -f {shlex.quote(archive)} ] || tar -C {shlex.quote(root)} -xf {shlex.quote(archive)}; rm -f {shlex.quote(archive)}",
            user="root",
        )
    if patch.strip():
        await put(environment, STATE_PATCH, patch)
        code, _, text = await git(environment, root, "apply", "--whitespace=nowarn", STATE_PATCH)
        if code != 0:
            raise RuntimeError(f"the actor's tree could not be put back: {text.strip()[:200]}")
    return reward, note


async def reset(environment, root: str, base: str = "HEAD", present: list[str] | None = None) -> None:
    """Put the tree back as a replay found it: the commit it started from (`base`), tracked and committed alike, with
    the files the image left untracked (`present`) set aside and returned, since a reset removes them. A replay that
    only follows, and the one that confirms a pass, start from whatever tree the container holds, so they reset it
    first. What an action left outside the repository stays."""
    archive = await stash(environment, root, list(present or ()))
    await git(environment, root, "reset", "-q", "--hard", base)
    await git(environment, root, "clean", "-fdq")
    if archive:
        await environment.exec(
            command=f"[ ! -f {shlex.quote(archive)} ] || tar -C {shlex.quote(root)} -xf {shlex.quote(archive)}; rm -f {shlex.quote(archive)}",
            user="root",
        )


def relative(root: str, path: str) -> str:
    """A path inside the repository as the repository names it (a scaffold gives `/app/a.py`; a lesson says `a.py`);
    any other path as it was given."""
    try:
        return str(Path(str(path)).relative_to(root))
    except ValueError:
        return str(path)


async def as_write(environment, root: str, event: dict, workdir: str | None = None) -> dict:
    """An edit as the write it amounts to. The file is read, `old` is replaced by `new` in it, and the whole result
    is returned so the replay executes `command_of(write)` once cleanly; only the changed lines are shown when an edit
    sits inside the working directory."""
    given_path = str(event["path"])
    shown = await environment.exec(command=f"base64 < {shlex.quote(str(Path(root) / given_path))}", user="root")
    if shown.return_code != 0:
        raise ValueError(f"the edit's file {event['path']!r} cannot be read")
    try:
        text = base64.b64decode(shown.stdout or "").decode("utf-8")
    except ValueError as failure:
        raise ValueError(f"the edit's file {event['path']!r} is not UTF-8 text") from failure
    edited = tools.progress.edit_text(text, str(event.get("old") or ""), str(event.get("new") or ""), bool(event.get("replace_all")))
    if edited is None:
        raise ValueError(f"the text the edit replaces is not in {event['path']!r}")
    write = {"kind": "write", "path": relative(root, given_path), "content": edited}
    if "old" in event:                                 # an edit stays an edit in the lesson: the lines that changed
        patch_path = write["path"]
        if patch_path.startswith("/"):
            cwd_base = shlex.quote(workdir or root)
            quoted = shlex.quote(given_path)
            probe_paths = await environment.exec(
                command=f'cd {cwd_base} && {{ printf "%s\\n" "$(pwd -P)"; cd -- "$(dirname -- {quoted})" 2>/dev/null && printf "%s/%s\\n" "$(pwd -P)" "$(basename -- {quoted})"; }}',
                user="root",
            )
            resolved = [line.strip() for line in (probe_paths.stdout or "").splitlines() if line.strip()]
            if len(resolved) >= 2 and Path(resolved[1]).is_relative_to(resolved[0]):
                patch_path = str(Path(resolved[1]).relative_to(resolved[0]))
        if not patch_path.startswith("/"):
            write["shown"] = edit_command(patch_path, text, edited)
    return write


def patch_section_hashes(patch: str, files: list[str]) -> dict[str, str]:
    """Map each changed source path to the SHA256 digest of its diff chunk."""
    chunks = [chunk for chunk in re.split(r"(?=^diff --git )", patch, flags=re.MULTILINE) if chunk.startswith("diff --git ")]
    by_file: dict[str, str] = {}
    remaining = set(files)
    for chunk in chunks:
        headers = chunk.splitlines()[:8]
        matched = None
        for line in headers:
            if line.startswith("+++ ") and not line.startswith("+++ /dev/null"):
                candidate = line[4:].strip().strip('"').removeprefix("b/")
                if candidate in remaining:
                    matched = candidate
                    break
            elif line.startswith("rename to "):
                candidate = line[len("rename to "):].strip().strip('"')
                if candidate in remaining:
                    matched = candidate
                    break
        if matched is None:
            for candidate in remaining:
                if f" b/{candidate}" in headers[0] or f' b/"{candidate}"' in headers[0] or f"--- a/{candidate}" in headers:
                    matched = candidate
                    break
        if matched is not None:
            by_file[matched] = hashlib.sha256(chunk.encode("utf-8")).hexdigest()
            remaining.discard(matched)
    for candidate in remaining:
        by_file[candidate] = hashlib.sha256(candidate.encode("utf-8")).hexdigest()
    return by_file


def edit_command(path: str, before: str, after: str) -> str:
    """The shell command a person writes to make an edit: the change as a patch, with three lines of context
    around it, applied in the repository. Only the lines that changed are in it, never the whole file."""
    difference = list(difflib.unified_diff(before.splitlines(keepends=True), after.splitlines(keepends=True),
                                           fromfile=f"a/{path}", tofile=f"b/{path}"))
    if not difference:
        return command_of({"kind": "write", "path": path, "content": after})
    marker = "LEGOFLOW_" + hashlib.sha256("".join(difference).encode("utf-8")).hexdigest()[:8].upper()
    return f"patch -p1 <<'{marker}'\n" + "".join(difference) + f"{marker}"


async def replay(events: list[dict], environment, root: str, score, freshen=None, workdir: str | None = None,
                 clip_mode: str = "head") -> dict:
    """Apply the events again, score each state that changed in isolation, name the first that passed (confirmed
    on a fresh base when `freshen` gives one: it returns a new container's environment and its repository's root),
    and stop with a barrier at an event that cannot run. The replay starts from the tree's base commit, and the
    files the image left untracked there are kept out of every state. Commands run in `workdir`, the image's own
    working directory unless the trial's record says otherwise. With `score` None the replay only follows:
    the tree's states are named by their hash and never scored (`scored` is False), which is what a cut is checked
    with. `events` in the certificate are the events as they were applied, an edit as the write it became."""
    certificate: dict = {"schema": SCHEMA, "states": [], "first_pass": None, "certified_up_to": 0, "scored": score is not None,
                         "barrier": None, "confirmed": None, "confirmation": None, "observations": {}, "exit_codes": {},
                         "events": []}
    present = await probe.untracked(environment, root)
    certificate["base"] = (await git(environment, root, "rev-parse", "HEAD"))[1].strip() or "HEAD"   # where the replay started
    certificate["present"], certificate["workdir"] = present, workdir or root
    previous: str | None = None
    prev_hashes: dict[str, str] = {}
    for index, event in enumerate(events, start=1):
        try:
            event = await as_write(environment, root, event, workdir=workdir) if event.get("kind") == "edit" else event
            if event.get("kind") == "write":
                event = {**event, "path": relative(root, str(event["path"]))}
            command = command_of(event)
        except ValueError as failure:
            certificate["barrier"] = {"at": index, "reason": str(failure)}
            break
        certificate["events"].append(event)
        shown = await environment.exec(command=f"cd {shlex.quote(workdir or root)} && {command}", user="root", timeout_sec=600)
        certificate["certified_up_to"] = index
        effective_clip = "head_tail" if (clip_mode == "head_tail" or event.get("kind") in ("view_file", "str_replace")) else "head"
        certificate["observations"][index] = probe.bounded((shown.stdout or "") + (shown.stderr or ""), mode=effective_clip)
        certificate["exit_codes"][index] = shown.return_code
        state = await probe.source_state(environment, root, certificate["base"], present)
        if not state["changed"]:
            prev_hashes = {}
            previous = None
            continue                               # nothing new in the tree: no state to score
        fingerprint = hashlib.sha256(state["patch"].encode("utf-8")).hexdigest()
        if fingerprint == previous:
            continue                               # the tree is one already scored
        current_hashes = patch_section_hashes(state["patch"], state["files"])
        changed_order = list(state["files"]) + [name for name in prev_hashes if name not in current_hashes]
        step_files = [name for name in changed_order if prev_hashes.get(name) != current_hashes.get(name)]
        overwritten_set = set(state["overwritten"])
        step_overwrites = [name for name in step_files if name in overwritten_set]
        reward, note = (None, None) if score is None else await isolated_score(
            environment, root, score, state["patch"], present, base=certificate["base"],
        )
        certificate["states"].append({"index": index, "sha256": fingerprint, "files": state["files"],
                                      "overwrites": state["overwritten"], "step_files": step_files,
                                      "step_overwrites": step_overwrites, "reward": reward, "note": note})
        previous = fingerprint
        prev_hashes = current_hashes
        if reward == 1.0 and certificate["first_pass"] is None:
            certificate["first_pass"] = index
    certificate["confirmation_note"] = None
    if certificate["first_pass"] is not None and freshen is not None:
        try:
            fresh, fresh_root = freshen()         # a fresh container of the image: its environment and its repository
            again = await replay(events[:certificate["first_pass"]], fresh, fresh_root, score, clip_mode=clip_mode)
            certificate["confirmation"] = next((row["reward"] for row in again["states"]
                                                if row["index"] == certificate["first_pass"]), None)
        except Exception as failure:              # noqa: BLE001  (no fresh container: the confirmation is lost, not the certificate)
            certificate["confirmation_note"] = f"{type(failure).__name__}: {failure}"[:200]
        certificate["confirmed"] = None if certificate["confirmation"] is None else certificate["confirmation"] == 1.0
    return certificate
