#!/usr/bin/env python3
"""The Harbor agent that probes a student: a few calls, each one written down.

Before a small model is trusted inside a harness it has to learn from, it is asked to make a real edit through the
same proxy, with one shell tool and a finish, for a few calls. This agent runs that probe in the container Harbor
starts for the trial:

    PYTHONPATH=<repository>/scripts harbor run --path <task links> --agent-import-path probe_agent:ProbeAgent \\
        --ak probe_base_url=http://127.0.0.1:4101/v1 --ak probe_model=<served name> [--ak probe_max_calls=6] ...

Every call is one event: attempted (the request was sent), then whether it parsed and ran, and whether it changed
the source. The attempt goes on until the model calls finish or its calls are used up; the first real edit is kept
as a snapshot when it happens, and the model is left to finish the task itself, so that a solve by the model alone
is a solve. `probe_stop_at_edit` makes it stop at that first edit instead. A legal edit is a schema-valid call that ran and left a change in the repository outside the grader's
and the agent's own directories; editing a log earns none, and so does what running the code or the tests leaves
behind (`__pycache__`, a test cache, `node_modules`, a compiled file). What the student staged or committed counts as well as
what it left in the working tree, and binary files are carried in the snapshot. The first legal edit is kept as a
snapshot (`agent/snapshot/call-<k>.patch`, the whole change from the commit the container started at, and
`history.json`, the public conversation up to there), and the attempt stops there: it is the state a teacher can
continue from, and Harbor's verifier then scores the tree as it scores any trial. Without an edit the probe stops
after its last call. The trial writes `agent/probe.json`. Nothing the grader says reaches the public history,
since the probe ends before the grader runs; nor does the model's own reasoning. Commands run where the image's
working directory is, as the harness the model is later used in runs them, and every request carries the route of
the trial's own trajectory log, so that the proxy writes each trial's requests under that trial.

Of several calls in one reply only the first is run, and only it is kept in the history. A model's answer is
waited for off the event loop, so the other trials of the job go on meanwhile. `probe_api_key_env` names the
environment variable that holds the key; the key itself is never an argument.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shlex
import time
import urllib.error
import urllib.request
from pathlib import Path

try:
    from harbor.agents.base import BaseAgent
except ImportError:                                  # a host that only tests the probe has no Harbor
    BaseAgent = object                                # type: ignore[misc,assignment]

logger = logging.getLogger(__name__)
TOOLS = [
    {"type": "function", "function": {"name": "shell", "description": "Run one shell command in the repository and show its output.",
                                       "parameters": {"type": "object", "properties": {"command": {"type": "string"}},
                                                      "required": ["command"]}}},
    {"type": "function", "function": {"name": "finish", "description": "End the attempt.",
                                       "parameters": {"type": "object", "properties": {}, "required": []}}},
]
SYSTEM = "You are fixing one issue in a repository. Use the shell tool to read files and to edit them. When the work is done, call finish."
OUTPUT_CAP = 8000                                    # characters kept of one observation
DEFAULT_MAX_TOKENS = 4096                            # output budget per reply (fits multi-line edit heredocs)
NOT_SOURCE = ("/logs/", "/tests/", "/solution/", "/tmp/", ".git/")   # the grader's and the agent's own places
LEAVINGS = {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", "node_modules"}     # what running code leaves behind
THINKING = re.compile(r"<think>.*?(</think>|$)", re.S)
TOOL_MARKUP_RE = re.compile(r"<tool_call>.*|</?function[^>]*>.*|</?parameter[^>]*>.*", re.S)


def is_source(name: str) -> bool:
    """Whether a changed path is the repository's own source: outside the grader's and the agent's own places, and
    not what running the code or the tests leaves behind anywhere in the tree. A test run that only writes its
    cache is no edit."""
    return not name.startswith(NOT_SOURCE) and not LEAVINGS.intersection(f"/{name}/".split("/")) \
        and not name.endswith((".pyc", ".pyo"))


def bounded(text: str) -> str:
    """An observation as the model sees it: its start, and a line saying the rest was cut."""
    text = (text or "").strip()
    if not text:
        return "(no output)"
    if len(text) <= OUTPUT_CAP:
        return text
    return text[:OUTPUT_CAP] + "\n... (the rest of the output was cut)"


def _post(base_url: str, body: dict, key: str | None, route: str = "") -> dict:
    """One request to the model, blocking: it runs in a thread of its own."""
    request = urllib.request.Request(f"{base_url.rstrip('/')}/chat/completions", data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json",
                                              **({"Authorization": f"Bearer {key}"} if key else {}),
                                              **({"x-trajectory-output-path": route} if route else {})})
    with urllib.request.urlopen(request, timeout=600) as response:
        return json.loads(response.read())


def trajectory_route(logs_dir: Path) -> str:
    """Where the proxy's logger writes this trial's requests: its job and its trial, as the scaffold agents route
    theirs. Without the route every request of a job lands in one shared file."""
    try:
        from harbor.agents.custom.trajectory_routing import trajectory_output_route
        return trajectory_output_route(Path(logs_dir), "litellm-trajectory.jsonl")
    except ImportError:                                  # a host that only tests the probe has no Harbor
        resolved = Path(logs_dir).resolve()
        return f"{resolved.parent.parent.name}/{resolved.parent.name}" if resolved.name == "agent" else ""


def http_transport(base_url: str, model: str, key: str | None, thinking: bool, route: str = "",
                   max_tokens: int = DEFAULT_MAX_TOKENS):
    """The model behind an OpenAI-compatible endpoint, as the block's proxy serves it."""
    async def transport(messages: list[dict], tools: list[dict]) -> dict:
        body = {"model": model, "messages": messages, "tools": tools, "temperature": 0.0, "max_tokens": int(max_tokens),
                **({} if thinking else {"chat_template_kwargs": {"enable_thinking": False}})}
        try:
            reply = await asyncio.to_thread(_post, base_url, body, key, route)   # never on the loop the other trials run on
            message = reply["choices"][0]["message"]
        except (urllib.error.URLError, OSError, TimeoutError, KeyError, IndexError, TypeError, ValueError) as failure:
            raise ConnectionError(f"the endpoint answered nothing usable: {failure}") from failure
        return message | {"_usage": reply.get("usage")}

    return transport


