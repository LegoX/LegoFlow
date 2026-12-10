#!/usr/bin/env python3
"""The lessons of a round, from the trials a certification certified: one line for each action that is to be taught.

    python3 scripts/make_lessons.py --job <certify job dir> --source handoff --sibling active \\
        --tokenizer <name or path> [--template <chat template>] [--cutoff 4096] [--out lessons.jsonl]

A certification (`certify_agent.py`) leaves `agent/lesson.json` in each trial: the lessons a rollout still teaches
and the history each keeps, every message of the history carrying the event it came from and who made it. This
writes, for each action that is to be taught, one line in the form `select_lessons.py` and `round_fork.py` read:

  {id, task, source, sibling, solver, target, target_event, target_actor, lesson, final,
   labels, content_sha256, certified, messages, tools}

`messages` is the task and the kept history up to and including that action, which is the last message; `target`
is its place among them. A continuation by a teacher teaches the teacher's actions only: what the student did
before is shown and supervises nothing. A solve by the student alone teaches the student's actions. `labels` is
how many tokens the action supervises once the window is cut, and `final` says whether the action is the last of
its lesson; the last action of the repair lesson is the one that reached the first passing state.

The source follows what happened, not the job: a trial the student solved by itself is the collector's whatever
the job was meant to collect; a handoff the teacher had to start itself, since its student kept no snapshot, is
the teacher's own repair and is inherited. A record with an error, nothing to teach, or a pass that did not come
again teaches nothing and is counted. Nothing is appended: the output is this job's lessons alone.

`--sibling` is the child whose collector made the lessons (`round_fork.py`): `active` for the student that is
being trained, `frozen` for the collector that never changed, `teacher_only` for the teacher's own repairs, which
every child inherits and which are therefore written once for each of the three.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import re
import sys
from pathlib import Path

SCHEMA = "legoflow.lesson.v1"
SUMMARY = "The lessons of a round: one line for each action a certification says is to be taught."
ROOT = Path(__file__).resolve().parent


def _load(name: str, folder: Path):
    spec = importlib.util.spec_from_file_location(name, folder / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(name, module)
    spec.loader.exec_module(module)
    return module


probe = _load("probe_agent", ROOT)
certify = _load("certify_agent", ROOT)
lesson_cut = _load("compact_lesson", ROOT)
SYSTEM = probe.SYSTEM
SYSTEM_FOUR_TOOL = probe.SYSTEM_FOUR_TOOL
TOOL_SCHEMA = probe.TOOLS
FOUR_TOOLS = probe.FOUR_TOOLS
SHELL, FINISH = TOOL_SCHEMA
windows = _load("decision_windows", ROOT.parent / "blocks" / "trainer" / "scripts")
qlora = _load("qlora_config", ROOT.parent / "blocks" / "trainer" / "scripts")
BLIND_DIR_RE = re.compile(r"(?:^|[\s;|&])cd\s+/(?:repo|workspace)\b|/(?:repo|workspace)(?:/|\s|$|;|&)")
TMP_WRITE_RE = re.compile(r"(?:>|>>|\btee\s+(?:-a\s+)?)\s*/tmp/|open\(\s*['\"]/tmp/")
MAX_EXTRA_READS = 2


def digest(messages: list[dict]) -> str:
    return hashlib.sha256(json.dumps(messages, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def source_of(record: dict, given: str) -> str:
    """A record's source by what happened in it."""
    if record.get("kind") == "probe":
        return "collector" if record.get("solver") == "student" else "inherited"   # whose work it was, as the record says
    if record.get("kind") == "handoff" and not record.get("continued"):
        return "inherited"                            # the teacher had to start the task itself
    return given


def taught_actor(record: dict) -> str:
    """Whose actions a record teaches: the teacher's when a teacher continued the student, else whoever the record
    says did the work."""
    return "teacher" if record.get("teacher_boundary") else str(record.get("solver") or "student")


