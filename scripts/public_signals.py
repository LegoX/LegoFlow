#!/usr/bin/env python3
"""What the agent's own test runs said, read from its transcript.

A replay (`replay_container.py`) scores every state of a trial with the task's hidden tests. What the agent
itself could see was the output of the test commands it ran, and whether it stopped or went on was decided on
that. `test_runs` finds those commands and reads each one's verdict from the runner's summary, which is what
the agent read; beside a replay's points it says where the agent's own tests and the hidden ones disagreed, and
what a stopping rule on the agent's tests alone would have done.

The exit status of a command says nothing here: the agents pipe their tests into `tail` or `head`, and the
status is the filter's. A run whose output says nothing of pass or fail has the verdict None.
"""
from __future__ import annotations

import importlib.util
import logging
import posixpath
import re
import shlex
import sys
from pathlib import Path

logger = logging.getLogger(__name__)


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"public_signals_{name}", Path(__file__).resolve().parent / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(spec.name, module)
    spec.loader.exec_module(module)
    return module


tokens = _load("replay_tokens")
rules = _load("replay_shell")

JS_RUNNERS = ("vitest", "jest", "mocha")


def _runner_of(words: list[str]) -> str | None:
    """The runner one command runs tests with, or None when it is no test run: a build, a linter, a listing."""
    if not words:
        return None
    name, args = posixpath.basename(words[0]), words[1:]
    if name in {"pytest", "py.test"}:
        return "pytest"
    if re.fullmatch(r"python[\d.]*", name):
        if args[:2] == ["-m", "pytest"]:
            return "pytest"
        return "unittest" if args[:2] == ["-m", "unittest"] else None
    if name == "go":
        return "go" if args[:1] == ["test"] else None
    if name == "cargo":
        return "cargo" if args[:1] == ["test"] else None
    if name == "make":
        return "make" if "test" in args or "check" in args else None
    if name in {"gradle", "gradlew"}:
        return "gradle" if any("test" in arg and not arg.startswith("-") for arg in args) else None
    if name in {"mvn", "mvnd"}:
        skipping = any("skipTests" in arg for arg in args)
        testing = any(arg in {"test", "verify"} or arg.endswith(":test") for arg in args)
        return "mvn" if testing and not skipping else None
    if name in {"npm", "yarn", "pnpm", "bun"}:
        script = args[1:2] if args[:1] == ["run"] else args[:1]
        return "npm" if script and script[0].startswith("test") else None
    if name == "npx":
        tool = posixpath.basename(args[0]) if args else ""
        return tool if tool in JS_RUNNERS else None
    return None


def test_runner(command: str) -> str | None:
    """The runner a shell command runs tests with (`pytest`, `unittest`, `go`, `cargo`, `make`, `mvn`, `gradle`,
    `npm`, `mocha`, `vitest`, `jest`), or None for a command that is no test run."""
    if not isinstance(command, str):
        return None
    try:
        for text, _ in rules.segments(rules.without_heredocs(command)):
            runner = _runner_of(rules.unwrapped(shlex.split(text)))
            if runner:
                return runner
    except ValueError:                              # quotes left open: the command cannot be read
        return None
    return None


PYTEST_FAILED = re.compile(r"(\d+) (?:failed|errors?)\b")
PYTEST_PASSED = re.compile(r"(\d+) passed")


def read(runner: str, text: str) -> bool | None:
    """Whether a test run passed, as its own summary says; None when the output says nothing of pass or fail."""
    text = text or ""
    if runner == "pytest":
        failed = sum(int(number) for number in PYTEST_FAILED.findall(text))
        passed = sum(int(number) for number in PYTEST_PASSED.findall(text))
        return False if failed else (True if passed else None)
    if runner == "unittest":
        if re.search(r"^FAILED\b", text, re.M):
            return False
        return True if re.search(r"^OK\b", text, re.M) else None
    if runner == "go":
        if re.search(r"^(?:FAIL\b|--- FAIL|panic: )", text, re.M):
            return False
        return True if re.search(r"^ok\s", text, re.M) else None
    if runner == "cargo":
        results = re.findall(r"test result: (\w+)\.", text)
        return False if "FAILED" in results else (True if results else None)
    if runner in {"mvn", "gradle"}:                 # both end their run with a line that says BUILD …
        if re.search(r"BUILD (?:FAILURE|FAILED)", text):
            return False
        return True if "BUILD SUCCESS" in text else None
    if runner == "make":
        if "make: ***" in text:
            return False
        return None                                 # a make that passes prints nothing of its own
    if runner == "npm":
        return next((verdict for name in JS_RUNNERS if (verdict := read(name, text)) is not None), None)
    if runner == "mocha":
        if re.search(r"\d+ failing", text):
            return False
        return True if re.search(r"\d+ passing", text) else None
    if runner == "vitest":
        if re.search(r"(?:Tests|Test Files)\s+\d+ failed", text):
            return False
        return True if re.search(r"Tests\s+\d+ passed", text) else None
    if runner == "jest":
        found = re.search(r"Tests:\s+(?:(\d+) failed, )?(\d+) passed", text)
        return not found.group(1) if found else None
    return None


def test_runs(trial: Path) -> list[dict]:
    """The test runs of a trial in order, each with the index of its call, its runner and its verdict."""
    trial = Path(trial)
    calls = tokens.provenance.transcript_calls(trial)
    texts = tokens.result_texts(trial)
    runs: list[dict] = []
    for index, call in enumerate(calls):
        if (call.get("name") or "").lower() not in tokens.provenance.SHELL_TOOL_NAMES:
            continue
        command = (call.get("parameters") or {}).get("command")
        runner = test_runner(command)
        if runner:
            runs.append({"call": index, "runner": runner, "passed": read(runner, texts.get(str(call.get("id")), ""))})
    return runs