def parse_call(message: dict) -> tuple[str | None, dict | None, str | None]:
    """The first tool the model called and its arguments, or why the call cannot be run."""
    calls = [call for call in message.get("tool_calls") or [] if isinstance(call, dict)]
    if not calls:
        return None, None, "the model called no tool"
    function = calls[0].get("function") if isinstance(calls[0].get("function"), dict) else {}
    try:
        arguments = json.loads(function.get("arguments") or "{}")
    except (ValueError, TypeError):
        return None, None, f"the call's arguments are not JSON: {str(function.get('arguments'))[:120]!r}"
    if not isinstance(arguments, dict):
        return None, None, "the call's arguments are not an object"
    return str(function.get("name") or ""), arguments, None


def said(message: dict) -> str | None:
    """What the model said out loud, its reasoning left out."""
    return THINKING.sub("", str(message.get("content") or "")).strip() or None


def _clip_thought(text: str, max_chars: int, *, from_end: bool = False) -> str | None:
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if not text:
        return None
    if len(text) <= max_chars:
        return text
    if not from_end:
        prefix = text[:max_chars]
        for sep in ("\n", ". ", "! ", "? "):
            cut = prefix.rfind(sep)
            if cut >= max_chars // 2:
                return prefix[:cut + (1 if sep != "\n" else 0)].rstrip()
        cut = prefix.rfind(" ")
        return (prefix[:cut] if cut > max_chars // 2 else prefix).rstrip()
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", text) if s.strip()]
    kept: list[str] = []
    for sent in reversed(sentences):
        candidate = f"{sent} {' '.join(kept)}".strip() if kept else sent
        if len(candidate) <= max_chars:
            kept.append(sent)
        elif not kept:
            tail = sent[-max_chars:]
            cut = tail.find(" ")
            return (tail[cut + 1:] if 0 < cut < len(tail) // 2 else tail).strip() or None
        else:
            break
    return " ".join(reversed(kept)).strip() or None


def concise_thought(message: dict, max_chars: int = 400) -> str | None:
    """Bounded visible action-planning thought from a model message (`content` else concluding `reasoning_content`)."""
    content_raw = TOOL_MARKUP_RE.sub("", THINKING.sub("", str(message.get("content") or ""))).strip()
    if content_raw:
        return _clip_thought(content_raw, max_chars, from_end=False)
    reasoning_raw = TOOL_MARKUP_RE.sub("", THINKING.sub("", str(message.get("reasoning_content") or ""))).strip()
    if not reasoning_raw:
        return None
    paras = [p.strip() for p in re.split(r"\n\s*\n", reasoning_raw) if p.strip()]
    if not paras:
        return None
    return _clip_thought(paras[-1], max_chars, from_end=True)


def trajectory_thoughts(trial: Path) -> list[tuple[str, str, str | None]]:
    """Extract `(tool_name, command_or_empty, concise_thought)` per valid tool call in `litellm-trajectory.jsonl`."""
    traj = trial / "agent" / "litellm-trajectory.jsonl"
    if not traj.is_file():
        return []
    found: list[tuple[str, str, str | None]] = []
    for raw in traj.read_text(encoding="utf-8", errors="replace").splitlines():
        if not raw.strip():
            continue
        try:
            row = json.loads(raw)
        except ValueError:
            continue
        rb = row.get("response_body") or row.get("response") or {}
        if not isinstance(rb, dict):
            continue
        choices = rb.get("choices") or []
        msg = (choices[0].get("message") if choices and isinstance(choices[0], dict) else None) or {}
        if not isinstance(msg, dict):
            continue
        tool, arguments, problem = parse_call(msg)
        if problem:
            continue
        thought = concise_thought(msg)
        if tool == "finish":
            found.append(("finish", "", thought))
        elif tool == "shell":
            cmd = str((arguments or {}).get("command") or "").strip()
            if cmd:
                found.append(("shell", cmd, thought))
    return found


def counted(value: object) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


async def git(environment, root: str, *parts: str) -> tuple[int, str, str]:
    """A git command in the repository with names printed as they are: its status, output and errors."""
    shown = await environment.exec(command=f"git -C {shlex.quote(root)} -c core.quotePath=false "
                                           f"{' '.join(shlex.quote(part) for part in parts)}", user="root")
    return shown.return_code, shown.stdout or "", shown.stderr or ""


def names(text: str) -> list[str]:
    """The names in a `git -z` listing."""
    return [name for name in text.split("\0") if name]


async def untracked(environment, root: str) -> list[str]:
    """The files git does not track and does not ignore, as the tree stands."""
    return names((await git(environment, root, "ls-files", "--others", "--exclude-standard", "-z"))[1])


async def source_state(environment, root: str, base: str = "HEAD", present: list[str] | None = None) -> dict:
    """The repository's change from `base`, the commit its tree started at, as one patch `git apply` takes on a
    tree at `base`: what was staged, left in the working tree or committed since, binary files included, and new
    files against nothing. `files` names what changed, whatever the characters in a name. Files the image left
    untracked when the tree started (`present`) are the image's, not the actor's. `overwritten` names the changed
    files that were tracked at `base`: an edit of a file that was there, as against a file made anew; an untracked
    file the image shipped that was changed is in neither list. shortcut: an edit to one of those is not seen, since
    git keeps nothing to compare it with."""
    code, patch, _ = await git(environment, root, "diff", "--binary", base)
    patch = patch if code == 0 else ""
    _, changed, _ = await git(environment, root, "diff", "--name-only", "-z", base)
    files = names(changed)
    for name in await untracked(environment, root):
        if name in (present or ()) or not is_source(name):
            continue
        patch += (await git(environment, root, "diff", "--no-index", "--binary", "--", "/dev/null", name))[1]
        files.append(name)
    files = [name for name in files if is_source(name)]
    _, status, _ = await git(environment, root, "diff", "--name-only", "-z", "--diff-filter=MDRT", base)
    overwritten = [name for name in names(status) if is_source(name)]   # files that were there before and changed
    return {"patch": patch, "files": files, "changed": bool(files), "overwritten": overwritten}


class ProbeAgent(BaseAgent):                          # type: ignore[misc,valid-type]
    """Harbor agent that probes a student with a few calls, each one written down. `probe_actor` names who is at
    work: the same harness puts a teacher to work (`teacher`), so that what the teacher does is already in the
    student's tools."""

    _command_timeout = 600                          # seconds one shell command may take
    _stop_at_edit = False                           # whether the attempt stops at the first real edit

    @staticmethod
    def name() -> str:
        return "probe"

    def version(self) -> str:
        return "1.0.0"

    def __init__(self, logs_dir: Path, model_name: str | None = None, probe_base_url: str | None = None,
                 probe_model: str | None = None, probe_api_key_env: str = "LF_LLM_API_KEY", probe_max_calls: int = 6,
                 probe_thinking: bool = False, probe_stop_at_edit: int = 0, probe_actor: str = "student",
                 probe_max_tokens: int = DEFAULT_MAX_TOKENS, probe_transport=None, **kwargs):
        if BaseAgent is object:
            self.logs_dir, self.model_name = logs_dir, model_name
        else:
            super().__init__(logs_dir=logs_dir, model_name=model_name, **kwargs)
        self._max_calls, self._stop_at_edit = int(probe_max_calls), bool(int(probe_stop_at_edit))
        self._actor, self._record_name = str(probe_actor), Path("probe.json")     # who is at work: the student, or a teacher
        self._transport = probe_transport or http_transport(probe_base_url or "", probe_model or model_name or "",
                                                            os.environ.get(probe_api_key_env), bool(probe_thinking),
                                                            trajectory_route(logs_dir), int(probe_max_tokens))

    async def setup(self, environment) -> None:
        return None

    def _write(self, environment, name: Path, text: str) -> None:
        path = self.logs_dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if getattr(environment, "is_mounted", False):
            path.touch()
        path.write_text(text, encoding="utf-8")

    def _record(self) -> dict:
        return {"task": None, "actor": self._actor, "max_calls": self._max_calls, "calls_left": self._max_calls, "events": [],
                "first_legal_edit": None, "snapshot": None, "solved": None,
                "cost": {"prompt_tokens": 0, "completion_tokens": 0, "seconds": 0.0}, "error": None}

    def _name_task(self, record: dict) -> None:
        """The task's full name, as Harbor's configuration gives it: a trial directory's name holds only its first
        thirty-two characters."""
        try:
            config = json.loads((self.logs_dir.parent / "config.json").read_text(encoding="utf-8"))
            task = config.get("task") or {}
            record["task"] = str(task.get("name") or Path(str(task.get("path") or "")).name or None)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass                                     # a trial without a readable configuration still probes

    async def _repository(self, environment) -> str:
        found = await environment.exec(command="git rev-parse --show-toplevel", user="root")
        root = (found.stdout or "").strip()
        if found.return_code != 0 or not root:
            raise RuntimeError("the container has no repository to work in")
        return root

    async def _calls(self, environment, root: str, messages: list[dict], record: dict, stop_at_edit: bool,
                     snapshot: bool, base: str = "HEAD", present: list[str] | None = None, before: str = "") -> None:
        """Up to the probe's calls through the model, each one an event in the record, from the history
        `messages`, which grows as the model goes on. Stops at a finish, at the first real edit when
        `stop_at_edit`, or when the model cannot be reached. Commands run in the container's own working
        directory; `root` is only where the repository, and so the change, is read. A call is a real edit when it
        leaves the tree different from how it found it (`before` is the tree before the first call)."""
        for call in range(1, self._max_calls + 1):
            event = {"call": call, "actor": self._actor, "attempted": True, "parsed": False, "executed": False,
                     "legal_edit": False, "tool": None, "command": None, "observation": None, "files": [], "seconds": 0.0,
                     "usage": None, "note": None}
            started = time.monotonic()
            record["events"].append(event)
            record["calls_left"] = self._max_calls - len(record["events"])     # kept with the event: a crash leaves it right
            try:
                message = await self._transport(messages, TOOLS)
            except Exception as failure:        # noqa: BLE001  (the model could not be reached: one attempt, nothing run)
                event["note"] = f"the model could not be reached: {type(failure).__name__}: {failure}"[:300]
                record["error"] = event["note"]
                break
            event["seconds"] = round(time.monotonic() - started, 1)
            record["cost"]["seconds"] = round(record["cost"]["seconds"] + event["seconds"], 1)
            usage = message.get("_usage") if isinstance(message.get("_usage"), dict) else {}
            event["usage"] = usage or None
            for field in ("prompt_tokens", "completion_tokens"):
                record["cost"][field] += counted(usage.get(field))
            calls = [item for item in message.get("tool_calls") or [] if isinstance(item, dict)]
            tool, arguments, problem = parse_call(message)
            observation = "error: call a tool with a JSON object as its arguments."
            state = {"patch": "", "files": [], "changed": False, "overwritten": []}
            if problem:
                event["note"] = problem
                observation = f"error: {problem}"
            elif tool == "finish":
                event.update(parsed=True, executed=True, tool="finish", note="finish", thought=concise_thought(message))
                break
            elif tool == "shell" and str((arguments or {}).get("command") or "").strip():
                command = str(arguments["command"]).strip()
                event.update(parsed=True, tool="shell", command=command, thought=concise_thought(message))
                if len(calls) > 1:
                    event["note"] = f"only the first of {len(calls)} calls was run"
                try:
                    shown = await environment.exec(command=command, user="root", timeout_sec=self._command_timeout)
                    event["executed"] = True
                    observation = bounded((shown.stdout or "") + (shown.stderr or "")) + f"\n(exit status {shown.return_code})"
                    state = await source_state(environment, root, base, present)
                    event.update(legal_edit=state["changed"] and state["patch"] != before, files=state["files"],
                                 overwrites=state["overwritten"])
                    before = state["patch"]
                except RuntimeError as failure:     # Harbor raises when a command runs out of time: one call spent
                    event["note"] = f"the command did not finish: {failure}"
                    observation = f"error: {event['note']}"
            else:
                event["note"] = "the call names no tool this probe runs, or an empty command"
                observation = f"error: {event['note']}"
            event["observation"] = observation
            content = said(message)
            messages.append({"role": "assistant", "content": content if calls else (content or " ")}
                            | ({"tool_calls": calls[:1]} if calls else {}))
            if calls:
                messages.append({"role": "tool", "tool_call_id": calls[0].get("id"), "content": observation})
            else:
                messages.append({"role": "user", "content": observation})
            if event["legal_edit"] and record["first_legal_edit"] is None:
                record["first_legal_edit"] = call
                if snapshot:
                    self._write(environment, Path("snapshot") / "history.json", json.dumps(messages, indent=1))
                    self._write(environment, Path("snapshot") / f"call-{call}.patch", state["patch"])
                    record["snapshot"] = {"call": call, "patch": f"call-{call}.patch"}
                if stop_at_edit:
                    break                            # the first real edit is where a teacher would continue

    async def run(self, instruction: str, environment, context) -> None:
        """Probe the task and write the record, whatever went wrong."""
        record = self._record()
        try:
            self._name_task(record)
            root = await self._repository(environment)
            base = (await git(environment, root, "rev-parse", "HEAD"))[1].strip() or "HEAD"   # where the tree started
            record["base_commit"] = base
            present = await untracked(environment, root)              # what the image itself left, never the actor's
            started = (await source_state(environment, root, base, present))["patch"]   # the tree as the model finds it
            messages: list[dict] = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": instruction}]
            record["workdir"] = (await environment.exec(command="pwd", user="root")).stdout.strip()   # where its commands start
            await self._calls(environment, root, messages, record, stop_at_edit=self._stop_at_edit, snapshot=True, base=base,
                              present=present, before=started)
        except asyncio.CancelledError:
            record["error"] = "CancelledError: trial timed out"
            raise
        except Exception as failure:                  # noqa: BLE001  (the record is written in either case)
            logger.warning("the probe of task %s could not run: %s: %s", record["task"], type(failure).__name__, failure, exc_info=True)
            record["error"] = f"{type(failure).__name__}: {failure}"
        finally:
            try:
                self._write(environment, self._record_name, json.dumps(record, indent=1))
            except OSError as failure:
                logger.error("the record of task %s could not be written: %s", record["task"], failure)
