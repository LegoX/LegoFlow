"""Launch-time resilience shared by Tracer and Evaluator: the proxy guard, the
agent-only timeout, the concurrency cap, and the Docker network-pool capacity."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys

import pytest
import yaml

from test_evaluator_repeats import make_stub_tree, run_start_sh, state_lines

ROOT = Path(__file__).resolve().parents[1]
_BASH = shutil.which("bash") or "/bin/bash"


def load(name: str):
    spec = importlib.util.spec_from_file_location(name.replace(".py", ""), ROOT / "scripts" / name)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


guard = load("legoflow_proxy_guard.py")


def sse(*events) -> bytes:
    return b"".join(b"event: x\ndata: " + json.dumps(e).encode() + b"\n\n" for e in events)


def start(kind):
    return {"type": "content_block_start", "content_block": {"type": kind}}


TEXT = {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "I'll start by exploring the repo."}}
TOOL = {"type": "content_block_delta", "delta": {"type": "input_json_delta", "partial_json": "{"}}
STOP = {"type": "message_stop"}


@pytest.mark.parametrize("blob, expected", [
    (sse(start("text"), TEXT, {"type": "message_delta", "delta": {"stop_reason": "end_turn"}}, STOP),
     {"events": 4, "tool_use": 0, "stop_reason": "end_turn", "text": "I'll start by exploring the repo.", "message_stop": True}),
    (sse(start("tool_use"), TOOL), {"events": 2, "tool_use": 1, "stop_reason": None, "text": "", "message_stop": False}),
    (b"data: not-json\n\ndata: [DONE]\n\n", {"events": 0, "tool_use": 0, "stop_reason": None, "text": "", "message_stop": False}),
    (b"", {"events": 0, "tool_use": 0, "stop_reason": None, "text": "", "message_stop": False}),
])
def test_parse_anthropic_sse(blob, expected):
    assert guard.parse_anthropic_sse(blob) == expected


def summary(**overrides):
    base = {"events": 4, "tool_use": 0, "stop_reason": "end_turn", "text": "Done. All tests pass.", "message_stop": True}
    return {**base, **overrides}


@pytest.mark.parametrize("summary_kwargs, classify_kwargs, expected", [
    # a tool call that does not end in tool_use is a stream the gateway cut
    ({"tool_use": 1, "stop_reason": "end_turn"}, {}, "cut"),
    ({"tool_use": 1, "stop_reason": None}, {}, "cut"),
    ({"tool_use": 2, "stop_reason": "tool_use"}, {}, None),
    # no terminal event at all
    ({"message_stop": False}, {}, "cut"),
    # text-only on the first turn of a tool-bearing conversation
    ({"text": "I'll start by exploring the repository."}, {"first_turn": True}, "force_tool"),
    # text-only final answers later in the conversation are left alone
    ({"text": "Done. All tests pass."}, {"first_turn": False}, None),
    ({"text": "## Summary\nLet me explain the fix:\n- a\n- b"}, {"first_turn": False}, None),
    # a bare preamble at any turn announces a tool call the stream never delivered
    ({"text": "Let me check the parser before editing."}, {"first_turn": False}, "force_tool"),
    ({"text": "Now I'll run the test suite to confirm."}, {"first_turn": False}, "force_tool"),
    # no tools in the request, or the rescue switched off: nothing to enforce
    ({"text": "I'll start by exploring."}, {"first_turn": True, "has_tools": False}, None),
    ({"text": "I'll start by exploring."}, {"first_turn": True, "force_tool": False}, None),
])
def test_classify(summary_kwargs, classify_kwargs, expected):
    kwargs = {"has_tools": True, "first_turn": True, "force_tool": True, **classify_kwargs}
    assert guard.classify(summary(**summary_kwargs), **kwargs) == expected


@pytest.mark.parametrize("text, expected", [
    ("I'll start by exploring the repository structure to understand the codebase.", True),
    ("Let me look at the failing test first.", True),
    ("Okay, I'll begin by reading the relevant files.", True),
    ("Done. Per-language field type overrides are implemented:\n\n**Implementation**\n- a", False),
    ("The fix is complete: the parser now handles the new decorator.", False),
    ("I'll explain the approach. " * 20, False),  # too long to be a bare preamble
    ("", False),
])
def test_is_preamble(text, expected):
    assert guard.is_preamble(text) is expected


def edit_config(block: Path, **leaves) -> None:
    config = yaml.safe_load((block / "config.yaml").read_text())
    inputs = config["runtime_info"]["input"]
    inputs["harbor_job"].update(leaves.get("harbor_job", {}))
    inputs["agent"].update(leaves.get("agent", {}))
    inputs["litellm_proxy"].update(leaves.get("litellm_proxy", {}))
    (block / "config.yaml").write_text(yaml.safe_dump(config))


def generated_proxy_configs(block: Path) -> list[tuple[Path, dict]]:
    found = []
    for path in sorted((block / "artifacts" / "litellm").glob("*/*.yaml")):
        found.append((path, yaml.safe_load(path.read_text())))
    return found


def test_evaluator_launch_stretches_only_the_agent_timeout_and_caps_concurrency(tmp_path):
    block, state = make_stub_tree(tmp_path, repeats=1, command_override="")
    edit_config(block, harbor_job={"agent_timeout_multiplier": 50, "max_concurrent": 1},
                agent={"env": {"CLAUDE_CODE_MAX_RETRIES": 12, "CLAUDE_CODE_EFFORT_LEVEL": "low"}})

    proc = run_start_sh(block, state)

    assert proc.returncode == 0, proc.stdout + proc.stderr
    command = " ".join(state_lines(state, "uv_calls.txt"))
    assert "--agent-timeout-multiplier 50" in command
    assert " --timeout-multiplier 1 " in command          # build/verifier waits unchanged
    assert "--n-concurrent 1" in command                  # operator cap wins over n_concurrent: 2
    assert "--ae CLAUDE_CODE_MAX_RETRIES=12" in command and "--ae CLAUDE_CODE_EFFORT_LEVEL=low" in command
    [(path, proxy_config)] = generated_proxy_configs(block)
    assert proxy_config["litellm_settings"]["callbacks"] == [
        "trajectory_logger.trajectory_logger", "legoflow_proxy_guard.proxy_guard"]
    assert (path.parent / "legoflow_proxy_guard.py").read_text() == (ROOT / "scripts" / "legoflow_proxy_guard.py").read_text()


def test_evaluator_defaults_keep_the_command_unchanged_and_guard_on(tmp_path):
    block, state = make_stub_tree(tmp_path, repeats=1, command_override="")

    proc = run_start_sh(block, state)

    assert proc.returncode == 0, proc.stdout + proc.stderr
    command = " ".join(state_lines(state, "uv_calls.txt"))
    assert "--agent-timeout-multiplier" not in command and "--n-concurrent 2" in command
    [(path, proxy_config)] = generated_proxy_configs(block)
    assert proxy_config["litellm_settings"]["callbacks"][-1] == "legoflow_proxy_guard.proxy_guard"
    assert (path.parent / "legoflow_proxy_guard.py").is_file()


def test_evaluator_guard_ablation_switch_removes_the_callback(tmp_path):
    block, state = make_stub_tree(tmp_path, repeats=1, command_override="")
    edit_config(block, litellm_proxy={"guard": {"enabled": False}})

    proc = run_start_sh(block, state)

    assert proc.returncode == 0, proc.stdout + proc.stderr
    [(path, proxy_config)] = generated_proxy_configs(block)
    assert proxy_config["litellm_settings"]["callbacks"] == ["trajectory_logger.trajectory_logger"]
    assert not (path.parent / "legoflow_proxy_guard.py").exists()


def test_tracer_launcher_wires_the_same_knobs():
    start = (ROOT / "blocks" / "tracer" / "scripts" / "start.sh").read_text()
    # the command string spans several lines (an inline heredoc builds --mounts-json)
    assert '--timeout-multiplier $(printf \'%q\' "$TIMEOUT_MULTIPLIER")${AGENT_TIMEOUT_ARG}' in start
    assert "${EXTRA_AGENT_ENV_ARGS} --ae CUSTOM_AGENT_RUNTIME_ROOT" in start
    assert 'cp "$BLOCK_DIR/../../scripts/legoflow_proxy_guard.py" "$LITELLM_ARTIFACT_DIR/legoflow_proxy_guard.py"' in start
    assert 'LEGOFLOW_PROXY_GUARD_LOG="$3/logs/proxy_guard.jsonl"' in start
    assert "MAX_CONCURRENT=\"$(cfg runtime_info.input.harbor_job.max_concurrent)\"" in start


def fake_docker(tmp_path: Path, pools="31", networks=()) -> Path:
    """A `docker` stand-in: a fixed pool count and scripted network list/inspect.

    ``networks`` is a list of (name, container_count, created) triples.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    (tmp_path / "docker_state.json").write_text(json.dumps(
        {"pools": pools, "networks": [dict(name=n, containers=c, created=t) for n, c, t in networks]}))
    script = bin_dir / "docker"
    script.write_text(f"""#!/usr/bin/env python3
import json, sys
from pathlib import Path
root = Path({str(tmp_path)!r})
state = json.loads((root / "docker_state.json").read_text())
args = sys.argv[1:]
if args[:2] == ["info", "--format"]:
    print(state["pools"])
elif args[:2] == ["network", "ls"]:
    print(chr(10).join(n["name"] for n in state["networks"]))
elif args[:2] == ["network", "inspect"]:
    network = next(n for n in state["networks"] if n["name"] in args)
    print(network["containers"] if "{{{{len .Containers}}}}" in args[-1] else network["created"])
elif args[:2] == ["network", "rm"]:
    (root / "removed.log").open("a").write(args[-1] + chr(10))
""")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return bin_dir


