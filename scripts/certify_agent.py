#!/usr/bin/env python3
"""The Harbor agent that certifies a finished trial and cuts what it still teaches, in a container of the task's image.

A solved rollout is long, and a trial gives one verdict, at its end. This agent applies a trial's actions again
(`replay_protocol.py`), names the first state that passed the task's tests, applies the actions up to there once more
from the base of the tree to see that it passes again, cuts everything after that state, and drops a read nothing
later needed when a replay of what remains shows the same observations and ends in the same passing state
(`compact_lesson.py`). No model is called.

    PYTHONPATH=<repository>/scripts EVAL_CONFIG=<profile> bash blocks/evaluator/scripts/start.sh

`certify_map` gives each task, by name, the trial to certify: a task-to-trial mapping, or the record a map writer
leaves with that mapping under `tasks`. A trial's actions come from its own record:
  - a handoff (`agent/handoff.json`): the calls that ran, the student's up to its first real edit and then the
    teacher's; the record names the probe trial the student's part comes from;
  - a probe (`agent/probe.json`): the calls that ran, the student's;
  - any other scaffold: its transcript's tool calls (`replay_tokens.py`): a shell command, a file written, an edit,
    and a barrier for a tool no replay can follow. The scaffold's own read and search tools are translated into the
    shell command that shows the same thing, so that what they showed is part of the lesson.
Commands run where the trial's record says its commands started, else in the image's working directory.
The trial the agent writes holds `agent/lesson.json`: the certificate, the lessons cut from it with the history each
keeps, what was dropped and why, who solved the task, and the provenance verdict on the fix. A trial that cannot be
certified leaves the record with its reason. `scripts/make_lessons.py` turns these records into the lessons of a round.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
import re
import shlex
import sys
from pathlib import Path

try:
    from harbor.agents.base import BaseAgent
except ImportError:                                  # a host that only reads certifications has no Harbor
    BaseAgent = object                                # type: ignore[misc,assignment]

logger = logging.getLogger(__name__)


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(f"{name}.py"))
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(name, module)
    spec.loader.exec_module(module)
    return module


replay = _load("replay_agent")                       # the task's tests, run where Harbor's verifier runs them
progress, provenance = replay.progress, replay.container.progress.provenance
protocol = _load("replay_protocol")                  # the certificate
probe_tools = protocol.probe
lesson = _load("compact_lesson")                     # what a certificate still teaches
handoff = _load("handoff_agent")                     # the way a map is read, shared with the teacher's agent
read_map = handoff.read_map


CERTIFY_MODES = ("full", "terminal_patch", "sequence_check")


def _replay_event(event: dict) -> dict | None:
    """Turn one executed `probe.json`/`handoff.json` call event into a replay event dict, or None."""
    tool = str(event.get("tool") or "").strip()
    args = event.get("arguments") if isinstance(event.get("arguments"), dict) else {}
    if tool == "view_file" and str(args.get("path") or "").strip():
        return {
            "kind": "view_file",
            "path": str(args["path"]),
            **({"start_line": int(args["start_line"])} if args.get("start_line") is not None else {}),
            **({"end_line": int(args["end_line"])} if args.get("end_line") is not None else {}),
        }
    if tool == "str_replace" and str(args.get("path") or "").strip() and "old_str" in args:
        return {
            "kind": "str_replace",
            "path": str(args["path"]),
            "old_str": str(args.get("old_str") or ""),
            "new_str": str(args.get("new_str") or ""),
        }
    cmd = str(event.get("command") or "").strip()
    return {"kind": "shell", "command": cmd} if cmd else None


def _provenance_call(event: dict, idx: int) -> dict:
    """Build a structured provenance call record for an executed probe/handoff event."""
    tool = str(event.get("tool") or "").strip()
    args = event.get("arguments") if isinstance(event.get("arguments"), dict) else {}
    if tool == "str_replace":
        return {"id": f"call-{idx}", "name": "str_replace", "parameters": dict(args), "writes": True}
    if tool == "view_file":
        return {"id": f"call-{idx}", "name": "view_file", "parameters": dict(args), "writes": False}
    cmd = str(event.get("command") or "")
    return {"id": f"call-{idx}", "name": "bash", "parameters": {"command": cmd},
            **({"writes": True} if provenance.call_writes_file("bash", {"command": cmd}) else {})}


def ran(record: dict, up_to: int | None = None) -> list[dict]:
    """The calls of a probe's or a handoff's record that ran, up to call `up_to` when it is given."""
    return [event for event in record.get("events") or [] if isinstance(event, dict) and event.get("executed")
            and _replay_event(event) is not None and (up_to is None or int(event.get("call") or 0) <= up_to)]


def quoted(value: object) -> str:
    return shlex.quote(str(value))


def events_of(calls: list[dict]) -> list[dict]:
    """A transcript's tool calls as neutral events, in order: a shell command run again (a read too, since what it
    showed is part of a lesson), a file written whole, an edit, a scaffold's read, search or listing as the shell
    command that shows the same thing, and a barrier for a tool no replay can follow. A call the scaffold refused
    is no event."""
    events: list[dict] = []
    for call in calls:
        if call.get("failed"):
            continue
        name = (call.get("name") or "").lower()
        parameters = call.get("parameters") if isinstance(call.get("parameters"), dict) else {}
        command = parameters.get("command")
        path = parameters.get("file_path") or parameters.get("path")
        if name in provenance.SHELL_TOOL_NAMES and isinstance(command, str) and command.strip():
            events.append({"kind": "shell", "command": command})
        elif name in ("edit", "multiedit"):
            edits = parameters.get("edits") if name == "multiedit" else None
            events += [{"kind": "edit", "path": edit.get("file_path"), "old": edit.get("old_string"), "new": edit.get("new_string"),
                        "replace_all": bool(edit.get("replace_all"))}
                       for edit in (edits or [parameters]) if isinstance(edit, dict)]
        elif name == "write" and path:
            events.append({"kind": "write", "path": path, "content": parameters.get("content")})
        elif name == "read" and path:
            offset, limit = parameters.get("offset"), parameters.get("limit")
            lines = f" | sed -n '{int(offset)},{int(offset) + int(limit) - 1}p'" if offset and limit else ""
            events.append({"kind": "shell", "command": f"cat -n {quoted(path)}{lines}"})
        elif name == "grep" and parameters.get("pattern"):
            options = ["grep", "-rn"] + (["-l"] if parameters.get("output_mode") == "files_with_matches" else [])
            options += [f"--include={quoted(parameters['glob'])}"] if parameters.get("glob") else []
            events.append({"kind": "shell", "command": " ".join([*options, "-e", quoted(parameters["pattern"]), "--", quoted(path or ".")])})
        elif name == "glob" and parameters.get("pattern"):
            events.append({"kind": "shell", "command": f"find {quoted(path or '.')} -name {quoted(str(parameters['pattern']).rsplit('/', 1)[-1])}"})
        elif name in progress.FILE_TOOLS or call.get("writes"):
            events.append({"kind": "barrier", "tool": call.get("name")})
    return events


def finish_position(record: dict) -> int | None:
    """Count executed shell commands before an observed `finish` call, or None when absent."""
    count = 0
    for event in record.get("events") or []:
        if not isinstance(event, dict):
            continue
        if event.get("tool") == "finish" or event.get("note") == "finish":
            return count
        if event.get("executed") and str(event.get("command") or "").strip():
            count += 1
    return None


VERIFICATION_RE = re.compile(
    r"(?:^|[;&|(\s])(?:\S*/)?(?:python(?:3(?:\.\d+)?)?\s+(?:-m\s+(?:pytest|unittest)|\S*test\S*\.py\b|\S+\.py\b|-c\b)|"
    r"pytest|py\.test|nosetests|tox|go\s+test|cargo\s+(?:test|check)|(?:npm|pnpm|yarn)\s+test|mvn\s+test|rspec|"
    r"(?:npx\s+)?(?:jest|vitest|mocha|tsc)|ctest|ninja|make(?:\s+\S+)?|node\s+\S+)\b"
)


def _exit_code(exit_codes: dict, idx: int) -> int | None:
    if idx in exit_codes:
        return exit_codes[idx]
    return exit_codes.get(str(idx))


def _match_thoughts(record: dict, trial: Path, up_to: int | None = None) -> tuple[list[str | None], str | None]:
    events = ran(record, up_to=up_to)
    traj = probe_tools.trajectory_thoughts(trial)
    traj_pos = 0
    matched: list[str | None] = []
    for event in events:
        if isinstance(event.get("thought"), str) and event["thought"].strip():
            matched.append(event["thought"].strip())
            continue
        ev_tool = str(event.get("tool") or "shell")
        if ev_tool in ("view_file", "str_replace"):
            key_val = json.dumps(event.get("arguments") or {}, sort_keys=True)
            match_kind = ev_tool
        else:
            key_val = str(event.get("command") or "").strip()
            match_kind = "shell"
        thought = None
        for idx in range(traj_pos, len(traj)):
            t_kind, t_cmd, t_thought = traj[idx]
            if t_kind == match_kind and t_cmd == key_val:
                thought = t_thought
                traj_pos = idx + 1
                break
        matched.append(thought)
    finish_thought: str | None = None
    for event in record.get("events") or []:
        if isinstance(event, dict) and (event.get("tool") == "finish" or event.get("note") == "finish") \
                and isinstance(event.get("thought"), str) and event["thought"].strip():
            finish_thought = event["thought"].strip()
    if finish_thought is None:
        for t_kind, _t_cmd, t_thought in reversed(traj):
            if t_kind == "finish":
                finish_thought = t_thought
                break
    return matched, finish_thought


def finish_target(certificate: dict, actions: dict) -> tuple[int | None, str | None]:
    """Select the post-pass position for `finish({})` supervision: observed finish or verified post-edit check."""
    first = certificate.get("first_pass")
    if certificate.get("confirmed") is not True or first is None:
        return None, None
    first = int(first)
    states = certificate.get("states") or []
    mutated = {int(state.get("index") or 0) for state in states if int(state.get("index") or 0) > first}
    regressed = {int(state.get("index") or 0) for state in states
                 if int(state.get("index") or 0) > first and state.get("reward") != 1.0}
    first_regress = min(regressed, default=None)
    observed = actions.get("finish_after")
    if observed is not None and first <= int(observed) <= len(certificate["events"]) \
            and (first_regress is None or int(observed) < first_regress):
        return int(observed), actions.get("finish_actor") or actions.get("solver")
    exit_codes = certificate.get("exit_codes") or {}
    actors = actions.get("actors") or []
    last_pass = max([first, *[int(state.get("index") or 0) for state in states
                               if int(state.get("index") or 0) > first and state.get("reward") == 1.0
                               and (first_regress is None or int(state.get("index") or 0) < first_regress)]])
    limit = min(first_regress - 1, len(certificate["events"])) if first_regress is not None else len(certificate["events"])
    for idx in range(last_pass + 1, limit + 1):
        if idx in mutated:
            break
        ev = certificate["events"][idx - 1]
        if ev.get("kind") == "shell" and VERIFICATION_RE.search(str(ev.get("command") or "")) and _exit_code(exit_codes, idx) == 0:
            return idx, actors[idx - 1] if idx <= len(actors) else actions.get("solver")
    return None, None


def _terminal_patch_path(trial: Path) -> Path | None:
    snap = trial / "agent" / "snapshot" / "terminal.patch"
    if snap.is_file():
        return snap
    pred = trial / "artifacts" / "predict_patch.diff"
    return pred if pred.is_file() else None


def actions_of(trial: Path) -> dict:
    """A trial's actions as neutral events, who made each, where the teacher's part begins (None when there is none),
    the commands when they come from a probe's or a handoff's record (None when they come from a transcript the
    provenance verdict reads by itself), what kind of trial it was, whether a teacher continued the student's work,
    and where its commands started."""
    handoff_record, probe_record = trial / "agent" / "handoff.json", trial / "agent" / "probe.json"
    if handoff_record.is_file():
        record = json.loads(handoff_record.read_text(encoding="utf-8"))
        ran_events: list[dict] = []
        thoughts: list[str | None] = []
        probed: dict | None = None
        student_finish_thought: str | None = None
        continued = bool(record.get("continued") and (record.get("snapshot") or {}).get("trial"))
        if continued:
            probe_trial = Path(str(record["snapshot"]["trial"]))
            probed = json.loads((probe_trial / "agent" / "probe.json").read_text(encoding="utf-8"))
            snap_call = int((record.get("snapshot") or {}).get("call") or (probed.get("snapshot") or {}).get("call") or 0)
            ran_events += ran(probed, up_to=snap_call)
            s_thoughts, student_finish_thought = _match_thoughts(probed, probe_trial, up_to=snap_call)
            thoughts += s_thoughts
        boundary = len(ran_events)
        h_ran = ran(record)
        ran_events += h_ran
        h_thoughts, handoff_finish_thought = _match_thoughts(record, trial)
        thoughts += h_thoughts
        teacher = bool(h_ran)
        obs = finish_position(record) if teacher else (finish_position(probed) if probed else None)
        finish_after = (boundary + obs) if (obs is not None and teacher) else obs
        finish_actor = "teacher" if (obs is not None and teacher) else ("student" if obs is not None else None)
        finish_thought = handoff_finish_thought if teacher else student_finish_thought
        events = [ev for raw in ran_events if (ev := _replay_event(raw)) is not None]
        prov_calls = [_provenance_call(raw, i) for i, raw in enumerate(ran_events, start=1)]
        commands = [protocol.command_of(ev) for ev in events]
        return {"events": events,
                "actors": ["student"] * boundary + ["teacher"] * (len(events) - boundary),
                "thoughts": thoughts, "provenance_calls": prov_calls,
                "clip_mode": str(record.get("clip_mode") or (probed or {}).get("clip_mode") or "head"),
                "terminal_patch_path": _terminal_patch_path(trial),
                "boundary": boundary if (continued and teacher) else None, "commands": commands, "kind": "handoff",
                "continued": continued, "solver": "student" if (continued and not teacher) else "teacher",
                "workdir": None, "finish_after": finish_after, "finish_actor": finish_actor,
                "finish_thought": finish_thought}
    if probe_record.is_file():
        record = json.loads(probe_record.read_text(encoding="utf-8"))
        ran_events = ran(record)
        events = [ev for raw in ran_events if (ev := _replay_event(raw)) is not None]
        prov_calls = [_provenance_call(raw, i) for i, raw in enumerate(ran_events, start=1)]
        commands = [protocol.command_of(ev) for ev in events]
        thoughts, finish_thought = _match_thoughts(record, trial)
        actor = str(record.get("actor") or "student")        # a teacher works in the same harness, and says so
        return {"events": events, "actors": [actor] * len(events),
                "thoughts": thoughts, "provenance_calls": prov_calls,
                "clip_mode": str(record.get("clip_mode") or "head"),
                "terminal_patch_path": _terminal_patch_path(trial),
                "boundary": None, "commands": commands, "kind": "probe", "continued": False, "solver": actor,
                "workdir": record.get("workdir"), "finish_after": finish_position(record), "finish_actor": actor,
                "finish_thought": finish_thought}
    events = events_of(progress.calls_with_tokens(trial))
    return {"events": events, "actors": ["teacher"] * len(events), "thoughts": [None] * len(events),
            "provenance_calls": None, "clip_mode": "head", "terminal_patch_path": _terminal_patch_path(trial),
            "boundary": None, "commands": None, "kind": "transcript",
            "continued": False, "solver": "teacher", "workdir": None, "finish_after": None, "finish_actor": None,
            "finish_thought": None}


def history_of(certificate: dict, actors: list[str], thoughts: list[str | None] | None = None) -> list[dict]:
    """The history a lesson is cut from: one entry an event as it was applied, with what it showed, what it changed
    and which of the changed files existed before."""
    changed = {state["index"]: state.get("step_files", state["files"]) for state in certificate["states"]}
    overwrites = {state["index"]: state.get("step_overwrites", state.get("overwrites", [])) for state in certificate["states"]}
    return [{"id": f"call-{index}", "index": index, "actor": actors[index - 1] if index <= len(actors) else "teacher",
             "replay": event, "observation": certificate["observations"].get(index), "edited": changed.get(index, []),
             "overwrites": overwrites.get(index, []), "reasoning": None,
             "thought": thoughts[index - 1] if thoughts and index <= len(thoughts) else None}
            for index, event in enumerate(certificate["events"], start=1)]


def provenance_of(trial: Path, commands: list[str] | None = None,
                  provenance_calls: list[dict] | None = None,
                  patch_path: Path | None = None) -> dict:
    """Whether the trial's fix was written rather than taken, and changed something: what a lesson needs of the
    provenance verdict. A probe's or a handoff's trial has no transcript the verdict reads, so its commands are
    given and judged as the calls they were."""
    verdict = provenance.trial_integrity(trial, None)
    layout = str(verdict.get("layout") or "harbor-base")
    problems = list(verdict.get("problems") or [])
    if (provenance_calls is not None or commands is not None) and verdict.get("solved"):
        calls = provenance_calls if provenance_calls is not None else [
            {"id": f"call-{number}", "name": "bash", "parameters": {"command": command},
             **({"writes": True} if provenance.call_writes_file("bash", {"command": command}) else {})}
            for number, command in enumerate(commands or [], start=1)
        ]
        final = patch_path or _terminal_patch_path(trial)
        problems = provenance.integrity(calls, final.read_text(errors="replace") if (final and final.is_file()) else None, "",
                                        task=verdict.get("task") or "", layout=layout)
    return {"leaked": "leaked_solution" in problems, "noop": "noop_solve" in problems, "problems": problems,
            "solved": verdict.get("solved"), "layout": layout}


def _backward_matching_first_pass(states: list[dict]) -> int | None:
    """Return earliest state index of the contiguous trailing suffix matching the terminal state's sha256."""
    if not states:
        return None
    target_sha = states[-1].get("sha256")
    earliest = int(states[-1]["index"])
    for state in reversed(states[:-1]):
        if state.get("sha256") != target_sha:
            break
        earliest = int(state["index"])
    return earliest


