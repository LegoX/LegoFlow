#!/usr/bin/env python3
"""What the student is shown of a lesson, and what it is taught to say.

A lesson is a conversation: the task, what was read, an edit, what it showed. The Trainer sees token ids and, at
each position, whether the model should have produced that token. Only the action a window ends with is to be
produced. The system prompt, the tool schema, every tool result, another actor's earlier part (a student's prefix
before a teacher continued it) and the padding are input and nothing else. Private reasoning is not in a lesson to
begin with (`scripts/compact_lesson.py` leaves it out).

    decide(tokenizer, messages, tools, cutoff_len, boundary=None) -> {windows, rejected}

- `tokenizer.render(messages, tools, add_generation_prompt)` and `tokenizer.encode(text)` stand for the student's
  chat template and tokenizer (`from_transformers` adapts a Hugging Face tokenizer).
- `boundary` is the index of the first message of the part being taught; before it nothing is a target.
- A window is rendered on its own, as the trainer renders a record: the task (everything up to and including its
  first user turn, which a chat template needs) and then the longest run of messages that leads to the action and
  fits `cutoff_len` with it. The action's tokens, its end-of-turn terminator included, are labelled; everything
  else is -100. The run is found by rendering candidate windows, never a slice that does not start with the task,
  and it opens on a call: a tool result whose call fell out of the window is left out with it.
  A span's `index` is the message's place in the conversation the window was cut from, whatever the window left out.
- An action that does not fit beside the task is rejected (`TOO_LONG`). So is one whose evidence fell out
  (`NO_EVIDENCE`): a file the action overwrites must have been shown by a call whose result is in the window, and
  a file it makes anew must at least be named by a call or by the task's statement. What an action writes is taken
  from the `edited` list a lesson's history carries beside the call, else from a `write_file` call, else from the
  redirects of a shell command; which of those files were there before is the `overwrites` list beside it.
  shortcut: a command that edits without a redirect (a stream editor, a copy, a move, a patch) is not read as
  writing; such an action skips the evidence check.

`collate(windows, pad_id)` pads windows to one length; padding is masked and labelled -100.
"""

from __future__ import annotations

import json
import re
from pathlib import PurePosixPath

SCHEMA = "legoflow.decision_window.v1"
TOO_LONG = "the action does not fit the window"
NO_EVIDENCE = "the window lost the evidence the action needs"
IGNORE = -100


def mapping_arguments(messages: list[dict]) -> list[dict]:
    """The messages with every tool call's arguments as a mapping. The student's chat template reads them as one
    (`arguments|items`), so an argument given as a JSON string, the shape an API answers in, could not be rendered:
    each is parsed; one that is neither a mapping nor JSON is refused."""
    copied = []
    for message in messages:
        calls = message.get("tool_calls") or []
        if calls:
            message = {**message, "tool_calls": [{**call, "function": {**(call.get("function") or {}), "arguments": _mapping(call)}}
                                                 for call in calls if isinstance(call, dict)]}
        copied.append(message)
    return copied


def _mapping(call: dict):
    arguments = (call.get("function") or {}).get("arguments")
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments or "{}")
        except ValueError as failure:
            raise ValueError(f"a tool call's arguments are neither a mapping nor JSON: {arguments[:80]!r}") from failure
    if not isinstance(arguments, dict):
        raise ValueError(f"a tool call's arguments are neither a mapping nor JSON: {arguments!r}")
    return arguments


def from_transformers(tokenizer, enable_thinking: bool = False):
    """The student's own template and tokenizer, as Hugging Face gives them."""
    vocab = tokenizer.get_vocab() if hasattr(tokenizer, "get_vocab") else {}
    im_end = tokenizer.convert_tokens_to_ids("<|im_end|>") if "<|im_end|>" in vocab and hasattr(tokenizer, "convert_tokens_to_ids") else None
    eos_id_value = im_end if isinstance(im_end, int) and im_end >= 0 else getattr(tokenizer, "eos_token_id", None)
    pad_id_value = getattr(tokenizer, "pad_token_id", None)
    if pad_id_value is None:
        pad_id_value = getattr(tokenizer, "eos_token_id", None)

    class Rendered:
        pad_id = pad_id_value
        eos_id = eos_id_value

        def render(self, messages: list[dict], tools: list[dict] | None = None, add_generation_prompt: bool = False) -> str:
            prepared = mapping_arguments(messages)
            try:
                return tokenizer.apply_chat_template(
                    prepared, tools=tools, tokenize=False,
                    add_generation_prompt=add_generation_prompt,
                    enable_thinking=enable_thinking,
                )
            except TypeError:
                return tokenizer.apply_chat_template(
                    prepared, tools=tools, tokenize=False,
                    add_generation_prompt=add_generation_prompt,
                )

        def encode(self, text: str) -> list[int]:
            return list(tokenizer.encode(text, add_special_tokens=False))

    return Rendered()