def shown(messages: list[dict]) -> list[dict]:
    """The messages as the trainer reads them: without what only the cutting used."""
    return [{key: value for key, value in message.items() if key not in ("edited", "actor", "event", "overwrites", "tool")}
            for message in messages]


def messages_of(span: dict, messages: list[dict]) -> list[dict]:
    """The messages of one window in exact span order (including any non-contiguous pinned evidence)."""
    head = 1 + next((index for index, message in enumerate(messages) if message.get("role") == "user"), 0)
    picked: list[int] = []
    for entry in span["spans"]:
        if entry["role"] == "task":
            picked.extend(range(head))
        else:
            picked.append(int(entry["index"]))
    return [messages[idx] for idx in picked] if picked else messages[:head]


def write_training_records(selected: list[dict], out_path: Path, tokenizer, cutoff: int = 4096, *,
                           default_tools: list[dict] | None = None, overwrite: bool = True) -> dict:
    """Cut each selected lesson line to a training record (window or dense episode) and write JSONL (`lf.json`)."""
    records, rejected, labels = [], [], 0
    schema = default_tools if default_tools is not None else TOOL_SCHEMA
    for lesson in selected:
        tools_list = lesson.get("tools") or schema
        if "supervised_turns" in lesson:
            sup_set = {int(i) for i in lesson["supervised_turns"]}
            try:
                enc = windows.encode_dense_episode(
                    tokenizer, lesson["messages"], tools_list, cutoff_len=cutoff,
                    supervised_turns=sup_set, max_supervised_tokens=int(lesson.get("max_supervised_tokens") or 12000),
                )
            except ValueError as failure:
                rejected.append({"lesson": lesson["id"], "event": lesson.get("target_event"), "reason": str(failure)})
                continue
            labels += sum(1 for lab in enc["labels"] if lab != windows.IGNORE)
            kept_sup = [int(s["index"]) for s in enc["spans"] if s.get("supervised")]
            records.append({
                "messages": shown(windows.mapping_arguments(lesson["messages"])),
                "tools": tools_list,
                "supervised_turns": kept_sup,
                "max_supervised_tokens": int(lesson.get("max_supervised_tokens") or 12000),
            })
            continue
        target = int(lesson["target"])
        decision = windows.decide(tokenizer, lesson["messages"], tools_list, cutoff_len=cutoff, boundary=target)
        rejected += [{"lesson": lesson["id"], **item} for item in decision["rejected"]]
        if decision["rejected"] or len(decision["windows"]) != 1:
            continue
        window_ = decision["windows"][0]
        shown_messages = shown(windows.mapping_arguments(messages_of(window_, lesson["messages"])))
        wanted = shown(windows.mapping_arguments([lesson["messages"][target]]))[0]
        if windows.target_of(window_) != target or shown_messages[-1] != wanted:
            raise ValueError(f"the lesson {lesson['id']} did not become one record that ends in its own action")
        labels += sum(1 for label in window_["labels"] if label != windows.IGNORE)
        records.append({"messages": shown_messages, "tools": tools_list})
    if not records:
        raise ValueError(f"no lesson fits the window ({cutoff}): training would train on nothing")
    if overwrite or not out_path.exists():
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text("".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records), encoding="utf-8")
    return {"records": len(records), "labels": labels, "rejected": rejected}


def load_hf_tokenizer(tokenizer_spec: str, template_path: Path | None = None):
    """Load an AutoTokenizer supporting `repo@revision` specs and optional chat template overrides."""
    from transformers import AutoTokenizer  # the student's own tokenizer

    repo, revision = qlora.split_model_spec(tokenizer_spec)
    kwargs = {"revision": revision} if revision else {}
    tokenizer = AutoTokenizer.from_pretrained(repo, **kwargs)
    if template_path is not None:
        tokenizer.chat_template = template_path.read_text(encoding="utf-8")
    return tokenizer


def _event_num(event_id: object) -> int | None:
    text = str(event_id or "")
    if text.startswith("call-") and text[5:].isdigit():
        return int(text[5:])
    if text.startswith("e") and text[1:].isdigit():
        return int(text[1:])
    return int(text) if text.isdigit() else None


