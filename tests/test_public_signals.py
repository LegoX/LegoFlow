"""scripts/public_signals.py: what the agent's own test runs said, read from its transcript.

A replay scores every state of a trial with the task's hidden tests. What the agent itself could see was the
output of the test commands it ran, and whether it stopped or went on was decided on that. These functions
find those commands and read each one's verdict from the runner's summary, which is what the agent read. The
exit status of the command says nothing: the agents pipe their tests into `tail` or `head`, and the status is
the filter's.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(spec.name, module)
    spec.loader.exec_module(module)
    return module


signals = load("public_signals")
tokens = load("replay_tokens")


def test_a_test_run_is_known_by_its_runner():
    assert signals.test_runner("timeout 300 python -m pytest vidgear/tests/test_netgear.py -q 2>&1 | tail -25") == "pytest"
    assert signals.test_runner("pytest tests -x -q") == "pytest"
    assert signals.test_runner("go test ./... 2>&1 | head -30 && gofmt -l .") == "go"
    assert signals.test_runner("npx mocha --ui bdd --timeout 5000 test/api/x.js 2>&1 | tail -40") == "mocha"
    assert signals.test_runner("npx vitest run test/a.test.js 2>&1 | tail -25") == "vitest"
    assert signals.test_runner("cargo test -p core --test snapshot_tests 2>&1 | tail -40") == "cargo"
    assert signals.test_runner("cd x && make test") == "make"
    assert signals.test_runner("./gradlew test --offline") == "gradle"
    assert signals.test_runner("mvn -q -DskipTests package") is None              # a build, not a test run
    assert signals.test_runner("cargo build --release") is None and signals.test_runner("make build") is None
    assert signals.test_runner("cargo clippy --all-targets") is None and signals.test_runner("npx eslint src") is None
    assert signals.test_runner("ls tests") is None and signals.test_runner("cat test.py") is None


def test_the_verdict_of_a_test_run_is_read_from_the_runners_summary_not_from_the_exit_status():
    assert signals.read("pytest", "=== 3 passed, 1 failed in 2.1s ===") is False
    assert signals.read("pytest", "....                                    [100%]\n4 passed in 0.9s") is True
    assert signals.read("pytest", "3 passed, 2 errors in 1.0s") is False
    assert signals.read("go", "ok  \tgithub.com/a8m/envsubst/parse\t0.021s\nFAIL\tgithub.com/a8m/envsubst\t0.005s") is False
    assert signals.read("go", "?   \tcmd/x\t[no test files]\nok  \tgithub.com/a8m/envsubst/parse\t0.021s") is True
    assert signals.read("go", "# github.com/a8m/envsubst/parse [github.com/a8m/envsubst/parse.test]\nFAIL\tgithub.com/a8m/envsubst/parse\t0.021s") is False
    assert signals.read("mocha", "  12 passing (2s)\n  1 failing") is False
    assert signals.read("mocha", "  12 passing (2s)") is True
    assert signals.read("vitest", " Test Files  2 passed (2)\n      Tests  18 passed (18)") is True
    assert signals.read("vitest", " Test Files  1 failed | 1 passed (2)\n      Tests  3 failed | 15 passed (18)") is False
    assert signals.read("jest", "Tests:       1 failed, 7 passed, 8 total") is False
    assert signals.read("cargo", "test result: ok. 5 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out") is True
    assert signals.read("cargo", "test result: FAILED. 1 passed; 2 failed; 0 ignored; 0 measured; 0 filtered out") is False
    assert signals.read("gradle", "BUILD SUCCESSFUL in 2m 4s") is True
    assert signals.read("gradle", "BUILD FAILED in 30s") is False
    assert signals.read("make", "make: *** [Makefile:20: test] Error 1") is False


def test_a_run_that_says_nothing_of_pass_or_fail_has_no_verdict():
    assert signals.read("pytest", "collected 0 items\n\nno tests ran in 0.01s\n") is None
    assert signals.read("pytest", "ERROR: could not find requirements") is None
    assert signals.read("mocha", "cannot find module 'mocha'") is None
    assert signals.read("go", "") is None and signals.read("cargo", "Compiling core v0.1.0") is None


def test_the_test_runs_of_a_trial_are_listed_with_what_they_said(tmp_path):
    lines = []
    for identifier, command, text in (("a", "pytest -q", "3 passed in 0.9s"), ("b", "ls", "a.py\nb.py"),
                                      ("c", "go test ./...", "ok  \tx/y\t0.1s\nFAIL\tz\t0.2s"), ("d", "npm test", "up to date")):
        lines.append({"type": "assistant", "message": {"id": f"m_{identifier}", "usage": {"input_tokens": 0, "output_tokens": 0},
                                                      "content": [{"type": "tool_use", "id": identifier, "name": "Bash",
                                                                   "input": {"command": command}}]}})
        lines.append({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": identifier, "content": text}]}})
    (tmp_path / "agent").mkdir()
    (tmp_path / "agent" / "claude-code.txt").write_text("\n".join(json.dumps(e) for e in lines) + "\n")
    assert signals.test_runs(tmp_path) == [{"call": 0, "runner": "pytest", "passed": True},
                                           {"call": 2, "runner": "go", "passed": False},
                                           {"call": 3, "runner": "npm", "passed": None}]
    assert signals.test_runs(tmp_path / "nowhere") == []