def event_of(message: dict) -> str:
    """The name a lesson gives a message: its tool call's id, else its position's tool id, else a dash."""
    calls = message.get("tool_calls") or []
    return str((calls[0].get("id") if calls and isinstance(calls[0], dict) else None) or message.get("tool_call_id") or "-")


def targets_of(message: dict) -> list[dict]:
    return [call.get("function") or {} for call in message.get("tool_calls") or [] if isinstance(call, dict)]


REDIRECTS = re.compile(r"(?:^|[\s;&|])(?:>>|>)\s*([^\s;&|<>]+)")     # `> file`, `>> file`; never `2>&1`
TEE = re.compile(r"\btee\s+(?:-a\s+)?([^\s;&|]+)")
CD_RE = re.compile(r"(?:^|[;&|\n])\s*cd\s+([^\s;&|\"']+)")
GENERIC_PATH_PARTS = {
    "src", "lib", "app", "pkg", "cmd", "internal", "include", "bin", "core",
    "test", "tests", "spec", "specs", "types", "type", "index", "main", "init",
    "mod", "util", "utils", "common", "base", "helpers", "helper", "config",
    "plugin", "plugins", "wrapper", "wrappers", "server", "client", "api",
}


def overwritten_by(message: dict) -> list[str]:
    """The files an action writes that were there before it (as the lesson's history knows from the tree); when the
    lesson does not say, every file it writes is taken to have been there."""
    said = message.get("overwrites")
    return sorted({str(path) for path in said}) if isinstance(said, list) else edited_by(message)


def _parsed_arguments(function: dict) -> dict | str:
    arguments = function.get("arguments")
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments or "{}")
        except ValueError:
            return arguments
    return arguments if isinstance(arguments, dict) else {}


def edited_by(message: dict) -> list[str]:
    """The files an action writes: said beside the call (`edited`, as a lesson's history says it), else read from a
    `write_file` call or from the shell redirects of a `shell` call. A redirect into a device is no file."""
    said = message.get("edited")
    if isinstance(said, list):
        return sorted({str(path) for path in said})
    paths = []
    for function in targets_of(message):
        arguments = _parsed_arguments(function)
        if not isinstance(arguments, dict):
            continue
        if function.get("name") in ("write_file", "str_replace") and arguments.get("path"):
            paths.append(str(arguments["path"]))
        if function.get("name") == "shell" and arguments.get("command"):
            command = str(arguments["command"])
            paths += REDIRECTS.findall(command) + TEE.findall(command)
    return sorted({path for path in paths
                   if not path.startswith(("/dev/", "/tmp/")) and not path.isdigit() and "$" not in path})


def named(window: list[dict], before: int, path: str) -> bool:
    """Whether the window shows a path: a call before the target named it or its output named it, and the result
    of that call is inside the window too. A call whose result fell out shows nothing, and neither does a path
    merely named by a later call."""
    parts = PurePosixPath(path).parts
    splits = [("/".join(parts[:idx]), "/".join(parts[idx:])) for idx in range(1, len(parts))]
    for index in range(before - 1):
        message, following = window[index], window[index + 1]
        if message.get("role") != "assistant" or following.get("role") != "tool":
            continue
        arg_texts: list[str] = []
        for function in targets_of(message):
            parsed = _parsed_arguments(function)
            if isinstance(parsed, dict):
                arg_texts.extend(str(value) for value in parsed.values())
            else:
                arg_texts.append(str(parsed))
        out_text = str(following.get("content") or "")
        if any(path in text for text in arg_texts) or path in out_text:
            return True
        cds = [match.rstrip("/") for text in arg_texts for match in CD_RE.findall(text)]
        for dir_part, rest in splits:
            if any(cd == dir_part or cd.endswith("/" + dir_part) for cd in cds) \
                    and (any(rest in text for text in arg_texts) or rest in out_text):
                return True
            if any(dir_part in text for text in arg_texts) \
                    and re.search(rf"(?<![A-Za-z0-9_./-]){re.escape(rest)}(?![A-Za-z0-9_.-])", out_text):
                return True
    return False