def _exit_code_of(certificate: dict, ev_num: int | None) -> int | None:
    if ev_num is None:
        return None
    codes = certificate.get("exit_codes") or {}
    return codes[ev_num] if ev_num in codes else codes.get(str(ev_num))


def _command_of_msg(message: dict) -> str:
    calls = message.get("tool_calls") or []
    if not calls or not isinstance(calls[0], dict):
        return ""
    fn = calls[0].get("function") or {}
    args = fn.get("arguments")
    if isinstance(args, dict):
        return str(args.get("command") or "")
    if isinstance(args, str):
        try:
            loaded = json.loads(args or "{}")
            return str(loaded.get("command") or "") if isinstance(loaded, dict) else ""
        except ValueError:
            return ""
    return ""


def _tool_name_of_msg(message: dict) -> str:
    calls = message.get("tool_calls") or []
    if not calls or not isinstance(calls[0], dict):
        return ""
    return str((calls[0].get("function") or {}).get("name") or "")


def _is_clean_read(message: dict, certificate: dict) -> bool:
    if message.get("edited"):
        return False
    name = _tool_name_of_msg(message)
    code = _exit_code_of(certificate, _event_num(message.get("event")))
    if name == "view_file":
        return code is None or code == 0
    cmd = _command_of_msg(message)
    if not cmd or BLIND_DIR_RE.search(cmd) or TMP_WRITE_RE.search(cmd):
        return False
    return code is None or code == 0


def _extra_read_events(record: dict, history: list[dict], actor: str,
                       required_nums: set[int], loc_finals: set[object]) -> set[object]:
    """Select up to `MAX_EXTRA_READS` clean pre-edit file reads closest before source edits."""
    certificate = record.get("certificate") or {}
    edit_positions = [idx for idx, m in enumerate(history) if m.get("role") == "assistant" and m.get("edited")]
    if not edit_positions:
        return set()
    candidates: list[tuple[int, int, object]] = []
    for idx, msg in enumerate(history):
        if msg.get("role") != "assistant" or msg.get("actor") != actor:
            continue
        ev_id = msg.get("event")
        ev_num = _event_num(ev_id)
        if ev_num in required_nums or ev_id in loc_finals or not _is_clean_read(msg, certificate):
            continue
        following_edits = [e_idx for e_idx in edit_positions if e_idx > idx]
        if not following_edits:
            continue
        candidates.append((following_edits[0] - idx, -idx, ev_id))
    candidates.sort()
    chosen: set[object] = set()
    for _, _, ev_id in candidates:
        if ev_id not in chosen:
            chosen.add(ev_id)
            if len(chosen) >= MAX_EXTRA_READS:
                break
    return chosen


def refresh_record(record: dict) -> dict:
    """Re-cut a confirmed certification record offline from its saved trial + trajectory (preserving unneeded drops)."""
    cert = record.get("certificate") or {}
    trial_raw = record.get("trial")
    if record.get("error") or cert.get("confirmed") is not True or not trial_raw or not Path(str(trial_raw)).is_dir():
        return record
    try:
        actions = certify.actions_of(Path(str(trial_raw)))
    except (OSError, ValueError, KeyError, TypeError):
        return record
    cert_norm = dict(cert)
    cert_norm["observations"] = {int(k): v for k, v in (cert.get("observations") or {}).items()}
    if cert.get("exit_codes") is not None:
        cert_norm["exit_codes"] = {int(k): v for k, v in (cert.get("exit_codes") or {}).items()}
    unneeded_ids = {str(item.get("id")) for item in (record.get("dropped") or [])
                    if isinstance(item, dict) and item.get("why") == lesson_cut.UNNEEDED}
    hist = certify.history_of(cert_norm, actions["actors"], thoughts=actions.get("thoughts"))
    finish_after, finish_actor = certify.finish_target(cert_norm, actions)
    report = lesson_cut.compact(
        hist, cert_norm, record.get("provenance") or {}, None,
        finish_after=finish_after, finish_actor=finish_actor, finish_thought=actions.get("finish_thought"),
        unneeded_ids=unneeded_ids,
    )
    return {**record, **{k: report[k] for k in ("lessons", "history", "kept", "dropped", "reason",
                                                "required_evidence", "reasoning_dropped")}}


