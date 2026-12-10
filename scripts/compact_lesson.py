#!/usr/bin/env python3
"""What a rollout still teaches once what it did not need is cut out.

A solved rollout is long: it searches, reads what turns out to matter, reads what does not, repairs, and talks
about it afterwards. From a rollout's public history, the certificate of its replay (`scripts/replay_protocol.py`)
and the provenance verdict on its fix (`scripts/sft_record_provenance.py`), this makes at most two lessons:

- `localization`: from the start to the search that exposed the path the repair edits;
- `repair`: from that search through the reads of the path and the edits up to the first state that passed.

The `history` a lesson emits holds the calls as the student's harness makes them (its shell tool and its finish),
each assistant turn saying beside it the files that call edited.

Everything after the first pass is cut. A read in between is dropped only when a replay of what remains shows the
same observations and reaches the same passing state; without a replayer nothing in between is dropped. The
model's reasoning is never part of a lesson, and a fix that was taken rather than written, or a pass that changed
nothing, gives none.

    compact(history, certificate, provenance, replayer=None) -> report (legoflow.lesson.v1)

A history entry is one event: {id, index, actor, replay: {kind, command | path and content}, observation, edited:
[paths it changed], reasoning}. `replayer(events)` replays neutral events in a fresh container and returns a
certificate. `scripts/decision_windows.py` (in the Trainer) renders the lesson's `history` for the student.
"""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

CD_RE = re.compile(r"(?:^|[;&|\n])\s*cd\s+([^\s;&|\"']+)")

SCHEMA = "legoflow.lesson.v1"
_PROTOCOL = importlib.util.spec_from_file_location("replay_protocol", Path(__file__).with_name("replay_protocol.py"))
assert _PROTOCOL is not None and _PROTOCOL.loader is not None
protocol = importlib.util.module_from_spec(_PROTOCOL)
sys.modules.setdefault(_PROTOCOL.name, protocol)
_PROTOCOL.loader.exec_module(protocol)            # the one way an event becomes a command
command_of = protocol.command_of
AFTER_PASS = "after the first pass"
UNNEEDED = "a read nothing later needed"


def reproduces(again: dict, kept: list[dict], passing: str | None) -> bool:
    """Whether a replay of the kept events shows each of them the same observation and ends in the same passing
    state. A replay that only follows (`scored` False) names the states by their hash; one that scores must have
    found the pass itself."""
    if passing is None or (again.get("scored", True) and again.get("first_pass") is None):
        return False
    for position, event in enumerate(kept, start=1):
        if again["observations"].get(position) != event["observation"]:
            return False
    last = again["states"][-1] if again.get("states") else None       # the tree the kept events end in, not one passed on the way
    return last is not None and last["sha256"] == passing and (not again.get("scored", True) or last["reward"] == 1.0)


