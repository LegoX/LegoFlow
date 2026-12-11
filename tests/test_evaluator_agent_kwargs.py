"""Evaluator launcher: keyword arguments for an agent brought in by its import path.

``blocks/evaluator/scripts/start.sh`` passes ``runtime_info.input.agent.kwargs`` (a mapping) to Harbor as ``--ak``
arguments, after the block's own flags for the agent. An agent such as the fork agent (``scripts/fork_agent.py``)
then runs through the block's launcher, with the same model, gateway and proxy as any trial. Without the key
nothing is passed, as before.

The harness is the one of ``tests/test_evaluator_repeats.py``: the shipped ``start.sh`` runs unmodified in a
stubbed block tree, and a stand-in ``uv`` records the Harbor command it is given.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_evaluator_repeats import make_stub_tree, run_start_sh, state_lines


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


def test_host_python_agent_launches_without_mounts_and_exports_scripts_pythonpath(tmp_path):
    block, state = make_stub_tree(tmp_path, repeats=1, command_override="")
    config = yaml.safe_load((block / "config.yaml").read_text())
    config["runtime_info"]["input"]["agent"] = {
        "name": "host-python",
        "version": "1.0.0",
        "import_path": "probe_agent:ProbeAgent",
        "runtime_image": "",
        "runtime_host_path": "",
        "kwargs": {"probe_max_calls": "6"},
    }
    (block / "config.yaml").write_text(yaml.safe_dump(config))
    uv_stub = block.parent.parent.parent / "fakebin" / "uv"
    uv_text = uv_stub.read_text()
    uv_stub.write_text(uv_text.replace('exit 0\n', 'printf "%s\\n" "${PYTHONPATH:-}" >> "$HARNESS_STATE/pythonpath.txt"\nexit 0\n'))
    proc = run_start_sh(block, state)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    (call,) = state_lines(state, "uv_calls.txt")
    assert "--agent-import-path probe_agent:ProbeAgent" in call
    assert "--ak probe_max_calls=6" in call
    assert "--mounts-json" not in call
    (pypath,) = state_lines(state, "pythonpath.txt")
    expected_scripts = str((block.parent.parent / "scripts").resolve())
    assert expected_scripts in pypath.split(os.pathsep)


def test_host_python_requires_import_path(tmp_path):
    block, state = make_stub_tree(tmp_path, repeats=1, command_override="")
    config = yaml.safe_load((block / "config.yaml").read_text())
    config["runtime_info"]["input"]["agent"] = {
        "name": "host-python",
        "version": "1.0.0",
        "runtime_image": "",
        "runtime_host_path": "",
    }
    (block / "config.yaml").write_text(yaml.safe_dump(config))
    proc = run_start_sh(block, state)
    assert proc.returncode != 0
    assert "import_path" in (proc.stdout + proc.stderr)
    assert state_lines(state, "uv_calls.txt") == []


def _run_dryrun_agent_section(tmp_path: Path, agent_cfg: dict) -> subprocess.CompletedProcess[str]:
    dryrun_text = (Path(__file__).resolve().parents[1] / "blocks" / "evaluator" / "scripts" / "dryrun.sh").read_text()
    start = dryrun_text.index('AGENT_NAME_RAW="$(cfg runtime_info.input.agent.name)"')
    end = dryrun_text.index('\necho ""\necho "--- 9. Run command ---"', start)
    section = dryrun_text[start:end]
    cfg_path = tmp_path / "cfg.yaml"
    cfg_path.write_text(yaml.safe_dump({"runtime_info": {"input": {"agent": agent_cfg}}}))
    harness = tmp_path / "check_agent_section.sh"
    harness.write_text(
        'set -euo pipefail\n'
        'PASS=0; FAIL=0; WARN=0\n'
        'ok() { echo "OK: $1"; PASS=$((PASS+1)); }\n'
        'fail() { echo "FAIL: $1"; FAIL=$((FAIL+1)); }\n'
        'warn() { echo "WARN: $1"; WARN=$((WARN+1)); }\n'
        'abspath() { echo "$1"; }\n'
        f'CONFIG="{cfg_path}"\n'
        'cfg() {\n'
        f'  {sys.executable} - "$CONFIG" "$1" <<\'PY\'\n'
        'import sys, yaml\n'
        'data = yaml.safe_load(open(sys.argv[1])) or {}\n'
        'v = data\n'
        'for k in sys.argv[2].split("."):\n'
        '    v = v.get(k) if isinstance(v, dict) else None\n'
        'print("" if v is None else v)\n'
        'PY\n'
        '}\n'
        + section
        + '\n[[ $FAIL -eq 0 ]]\n'
    )
    return subprocess.run(["bash", str(harness)], check=False, text=True, capture_output=True, timeout=15)


def test_dryrun_accepts_host_python_without_runtime_image_and_refuses_missing_import_path(tmp_path):
    ok_proc = _run_dryrun_agent_section(
        tmp_path / "ok",
        _ensure_dir(
            tmp_path / "ok",
            {"name": "host-python", "import_path": "probe_agent:ProbeAgent", "runtime_image": "", "runtime_host_path": ""},
        ),
    )
    assert ok_proc.returncode == 0, ok_proc.stdout + ok_proc.stderr
    assert "host-python agent; runtime_image/mount skipped" in ok_proc.stdout

    bad_proc = _run_dryrun_agent_section(
        tmp_path / "bad",
        _ensure_dir(
            tmp_path / "bad",
            {"name": "host-python", "import_path": "", "runtime_image": "", "runtime_host_path": ""},
        ),
    )
    assert bad_proc.returncode != 0
    assert "import_path is required when agent.name=host-python" in bad_proc.stdout


def _ensure_dir(path: Path, value: dict) -> dict:
    path.mkdir(parents=True, exist_ok=True)
    return value


def test_dryrun_python_check_honors_tmpdir_not_hardcoded_tmp(tmp_path):
    repo_root = Path(__file__).resolve().parents[1]
    for block_name, prefix in (("evaluator", "eval"), ("tracer", "tracer")):
        dryrun_text = (repo_root / "blocks" / block_name / "scripts" / "dryrun.sh").read_text()
        assert f">/tmp/{prefix}_python_" not in dryrun_text
        start = dryrun_text.index('if [[ "$ENV_READY" == "1" ]]; then')
        end = dryrun_text.index('\nfor pkg in harbor', start)
        section = dryrun_text[start:end] + "\nfi\n"
        custom_tmp = tmp_path / f"{block_name}_tmp"
        seen_log = tmp_path / f"{block_name}_seen_files.txt"
        harness = tmp_path / f"check_{block_name}_tmpdir.sh"
        harness.write_text(
            'set -euo pipefail\n'
            'PASS=0; FAIL=0; WARN=0\n'
            'ok() { echo "OK: $1"; PASS=$((PASS+1)); }\n'
            'fail() { echo "FAIL: $1"; FAIL=$((FAIL+1)); }\n'
            'ENV_READY=1\n'
            f'PYTHON_CHECK_COMMAND="{sys.executable}"\n'
            f'run_in_harbor_env() {{ ls -1 "{custom_tmp}" > "{seen_log}"; bash -c "$1"; }}\n'
            + section
            + '\n[[ $FAIL -eq 0 ]]\n'
        )
        env = {**os.environ, "TMPDIR": f"{custom_tmp}/"}
        proc = subprocess.run(["bash", str(harness)], check=False, text=True, capture_output=True, env=env, timeout=15)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        seen = seen_log.read_text()
        assert f"{prefix}_python_version." in seen
        assert f"{prefix}_python_error." in seen
        assert list(custom_tmp.iterdir()) == []