def lines_of(record: dict, tokenizer, cutoff: int, source: str, sibling: str) -> list[dict]:
    """One line for each action of a certification's records that is to be taught; empty when it teaches nothing."""
    certificate = record.get("certificate") or {}
    if record.get("error") or not record.get("lessons") or certificate.get("confirmed") is not True:
        return []
    history, actor, lines = record.get("history") or [], taught_actor(record), []
    opening = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": str(record.get("instruction") or "")}]
    required_nums = {int(v) for v in (record.get("required_evidence") or {}).values() if isinstance(v, (int, str))}
    loc_finals = {taught["events"][-1] for taught in record["lessons"]
                  if taught.get("kind") == "localization" and taught.get("events")}
    extra_reads = _extra_read_events(record, history, actor, required_nums, loc_finals)
    for taught in record["lessons"]:
        wanted = set(taught["events"])
        kept = [message for message in history if message.get("event") in wanted]      # by the event's own id, never its place
        for position, message in enumerate(kept):
            if message.get("role") != "assistant" or message.get("actor") != actor:
                continue                              # shown, not taught: another actor's action, or a tool's answer
            if taught["kind"] == "finish":
                if message.get("event") != taught["events"][-1]:
                    continue                          # earlier shell turns are supervised by localization/repair alone
            elif not message.get("edited"):
                if not _is_clean_read(message, certificate):
                    continue
                ev_id = message.get("event")
                ev_num = _event_num(ev_id)
                is_loc_final = ev_id in loc_finals
                if not (ev_num in required_nums or is_loc_final or ev_id in extra_reads):
                    continue
            messages = opening + kept[:position + 1]
            decision = windows.decide(tokenizer, messages, TOOL_SCHEMA, cutoff, boundary=len(messages) - 1)
            if decision["rejected"] or len(decision["windows"]) != 1:
                continue
            labels = sum(1 for label in decision["windows"][0]["labels"] if label != windows.IGNORE)
            if not labels:
                continue
            kind = source_of(record, source)
            lines.append({"schema": SCHEMA, "id": f"{record['task']}:{kind}:{message['event']}", "task": record["task"],
                          "source": kind, "sibling": sibling, "solver": record.get("solver"), "labels": labels,
                          "target": len(messages) - 1, "target_event": message["event"], "target_actor": actor,
                          "lesson": taught["kind"], "final": message["event"] == taught["events"][-1],
                          "content_sha256": digest(messages), "certified": True, "messages": shown(messages), "tools": TOOL_SCHEMA})
    return lines


def _uses_four_tools(history: list[dict], record: dict) -> bool:
    if record.get("tool_set") == "four_tool":
        return True
    return any(_tool_name_of_msg(msg) in ("view_file", "str_replace") for msg in history if msg.get("role") == "assistant")


_FAIL_EXIT_RE = re.compile(r"\(exit status (?!0\))[1-9]\d*\)")
_FAIL_TEXT_RE = re.compile(r"\b(?:FAILED|AssertionError|Traceback)\b|\bERROR\b")
_GIT_REVERT_RE = re.compile(r"\bgit\s+(?:checkout|restore)\b")