def run_capacity(bin_dir: Path | None, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if k != "DOCKER_HOST"}
    # Only coreutils stay reachable: a real `docker` on the host must not answer.
    env["PATH"] = f"{Path(sys.executable).parent}:{bin_dir or ''}:/usr/bin:/bin"
    return subprocess.run([_BASH, str(ROOT / "scripts" / "docker_capacity.sh"), *args], env=env, text=True,
                          capture_output=True, timeout=30).stdout.strip()


def test_capacity_fails_open_without_docker(tmp_path):
    assert run_capacity(None) == ""


def test_capacity_leaves_two_pools_for_sidecars(tmp_path):
    bin_dir = fake_docker(tmp_path, pools="31", networks=[(f"n{i}", 1, "") for i in range(4)])
    assert run_capacity(bin_dir) == "25"                      # 31 pools - 4 networks - 2


def test_capacity_unknown_pool_count_prints_nothing(tmp_path):
    assert run_capacity(fake_docker(tmp_path, pools="", networks=[("n1", 1, "")])) == ""


def test_prune_drops_only_old_empty_trial_networks(tmp_path):
    old = "2026-01-01T00:00:00Z"
    bin_dir = fake_docker(tmp_path, networks=[
        ("owner__repo-12__abcde12_default", 1, old),      # still in use
        ("other__proj-3__zzzzzzz_default", 0, old),       # leaked
        ("third__app-7__q1w2e3r_default", 0, "not-a-date"),
        ("fourth__app-8__a9b8c7d_default", 0, ""),        # not a trial network? it is, but undated
        ("bridge", 0, old),                               # not a trial network
        ("sidecar_default", 0, old),
    ])
    run_capacity(bin_dir, "--prune")
    removed = (tmp_path / "removed.log").read_text().splitlines() if (tmp_path / "removed.log").exists() else []
    assert removed == ["other__proj-3__zzzzzzz_default"]


def test_prune_keeps_networks_younger_than_ten_minutes(tmp_path):
    now = subprocess.run(["date", "-u", "+%Y-%m-%dT%H:%M:%SZ"], text=True, capture_output=True).stdout.strip()
    bin_dir = fake_docker(tmp_path, networks=[("owner__repo-12__abcde12_default", 0, now)])
    run_capacity(bin_dir, "--prune")
    assert not (tmp_path / "removed.log").exists()
