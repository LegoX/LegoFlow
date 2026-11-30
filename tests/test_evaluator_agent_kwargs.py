"""Evaluator launcher: keyword arguments for an agent brought in by its import path.

``blocks/evaluator/scripts/start.sh`` passes ``runtime_info.input.agent.kwargs`` (a mapping) to Harbor as ``--ak``
arguments, after the block's own flags for the agent. An agent such as the fork agent (``scripts/fork_agent.py``)
then runs through the block's launcher, with the same model, gateway and proxy as any trial. Without the key
nothing is passed, as before.

The harness is the one of ``tests/test_evaluator_repeats.py``: the shipped ``start.sh`` runs unmodified in a
stubbed block tree, and a stand-in ``uv`` records the Harbor command it is given.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_evaluator_repeats import make_stub_tree, run_start_sh, state_lines  # noqa: E402


def with_agent_kwargs(tmp_path: Path, kwargs: dict) -> tuple[Path, Path]:
    block, state = make_stub_tree(tmp_path, repeats=1, command_override="")
    config = yaml.safe_load((block / "config.yaml").read_text())
    config["runtime_info"]["input"]["agent"]["kwargs"] = kwargs
    (block / "config.yaml").write_text(yaml.safe_dump(config))
    return block, state


def test_agent_kwargs_reach_the_harbor_command_after_the_agents_own_flags(tmp_path):
    block, state = with_agent_kwargs(tmp_path, {"fork_map": "/tmp/fork/map.json", "fork_message": "test it; then fix it"})
    proc = run_start_sh(block, state)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    (call,) = state_lines(state, "uv_calls.txt")
    assert " --ak fork_map=/tmp/fork/map.json" in call
    assert " --ak fork_message=test it; then fix it" in call
    assert call.index("--agent-import-path") < call.index("--ak max_iterations=") < call.index("--ak fork_map=")


def test_a_key_that_is_not_a_name_is_refused_before_harbor_runs(tmp_path):
    block, state = with_agent_kwargs(tmp_path, {"fork map": "x"})
    proc = run_start_sh(block, state)
    assert proc.returncode != 0
    assert re.search(r"invalid (?:environment variable|argument) name", proc.stdout + proc.stderr)
    assert state_lines(state, "uv_calls.txt") == []


def test_without_agent_kwargs_the_command_is_as_before(tmp_path):
    block, state = make_stub_tree(tmp_path, repeats=1, command_override="")
    proc = run_start_sh(block, state)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    (call,) = state_lines(state, "uv_calls.txt")
    assert "fork" not in call