def _is_dead_end_failed_edit(
    messages: list[dict], pos: int, edited_files: set[str],
    by_index: dict[int, dict], first_pass: object | None, ev_num: int | None,
) -> bool:
    """Return True iff every file in `edited_files` is later re-edited and a failure or rollback signal occurred."""
    if not edited_files:
        return False
    state = by_index.get(ev_num) if ev_num is not None else None
    has_failure = bool(
        state is not None and state.get("reward") == 0.0 and (first_pass is None or ev_num < int(first_pass))
    )
    uncovered = set(edited_files)
    for k in range(pos + 1, len(messages)):
        later = messages[k]
        if later.get("role") != "assistant":
            continue
        if later.get("edited"):
            uncovered -= set(later.get("edited") or [])
            if not uncovered:
                break
        elif _tool_name_of_msg(later) == "shell":
            cmd = _command_of_msg(later)
            if cmd and _GIT_REVERT_RE.search(cmd) and any(p in cmd or Path(p).name in cmd for p in edited_files):
                has_failure = True
            if cmd and certify.VERIFICATION_RE.search(cmd) and k + 1 < len(messages) and messages[k + 1].get("role") == "tool":
                obs = str(messages[k + 1].get("content") or "")
                if _FAIL_EXIT_RE.search(obs) or _FAIL_TEXT_RE.search(obs):
                    has_failure = True
    return not uncovered and has_failure


def _supervised_episode_turns(messages: list[dict], certificate: dict, actor: str, finish_event_id: object | None) -> list[int]:
    """Choose constructive assistant turn indices inside `messages` for `dense_episode` training:
    clean localization/reads, edits + recovery edits (plus immediately-preceding failed test diagnostic before recovery),
    and verified `finish`, while masking failed dead-end edits and error turns."""
    states = certificate.get("states") or []
    first_pass = certificate.get("first_pass")
    by_index = {int(s["index"]): s for s in states if isinstance(s, dict) and s.get("index") is not None}
    assistant_positions = [i for i, m in enumerate(messages) if m.get("role") == "assistant"]
    selected: set[int] = set()
    seen_failed_edit = False
    for pos in assistant_positions:
        msg = messages[pos]
        if msg.get("actor") != actor:
            continue
        ev_id = msg.get("event")
        if finish_event_id is not None and ev_id == finish_event_id:
            selected.add(pos)
            continue
        ev_num = _event_num(ev_id)
        if msg.get("edited"):
            edited_files = {str(p) for p in (msg.get("edited") or []) if p}
            is_failing_edit = _is_dead_end_failed_edit(messages, pos, edited_files, by_index, first_pass, ev_num)
            if is_failing_edit:
                seen_failed_edit = True
                continue          # dead-end failed edit stays in context, masked to -100
            selected.add(pos)
            seen_failed_edit = False
            continue
        name = _tool_name_of_msg(msg)
        if name == "view_file" and _is_clean_read(msg, certificate):
            selected.add(pos)
            continue
        if _is_clean_read(msg, certificate):
            selected.add(pos)
            continue
        # If a failed edit left the agent debugging via a failing test right before recovery, supervise the diagnostic test
        if seen_failed_edit and name == "shell":
            cmd = _command_of_msg(msg)
            if cmd and certify.VERIFICATION_RE.search(cmd) and not BLIND_DIR_RE.search(cmd):
                selected.add(pos)
    return sorted(selected)