def compact(history: list[dict], certificate: dict, provenance: dict, replayer=None, *,
            finish_after: int | None = None, finish_actor: str | None = None,
            finish_thought: str | None = None, unneeded_ids: set[str] | None = None) -> dict:
    """The lessons a rollout still teaches, with what was kept and why the rest went."""
    report: dict = {"schema": SCHEMA, "lessons": [], "kept": [], "dropped": [], "history": [],
                    "required_evidence": {}, "reason": None, "reasoning_dropped": 0}
    first = certificate.get("first_pass")
    if provenance.get("leaked"):
        report["reason"] = "the fix was taken, not written: nothing to teach"
        return report
    if provenance.get("noop") or first is None:
        report["reason"] = "no state passed with a change: nothing to teach"
        return report
    events = sorted((event for event in history if isinstance(event, dict) and isinstance(event.get("index"), int)),
                    key=lambda event: event["index"])
    if [event["index"] for event in events] != list(range(1, len(events) + 1)):
        raise ValueError("a history's events are numbered 1, 2, 3 ... with no gap")
    if first > len(events):
        raise ValueError(f"the certificate's first pass is at event {first}; the history has {len(events)}")
    regressed_after = [int(state.get("index") or 0) for state in certificate.get("states", [])
                       if int(state.get("index") or 0) > first and state.get("reward") != 1.0]
    effective_finish = (finish_after if finish_after is not None and first <= finish_after <= len(events)
                        and not any(idx <= finish_after for idx in regressed_after) else None)
    cutoff = effective_finish if effective_finish is not None else first
    report["dropped"] += [{"id": event["id"], "why": AFTER_PASS} for event in events if event["index"] > cutoff]
    kept = [event for event in events if event["index"] <= first]
    post_checks = [event for event in events if first < event["index"] <= cutoff] if effective_finish is not None else []
    edited = sorted({path for state in certificate.get("states", []) if state.get("index", 0) <= first
                     for path in state.get("files") or []})
    passing = next((state.get("sha256") for state in certificate.get("states", []) if state.get("index") == first), None)

    def touches(event: dict, path: str) -> bool:
        """Whether an event named an edited path: in its structured target path, command, or observation."""
        obs = str(event.get("observation") or "")
        rep = event.get("replay") or {}
        cmd = str(rep.get("command") or "")
        rep_path = str(rep.get("path") or "")
        if rep_path and (rep_path == path or rep_path.endswith("/" + path) or path.endswith("/" + rep_path)):
            return True
        if path in obs or path in cmd or path in rep_path:
            return True
        parts = Path(path).parts
        cds = [match.rstrip("/") for match in CD_RE.findall(cmd)]
        for idx in range(1, len(parts)):
            dir_part, rest = "/".join(parts[:idx]), "/".join(parts[idx:])
            if any(cd == dir_part or cd.endswith("/" + dir_part) for cd in cds) and (rest in cmd or rest in obs):
                return True
            if dir_part in cmd and re.search(rf"(?<![A-Za-z0-9_./-]){re.escape(rest)}(?![A-Za-z0-9_.-])", obs):
                return True
        return False

    for path in edited:                              # the first event that showed each edited path
        shown = next((event["index"] for event in kept if touches(event, path)), None)
        if shown is not None:
            report["required_evidence"][path] = shown
    required = set(report["required_evidence"].values())
    for event in list(kept):
        if event["index"] in required or event.get("edited") or any(touches(event, path) for path in edited):
            continue                                 # a read of a file later edited is evidence too: an edit presupposes it
        if unneeded_ids is not None and str(event.get("id")) in unneeded_ids:
            kept = [other for other in kept if other is not event]
            report["dropped"].insert(0, {"id": event["id"], "why": UNNEEDED})
            continue
        if replayer is None:
            continue                                 # nothing in between is dropped without a replay
        trial = [other for other in kept if other is not event]
        try:
            again = replayer([other["replay"] for other in trial])
        except Exception:                          # noqa: BLE001  (a replay that cannot be had proves nothing: the read stays)
            continue
        if reproduces(again, trial, passing):
            kept = trial
            report["dropped"].insert(0, {"id": event["id"], "why": UNNEEDED})
    first_edit = min((event["index"] for event in kept if event.get("edited")), default=None)
    repair_start = min([first_edit, *required]) if first_edit is not None else min(required, default=kept[0]["index"])
    loc_candidates = [idx for idx in required if first_edit is None or idx < first_edit]
    loc_end = (max(loc_candidates) if loc_candidates
               else (kept[0]["index"] if first_edit is None or kept[0]["index"] < first_edit else None))
    loc_events = [event for event in kept if loc_end is not None and event["index"] <= loc_end]
    repair_events = [event for event in kept if event["index"] >= repair_start]
    for kind, chosen in (("localization", loc_events), ("repair", repair_events)):
        if chosen:
            report["lessons"].append({"kind": kind, "events": [event["id"] for event in chosen],
                                      "actors": sorted({str(event.get("actor")) for event in chosen})})
    emitted_events = kept + post_checks
    report["kept"] = [event["id"] for event in emitted_events]
    for event in emitted_events:                     # the public history only: the call, and what it showed
        if event.get("reasoning"):
            report["reasoning_dropped"] += 1
        # The student's harness has a shell tool and a finish: a write is taught as the command that writes.
        # The arguments are a mapping, which is what a chat template reads and a trainer's reader takes as well.
        call = str(event["id"]) if str(event["id"]).startswith("call-") else f"call-{event['id']}"   # the call's own id
        rep = event.get("replay") or {}
        if rep.get("kind") in ("view_file", "str_replace"):
            fn_name = str(rep["kind"])
            fn_args = {k: v for k, v in rep.items() if k != "kind" and v is not None}
        else:
            fn_name = "shell"
            fn_args = {"command": command_of(rep)}
        assistant = {"role": "assistant",
                     "tool_calls": [{"id": call, "type": "function",
                                     "function": {"name": fn_name, "arguments": fn_args}}],
                     "actor": str(event.get("actor") or "teacher"), "event": event["id"]}
        if isinstance(event.get("thought"), str) and event["thought"].strip():
            assistant["content"] = event["thought"].strip()
        if event.get("edited"):
            assistant["edited"] = list(event["edited"])         # what that call changed, for the window builder
            if event.get("overwrites") is not None:
                assistant["overwrites"] = list(event["overwrites"])  # empty list marks a newly created file
        report["history"] += [assistant,
                              {"role": "tool", "tool_call_id": call, "content": str(event.get("observation") or ""),
                               "event": event["id"]}]
    if effective_finish is not None:
        finish_id = "call-finish"
        actor = finish_actor or str((post_checks[-1] if post_checks else kept[-1]).get("actor") or "teacher")
        finish_assistant = {
            "role": "assistant",
            "tool_calls": [{"id": finish_id, "type": "function",
                            "function": {"name": "finish", "arguments": {}}}],
            "actor": actor,
            "event": finish_id,
        }
        if isinstance(finish_thought, str) and finish_thought.strip():
            finish_assistant["content"] = finish_thought.strip()
        report["history"].append(finish_assistant)
        finish_prefix = repair_events + post_checks
        report["lessons"].append({
            "kind": "finish",
            "events": [event["id"] for event in finish_prefix] + [finish_id],
            "actors": sorted({str(event.get("actor")) for event in finish_prefix} | {actor}),
        })
    return report