def in_task(task: list[dict], path: str) -> bool:
    """Whether the task's statement names a path or every distinctive stem of a newly created file path."""
    texts = [str(message.get("content") or "") for message in task]
    if any(path in text for text in texts):
        return True
    stems = [
        base for seg in PurePosixPath(path).parts
        for base in (seg.split(".", 1)[0].strip("_"),)
        if len(base) >= 3 and base.lower() not in GENERIC_PATH_PARTS
    ]
    if not stems:
        return False
    joined = "\n".join(texts)
    return all(re.search(rf"(?<![A-Za-z0-9]){re.escape(stem)}(?![A-Za-z0-9])", joined, flags=re.IGNORECASE)
               for stem in stems)


def opening(messages: list[dict]) -> list[dict]:
    """The task as the student is shown it: everything up to and including the first user turn."""
    end = next((index for index, message in enumerate(messages) if message.get("role") == "user"), 0)
    return messages[:end + 1]


def _first_mismatch(left: list[int], right: list[int]) -> int | None:
    limit = min(len(left), len(right))
    for pos in range(limit):
        if left[pos] != right[pos]:
            return pos
    return limit if len(left) != len(right) else None


def build(tokenizer, window: list[dict], tools: list[dict], origin: list[int] | None = None,
          mask_history: bool = True, supervised_turns: set[int] | None = None) -> dict:
    """Token ids, labels and the message-to-token spans of one window, rendered on its own.

    Uses `add_generation_prompt=True` before each assistant turn so prompt-supplied generation headers
    and empty thinking prefills are masked as -100, and trims any trailing formatting newline after
    `eos_id` from supervised labels.
    """
    head = len(opening(window))
    origin = origin or list(range(len(window)))
    input_ids = tokenizer.encode(tokenizer.render(window, tools, add_generation_prompt=False))
    head_len = len(tokenizer.encode(tokenizer.render(window[:head], tools, add_generation_prompt=False)))
    spans = [{"index": origin[0], "in_window": 0, "role": "task", "start": 0, "end": head_len, "event": "task",
              "supervised": False}]
    eos_id = getattr(tokenizer, "eos_id", None)
    labels = [IGNORE] * len(input_ids)
    prev_end = head_len
    for index, message in enumerate(window):
        if index < head:
            continue
        role = str(message.get("role"))
        done_ids = tokenizer.encode(tokenizer.render(window[:index + 1], tools, add_generation_prompt=False))
        if input_ids[:len(done_ids)] != done_ids:
            diff = _first_mismatch(input_ids[:len(done_ids)], done_ids)
            raise ValueError(f"chat template prefix mismatch at message {index} token {diff}")
        if role == "assistant":
            prompt_ids = tokenizer.encode(tokenizer.render(window[:index], tools, add_generation_prompt=True))
            if input_ids[:len(prompt_ids)] != prompt_ids:
                diff = _first_mismatch(input_ids[:len(prompt_ids)], prompt_ids)
                raise ValueError(f"generation prompt mismatch before message {index} token {diff}")
            start = len(prompt_ids)
            end = len(done_ids)
            label_end = end
            if eos_id is not None:
                for pos in range(end - 1, start - 1, -1):
                    if input_ids[pos] == eos_id:
                        label_end = pos + 1
                        break
            supervised = (index in supervised_turns) if supervised_turns is not None else ((index == len(window) - 1) if mask_history else True)
            if supervised:
                labels[start:label_end] = input_ids[start:label_end]
            spans.append({"index": origin[index], "in_window": index, "role": role, "start": start, "end": end,
                          "label_end": label_end, "event": event_of(message), "supervised": supervised})
        else:
            start = prev_end
            end = len(done_ids)
            spans.append({"index": origin[index], "in_window": index, "role": role, "start": start, "end": end,
                          "event": event_of(message), "supervised": False})
        prev_end = end
    return {"schema": SCHEMA, "input_ids": input_ids, "labels": labels, "spans": spans}