def dense_episode_of(record: dict, tokenizer, cutoff: int, source: str, sibling: str, *,
                     max_supervised_tokens: int = 12000) -> list[dict]:
    """Encode a confirmed trajectory as one dense multi-turn episode lesson line (16K/24K mode)."""
    certificate = record.get("certificate") or {}
    if record.get("error") or not record.get("lessons") or certificate.get("confirmed") is not True:
        return []
    history = record.get("history") or []
    actor = taught_actor(record)
    use_four = _uses_four_tools(history, record)
    tools_list = FOUR_TOOLS if use_four else TOOL_SCHEMA
    sys_prompt = SYSTEM_FOUR_TOOL if use_four else SYSTEM
    opening = [{"role": "system", "content": sys_prompt}, {"role": "user", "content": str(record.get("instruction") or "")}]
    messages = shown(windows.mapping_arguments(opening + history))
    finish_lesson = next((taught for taught in record["lessons"] if taught.get("kind") == "finish" and taught.get("events")), None)
    finish_ev = finish_lesson["events"][-1] if finish_lesson else None
    sup_turns = _supervised_episode_turns(opening + history, certificate, actor, finish_ev)
    if not sup_turns:
        return []
    try:
        enc = windows.encode_dense_episode(
            tokenizer, messages, tools_list, cutoff_len=cutoff,
            supervised_turns=set(sup_turns), max_supervised_tokens=max_supervised_tokens,
        )
    except ValueError:
        return []
    kept_sup = [int(s["index"]) for s in enc["spans"] if s.get("supervised")]
    labels = sum(1 for v in enc["labels"] if v != windows.IGNORE)
    if not labels or not kept_sup:
        return []
    kind = source_of(record, source)
    return [{
        "schema": SCHEMA,
        "episode_mode": "dense_episode",
        "id": f"{record['task']}:{kind}:episode",
        "task": record["task"],
        "source": kind,
        "sibling": sibling,
        "solver": record.get("solver"),
        "labels": labels,
        "target": kept_sup[-1],
        "target_event": "episode",
        "target_actor": actor,
        "lesson": "repair",
        "final": True,
        "content_sha256": digest(messages),
        "certified": True,
        "supervised_turns": kept_sup,
        "max_supervised_tokens": max_supervised_tokens,
        "messages": messages,
        "tools": tools_list,
    }]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=SUMMARY)
    parser.add_argument("--job", type=Path, required=True, help="the certification job's directory")
    parser.add_argument("--source", choices=("collector", "handoff", "inherited"), required=True)
    parser.add_argument("--sibling", required=True, choices=("active", "frozen", "teacher_only"),
                        help="the child whose collector made these lessons")
    parser.add_argument("--tokenizer", required=True, help="the student's tokenizer, by name or path")
    parser.add_argument("--template", type=Path, help="the chat template the student is trained and served with, when it is not the tokenizer's own")
    parser.add_argument("--cutoff", type=int, default=4096)
    parser.add_argument("--episode-mode", choices=("window", "dense_episode"), default="window")
    parser.add_argument("--max-episode-labels", type=int, default=12000)
    parser.add_argument("--out", type=Path, help="where the lines are written (the default prints them)")
    args = parser.parse_args(argv if argv is not None else sys.argv[1:])
    try:
        tokenizer = load_hf_tokenizer(args.tokenizer, args.template)
        rendering = windows.from_transformers(tokenizer)
        records = [refresh_record(json.loads(path.read_text(encoding="utf-8"))) for path in sorted(args.job.glob("*/agent/lesson.json"))]
        if args.episode_mode == "dense_episode":
            made = [(record, dense_episode_of(record, rendering, args.cutoff, args.source, args.sibling,
                                               max_supervised_tokens=args.max_episode_labels))
                    for record in records]
        else:
            made = [(record, lines_of(record, rendering, args.cutoff, args.source, args.sibling)) for record in records]
    except ImportError as failure:
        print(f"ERROR: no tokenizer here ({failure}); run where transformers is installed", file=sys.stderr)
        return 2
    except (OSError, ValueError, KeyError, TypeError) as failure:
        print(f"ERROR: {failure}", file=sys.stderr)
        return 2
    lines = [line for _, lines_of_one in made for line in lines_of_one]
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text("".join(json.dumps(line, ensure_ascii=False) + "\n" for line in lines), encoding="utf-8")
    with_errors = [record for record, _ in made if record.get("error")]
    print(f"{len(lines)} actions from {sum(1 for _, one in made if one)} of {len(records)} certified trials "
          f"({len(with_errors)} with an error, {sum(1 for record, _ in made if not record.get('lessons'))} with nothing to teach, "
          f"{sum(1 for record, _ in made if (record.get('certificate') or {}).get('confirmed') is False)} whose pass did not come again)")
    if not records:
        return 2
    return 3 if len(with_errors) == len(records) else 0   # a certification in which every trial failed is a failed stage


if __name__ == "__main__":
    raise SystemExit(main())