class CertifyAgent(BaseAgent):                       # type: ignore[misc,valid-type]
    """Harbor agent that certifies a finished trial of its task and cuts its lessons; writes `agent/lesson.json`."""

    _mode = "full"

    @staticmethod
    def name() -> str:
        return "certify"

    def __init__(self, logs_dir: Path, model_name: str | None = None, certify_map: str | None = None,
                 certify_cut: int | bool = 1, certify_mode: str = "full", **kwargs):
        if BaseAgent is object:
            self.logs_dir, self.model_name = logs_dir, model_name
        else:
            super().__init__(logs_dir=logs_dir, model_name=model_name, **kwargs)
        if not certify_map:
            raise ValueError("certify_map: the JSON file that gives each task the trial it certifies")
        if str(certify_mode) not in CERTIFY_MODES:
            raise ValueError(f"unsupported certify_mode {certify_mode!r}; want one of {CERTIFY_MODES}")
        self._cut, self._mode = bool(int(certify_cut)), str(certify_mode)
        self._map_path, self._map_error, self._trials = certify_map, None, {}
        try:
            self._trials = read_map(certify_map)
        except (OSError, ValueError) as failure:
            self._map_error = f"{type(failure).__name__}: the map {certify_map} cannot be read: {failure}"

    def version(self) -> str:
        return "1.0.0"

    async def setup(self, environment) -> None:
        return None

    def _trial_for(self, task: str) -> Path:
        named = self._trials.get(task)
        if named is None:
            raise ValueError(f"no trial to certify for task {task!r} in the map {self._map_path}")
        trial = Path(str(named))                     # a path in the map may be relative to the map
        if not trial.is_absolute():
            trial = Path(self._map_path).resolve().parent / trial
        if not (trial / "agent").is_dir():
            raise FileNotFoundError(f"the trial to certify for task {task!r} is not at {trial}: no agent directory")
        return trial

    async def run(self, instruction: str, environment, context) -> None:
        """Certify the task's trial and write the record, whatever went wrong."""
        record: dict = {"task": None, "trial": None, "instruction": instruction, "certificate": None, "provenance": None,
                        "kind": None, "continued": None, "solver": None, "teacher_boundary": None, "lessons": [],
                        "history": [], "kept": [], "dropped": [], "reason": None, "error": self._map_error}
        try:
            config = json.loads((self.logs_dir.parent / "config.json").read_text(encoding="utf-8"))
            task_dir = Path(config["task"]["path"])
            multiplier = float(config.get("timeout_multiplier") or 1)
            record["task"] = str((config.get("task") or {}).get("name") or task_dir.name)
            trial = self._trial_for(task_dir.name)
            actions = actions_of(trial)
            if not actions["events"]:
                raise ValueError("the trial ran no action that a replay can follow")
            shown = await environment.exec(command="pwd", user="root")     # an absolute path, as the backend needs
            if shown.return_code != 0 or not (shown.stdout or "").strip():
                raise RuntimeError("the container names no working directory")
            workdir = actions["workdir"] or (shown.stdout or "").strip()
            root = await replay.container.repository(environment, (shown.stdout or "").strip())
            record.update(trial=str(trial), kind=actions["kind"], continued=actions["continued"], solver=actions["solver"],
                          teacher_boundary=actions["boundary"], workdir=workdir)
            timeout_sec = replay.test_timeout(task_dir, multiplier)

            async def score(where) -> tuple[float | None, str | None]:
                reward, _, note = await replay.container.score(where, task_dir, "certify", timeout_sec)
                return reward, note

            events, actors = actions["events"], actions["actors"]
            clip_mode = str(actions.get("clip_mode") or "head")
            mode = getattr(self, "_mode", "full")
            record["certify_mode"] = mode
            patch_path = actions.get("terminal_patch_path")
            prov = provenance_of(trial, actions["commands"], provenance_calls=actions.get("provenance_calls"), patch_path=patch_path)
            record["provenance"] = prov

            replayer_for_cut = None
            if mode == "terminal_patch":
                base_sha = (await protocol.git(environment, root, "rev-parse", "HEAD"))[1].strip() or "HEAD"
                present = await probe_tools.untracked(environment, root)
                base_reward, base_note = await protocol.isolated_score(environment, root, score, "", present, base=base_sha)
                certificate = await protocol.replay(events, environment, root, None, workdir=workdir, clip_mode=clip_mode)
                term_patch_text = (patch_path.read_text(encoding="utf-8", errors="replace")
                                   if (patch_path is not None and patch_path.is_file()) else "")
                if not term_patch_text.strip() and certificate["states"]:
                    term_patch_text = (await probe_tools.source_state(environment, root, certificate["base"], certificate["present"]))["patch"]
                term_reward, term_note = (None, "empty terminal patch")
                if term_patch_text.strip():
                    await protocol.reset(environment, root, certificate["base"], certificate["present"])
                    await protocol.put(environment, protocol.STATE_PATCH, term_patch_text)
                    apply_code, _, apply_err = await protocol.git(environment, root, "apply", "--whitespace=nowarn", protocol.STATE_PATCH)
                    if apply_code == 0:
                        term_reward, term_note = await protocol.isolated_score(environment, root, score, term_patch_text,
                                                                               certificate["present"], base=certificate["base"])
                    else:
                        term_reward, term_note = (0.0, f"terminal patch failed to apply: {apply_err.strip()[:200]}")
                certificate.update(mode="terminal_patch", base_reward=base_reward, base_note=base_note,
                                   terminal_reward=term_reward, terminal_note=term_note, confirmation=term_reward)
                passed = (base_reward != 1.0) and (term_reward == 1.0) and (not prov.get("leaked")) and (not prov.get("noop"))
                certificate["confirmed"] = bool(passed)
                certificate["confirmation_from"] = "fresh container terminal_patch check (base fail + patch pass)"
                if passed and certificate["states"]:
                    first_pass = _backward_matching_first_pass(certificate["states"])
                    certificate["first_pass"] = first_pass
                    for row in certificate["states"]:
                        if row["index"] == first_pass:
                            row["reward"] = 1.0
            elif mode == "sequence_check":
                prior = trial / "agent" / "lesson.json"
                up_to = None
                if prior.is_file():
                    try:
                        up_to = json.loads(prior.read_text(encoding="utf-8")).get("certificate", {}).get("first_pass")
                    except (OSError, ValueError):
                        up_to = None
                target_events = events[:int(up_to)] if up_to else events
                certificate = await protocol.replay(target_events, environment, root, None, workdir=workdir, clip_mode=clip_mode)
                final_patch = (await probe_tools.source_state(environment, root, certificate["base"], certificate["present"]))["patch"]
                seq_reward, seq_note = await protocol.isolated_score(environment, root, score, final_patch,
                                                                     certificate["present"], base=certificate["base"])
                certificate.update(mode="sequence_check", confirmation=seq_reward, confirmation_note=seq_note,
                                   confirmed=(seq_reward == 1.0 and not prov.get("leaked") and not prov.get("noop")),
                                   confirmation_from="fresh container full action-sequence replay")
                if certificate["confirmed"] and certificate["states"]:
                    first_pass = _backward_matching_first_pass(certificate["states"])
                    certificate["first_pass"] = first_pass
                    for row in certificate["states"]:
                        if row["index"] == first_pass:
                            row["reward"] = 1.0
            else:
                certificate = await protocol.replay(events, environment, root, score, workdir=workdir, clip_mode=clip_mode)
                if certificate["first_pass"] is not None:
                    passing = certificate["events"][:certificate["first_pass"]]
                    await protocol.reset(environment, root, certificate["base"], certificate["present"])   # applied once more from the base
                    again = await protocol.replay(passing, environment, root, score, workdir=workdir, clip_mode=clip_mode)
                    certificate["confirmation"] = next((row["reward"] for row in again["states"] if row["index"] == certificate["first_pass"]), None)
                    certificate["confirmed"] = certificate["confirmation"] == 1.0
                    certificate["confirmation_from"] = "the same container, its tree put back to the base it started from"
                    loop = asyncio.get_running_loop()

                    def replayer(trial_events: list[dict]) -> dict:
                        """A cut checked in this container: what remains is applied again from the base, and only followed."""
                        asyncio.run_coroutine_threadsafe(protocol.reset(environment, root, certificate["base"], certificate["present"]), loop).result()
                        return asyncio.run_coroutine_threadsafe(
                            protocol.replay(trial_events, environment, root, None, workdir=workdir, clip_mode=clip_mode), loop).result()

                    replayer_for_cut = replayer if self._cut else None

            record["certificate"] = certificate
            if certificate["first_pass"] is not None:
                finish_after, finish_actor = finish_target(certificate, actions)
                report = await asyncio.to_thread(
                    lesson.compact,
                    history_of(certificate, actors, thoughts=actions.get("thoughts")),
                    certificate,
                    prov,
                    replayer_for_cut,
                    finish_after=finish_after,
                    finish_actor=finish_actor,
                    finish_thought=actions.get("finish_thought"),
                )
                await protocol.reset(environment, root, certificate["base"], certificate["present"])
                record.update({key: report[key] for key in ("lessons", "history", "kept", "dropped", "reason", "required_evidence",
                                                            "reasoning_dropped")})
        except Exception as failure:                  # the record is written in either case
            logger.warning("task %s cannot be certified: %s: %s", record["task"], type(failure).__name__, failure, exc_info=True)
            record["error"] = f"{type(failure).__name__}: {failure}"
        try:
            path = self.logs_dir / "lesson.json"
            if getattr(environment, "is_mounted", False):
                path.touch()
            path.write_text(json.dumps(record, indent=1), encoding="utf-8")
        except OSError as failure:
            logger.error("the record of task %s could not be written: %s", record["task"], failure)