def encode_record(tokenizer, messages: list[dict], tools: list[dict] | None, cutoff_len: int,
                  mask_history: bool = True, *, supervised_turns: list[int] | set[int] | None = None) -> dict:
    """Encode a full SFT record with native template parity and left-to-right truncation up to `cutoff_len`."""
    sup_set = {int(i) for i in supervised_turns} if supervised_turns is not None else None
    built = build(tokenizer, messages, tools or [], mask_history=mask_history, supervised_turns=sup_set)
    if len(built["input_ids"]) <= cutoff_len:
        return built
    if mask_history:
        raise ValueError(f"record exceeds cutoff_len={cutoff_len} ({len(built['input_ids'])} tokens)")
    return {
        "schema": SCHEMA,
        "input_ids": built["input_ids"][:cutoff_len],
        "labels": built["labels"][:cutoff_len],
        "spans": [span for span in built["spans"] if span["start"] < cutoff_len],
        "truncated": True,
    }


def encode_dense_episode(tokenizer, messages: list[dict], tools: list[dict] | None, cutoff_len: int,
                         supervised_turns: set[int], max_supervised_tokens: int = 12000) -> dict:
    """Encode a full certified multi-turn episode up to `cutoff_len` without splitting XML tags and cap labels."""
    tools_list = tools or []
    messages = mapping_arguments(messages)
    head = len(opening(messages))
    # Binary-search longest prefix ending at a complete turn boundary that fits within cutoff_len.
    kept_len = len(messages)
    truncated = False
    if len(tokenizer.encode(tokenizer.render(messages, tools_list, add_generation_prompt=False))) > cutoff_len:
        valid_ends = [i + 1 for i in range(head, len(messages))
                      if messages[i].get("role") in ("tool", "assistant")
                      and not (i + 1 < len(messages) and messages[i].get("role") == "assistant" and messages[i + 1].get("role") == "tool")]
        lo, hi = 0, len(valid_ends) - 1
        best = 0
        while lo <= hi:
            mid = (lo + hi) // 2
            end_i = valid_ends[mid]
            if len(tokenizer.encode(tokenizer.render(messages[:end_i], tools_list, add_generation_prompt=False))) <= cutoff_len:
                best = end_i
                lo = mid + 1
            else:
                hi = mid - 1
        if best <= head:
            raise ValueError(f"dense episode exceeds cutoff_len={cutoff_len} before first supervised turn")
        kept_len = best
        truncated = True
    kept_messages = messages[:kept_len]
    kept_sup = {int(i) for i in supervised_turns if int(i) < kept_len}
    built = build(tokenizer, kept_messages, tools_list, mask_history=False, supervised_turns=kept_sup)
    # Enforce per-episode supervised token cap by unmasking earliest non-edit/non-finish turns first.
    labels = list(built["labels"])
    spans = [dict(s) for s in built["spans"]]
    total_sup = sum(1 for v in labels if v != IGNORE)
    if total_sup > max_supervised_tokens:
        # Priority for trimming: earliest non-edited reads before edits, always preserving final supervised turn.
        sup_spans = [s for s in spans if s.get("supervised")]
        if sup_spans:
            last_idx = sup_spans[-1]["index"]
            trimmable = sorted(
                (s for s in sup_spans if s["index"] != last_idx),
                key=lambda s: (bool(kept_messages[s["index"]].get("edited")), int(s["index"])),
            )
            for s in trimmable:
                if total_sup <= max_supervised_tokens:
                    break
                start, end = int(s["start"]), int(s.get("label_end", s["end"]))
                removed = sum(1 for v in labels[start:end] if v != IGNORE)
                labels[start:end] = [IGNORE] * (end - start)
                s["supervised"] = False
                total_sup -= removed
    return {**built, "labels": labels, "spans": spans, "truncated": truncated}


def target_of(window: dict) -> int | None:
    """Where the action a window teaches sat in the conversation it was cut from."""
    return next((span["index"] for span in window["spans"] if span["supervised"]), None)


def decide(tokenizer, messages: list[dict], tools: list[dict], cutoff_len: int, boundary: int | None = None) -> dict:
    """A window for every action of the part being taught, or the reason it was refused."""
    windows_, rejected = [], []
    task = opening(messages)

    def fits(candidate: list[dict]) -> bool:
        return len(tokenizer.encode(tokenizer.render(candidate, tools))) <= cutoff_len

    def missing_paths(candidate: list[dict], target_msg: dict, overwritten: set[str]) -> list[str]:
        return [path for path in edited_by(target_msg)
                if not named(candidate, len(candidate) - 1, path) and (path in overwritten or not in_task(task, path))]

    def pin_and_fit(index: int, message: dict, initial_low: int, overwritten: set[str],
                    missing: list[str]) -> tuple[list[dict], list[int]] | None:
        pin_starts: list[int] = []
        search_limit = initial_low
        # Allow one refinement pass in case adding pinned evidence evicts another file's read near `initial_low`.
        for _ in range(2):
            pairs = [k for k in range(len(task), search_limit - 1)
                     if messages[k].get("role") == "assistant" and messages[k + 1].get("role") == "tool" and k not in pin_starts]
            added = False
            for path in missing:
                chosen_k = next((k for k in pairs if named([messages[k], messages[k + 1], message], 2, path)
                                 and fits(task + [messages[k], messages[k + 1], message])), None)
                if chosen_k is None:
                    return None
                if chosen_k not in pin_starts:
                    pin_starts.append(chosen_k)
                    added = True
            if not added and not pin_starts:
                return None
            pin_starts.sort()
            pinned = [messages[i] for k in pin_starts for i in (k, k + 1)]
            pinned_origin = [i for k in pin_starts for i in (k, k + 1)]
            if not fits(task + pinned + [message]):
                return None
            lo2, hi2 = pin_starts[-1] + 2, index
            while lo2 < hi2:
                mid = (lo2 + hi2) // 2
                lo2, hi2 = (lo2, mid) if fits(task + pinned + messages[mid:index + 1]) else (mid + 1, hi2)
            lo2 = next((place for place in range(lo2, index + 1) if messages[place].get("role") == "assistant"), index)
            cand = task + pinned + messages[lo2:index + 1]
            orig = list(range(len(task))) + pinned_origin + list(range(lo2, index + 1))
            missing = missing_paths(cand, message, overwritten)
            if not missing:
                return cand, orig
            search_limit = lo2
        return None

    for index, message in enumerate(messages):
        if message.get("role") != "assistant" or index < len(task) or (boundary is not None and index < boundary):
            continue
        if not fits(task + [message]):
            rejected.append({"event": event_of(message), "reason": TOO_LONG})
            continue
        low, high = len(task), index                  # the earliest message that still fits with the action
        while low < high:                            # a longer run never renders shorter, so a search works
            middle = (low + high) // 2
            low, high = (low, middle) if fits(task + messages[middle:index + 1]) else (middle + 1, high)
        low = next((place for place in range(low, index + 1) if messages[place].get("role") == "assistant"), index + 1)
        window = task + messages[low:index + 1]      # a run opens on a call: a result alone is an answer before any question
        origin = list(range(len(task))) + list(range(low, index + 1))
        overwritten = set(overwritten_by(message))
        missing = missing_paths(window, message, overwritten)
        if missing:
            recovered = pin_and_fit(index, message, low, overwritten, missing)
            if recovered is None:
                rejected.append({"event": event_of(message), "reason": NO_EVIDENCE, "paths": missing})
                continue
            window, origin = recovered
        windows_.append(build(tokenizer, window, tools, origin))
    return {"schema": SCHEMA, "windows": windows_, "rejected": rejected}


def collate(windows_: list[dict], pad_id: int) -> list[dict]:
    """Windows padded to one length; the padding is masked and labelled -100."""
    width = max((len(window["input_ids"]) for window in windows_), default=0)
    return [{"input_ids": window["input_ids"] + [pad_id] * (width - len(window["input_ids"])),
             "labels": window["labels"] + [IGNORE] * (width - len(window["labels"])),
             "attention_mask": [1] * len(window["input_ids"]) + [0] * (width - len(window["input_ids"]))}
            for window in windows_]
