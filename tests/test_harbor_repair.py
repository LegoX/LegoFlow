"""Repair pass: re-run only the tasks a Harbor job could not measure."""

from __future__ import annotations

import importlib.util
import json
import os
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from test_evaluator_repeats import make_stub_tree, run_start_sh, state_lines
from test_terminal_curator_integration import staging  # noqa: F401  (fixture)

REPO = Path(__file__).resolve().parents[1]
STATUS = REPO / "scripts" / "harbor_trial_status.py"
spec = importlib.util.spec_from_file_location("harbor_trial_status", STATUS)
status = importlib.util.module_from_spec(spec)
spec.loader.exec_module(status)


def trial(job: Path, task: str, reward, exception: str | None = None, turns: int | None = None, suffix: str = "abcdef1", message: str = ""):
    folder = job / f"{task}__{suffix}"
    folder.mkdir(parents=True)
    result = {"task_name": task}
    if reward is not None:
        result["verifier_result"] = {"rewards": {"reward": reward}}
    if exception:
        result["exception_info"] = {"exception_type": exception, "exception_message": message}
    (folder / "result.json").write_text(json.dumps(result))
    if turns is not None:  # what Claude Code prints as its last line
        (folder / "agent").mkdir()
        (folder / "agent" / "claude-code.txt").write_text(json.dumps({"type": "result", "num_turns": turns, "is_error": False}) + "\n")


@pytest.fixture
def job(tmp_path):
    job = tmp_path / "main"
    trial(job, "keep__passed-1", 1.0, turns=40)
    trial(job, "keep__failed-1", 0.0, turns=60)
    trial(job, "keep__timedout-1", 0.0, "AgentTimeoutError")
    trial(job, "retry__build-1", None, "RuntimeError")
    trial(job, "retry__build-1", None, "RuntimeError", suffix="ghijkl2")        # Harbor's own retries also failed
    trial(job, "retry__crashed-1", None, "NonZeroAgentExitCodeError")
    trial(job, "retry__gaveup-1", 0.0, turns=1)                                  # scored 0 after one turn
    trial(job, "keep__env_once-1", 0.0, turns=30)
    trial(job, "keep__env_once-1", None, "RuntimeError", suffix="ghijkl2")      # ...but a usable trial exists
    return job


def capped(job: Path, task: str, *, final_event: bool, turns: int, suffix: str = "capped1"):
    """A trial that ran out of turns: one assistant message per API turn, optionally Claude Code's final event."""
    folder = job / f"{task}__{suffix}"
    (folder / "agent").mkdir(parents=True)
    result = {"task_name": task, "exception_info": {"exception_type": "NonZeroAgentExitCodeError"}}
    (folder / "result.json").write_text(json.dumps(result))
    lines = [json.dumps({"type": "assistant", "message": {"id": f"msg_{index:04d}", "role": "assistant", "content": []}}) for index in range(turns)]
    if final_event:
        lines.append(json.dumps({"type": "result", "subtype": "error_max_turns", "num_turns": turns + 1, "is_error": True}))
    else:
        lines.append('{"type":"user","message":{"role":"user","content":[{"type":"tool_result","content":"cut mid-lin')   # the process exited during the write
    (folder / "agent" / "claude-code.txt").write_text("\n".join(lines))


COMPOSE = "Docker compose command failed for environment {task}. Command: docker compose --project-name {task} up -d"


def test_a_platform_pass_reruns_only_what_never_came_up(tmp_path):
    """An image that only builds for amd64 fails the same way natively every time; under
    emulation it runs. A task that failed for any other reason gains nothing from emulation."""
    job = tmp_path / "main"
    job.mkdir()
    (job / "config.json").write_text(json.dumps({"agents": [{"kwargs": {"max_turns": 80}}]}))
    for suffix in ("abcdef1", "ghijkl2"):
        trial(job, "unbuilt__task-1", None, "RuntimeError", suffix=suffix, message=COMPOSE.format(task="unbuilt__task-1"))
    trial(job, "crashed__task-1", None, "RuntimeError")                   # the environment came up; the agent died
    trial(job, "capped__task-1", None, "NonZeroAgentExitCodeError", turns=80)
    trial(job, "passed__task-1", 1.0, turns=30)

    def run(*flags):
        out = subprocess.run([sys.executable, str(STATUS), "--job-dir", str(job), *flags], capture_output=True, text=True).stdout.splitlines()
        return out[0], out[1]

    retry, exclude = run()                                                 # an ordinary pass re-runs every unmeasured task
    assert retry == "RETRY=3" and "passed__task-1" in exclude and "unbuilt__task-1" not in exclude
    retry, exclude = run("--build-failures-only")                          # the platform pass: only what never came up
    assert retry == "RETRY=1" and "--exclude-task-name crashed__task-1" in exclude and "unbuilt__task-1" not in exclude


def test_a_platform_pass_launches_under_that_platform_with_the_runtime_from_the_image(tmp_path):
    """The harness records what the Harbor command was handed: an empty runtime
    host path means the runtime is mounted from the agent image, which is the only
    kind that runs under another architecture."""
    import yaml
    block, state = make_stub_tree(tmp_path, repeats=1, command_override="")
    config_path = block / "config.yaml"                       # a runtime extracted for this host
    config = yaml.safe_load(config_path.read_text())
    config["runtime_info"]["input"]["agent"]["runtime_host_path"] = "artifacts/runtime/claude-code"
    (block / "artifacts" / "runtime" / "claude-code").mkdir(parents=True)
    config_path.write_text(yaml.safe_dump(config))
    main = block / "artifacts" / "jobs" / "harnessjob-00000000000000"
    trial(main, "harness__unbuilt-1", None, "RuntimeError", message=COMPOSE.format(task="harness__unbuilt-1"))
    trial(main, "harness__crashed-1", None, "RuntimeError")

    proc = run_start_sh(block, state, extra_env={"EVAL_REPAIR_OF": str(main), "EVAL_REPAIR_PLATFORM": "linux/amd64"})

    assert proc.returncode == 0, proc.stdout + proc.stderr
    command = " ".join(state_lines(state, "uv_calls.txt"))
    assert "--job-name harnessjob-00000000000000-rpr1" in command
    assert "--exclude-task-name harness__crashed-1" in command and "--exclude-task-name harness__unbuilt-1" not in command
    assert state_lines(state, "runtime_env.txt") == ["runtime_host_path=[] platform=[linux/amd64]"]
    assert command.count("--exclude-task-name") == 1                     # the crashed task is left to an ordinary repair

    block, state = make_stub_tree(tmp_path / "control", repeats=1, command_override="")    # control: an ordinary repair keeps the host runtime
    config_path = block / "config.yaml"
    config = yaml.safe_load(config_path.read_text())
    config["runtime_info"]["input"]["agent"]["runtime_host_path"] = "artifacts/runtime/claude-code"
    (block / "artifacts" / "runtime" / "claude-code").mkdir(parents=True)
    config_path.write_text(yaml.safe_dump(config))
    proc = run_start_sh(block, state)

    assert proc.returncode == 0, proc.stdout + proc.stderr
    recorded = state_lines(state, "runtime_env.txt")
    assert len(recorded) == 1 and recorded[0].startswith("runtime_host_path=[") and recorded[0].endswith("/artifacts/runtime/claude-code] platform=[]")


def test_the_repair_script_drives_the_launcher_through_a_variable_it_reads(tmp_path):
    """End to end: classifier, repair script, the real launcher. The script used to derive
    EVALUATOR_REPAIR_OF from the block's directory name while the launcher reads EVAL_REPAIR_OF,
    so every repair pass ran as a full job under a fresh name, with nothing excluded."""
    block, state = make_stub_tree(tmp_path, repeats=1, command_override="")
    main = block / "artifacts" / "jobs" / "harnessjob-00000000000000"
    trial(main, "harness__crashed-1", None, "NonZeroAgentExitCodeError")
    trial(main, "harness__passed-1", 1.0, turns=30)
    proc = run_start_sh(block, state, command=["bash", str(REPO / "scripts" / "harbor_repair.sh"), str(block), "--job", str(main), "--passes", "1"])
    assert proc.returncode == 0, proc.stdout + proc.stderr
    command = " ".join(state_lines(state, "uv_calls.txt"))
    assert "--job-name harnessjob-00000000000000-rpr1" in command                 # a repair pass, not a new job
    assert "--exclude-task-name harness__passed-1" in command                     # only what could not be measured
    assert "--exclude-task-name harness__crashed-1" not in command
    assert "REPAIR_JOB_DIR=" in proc.stdout and proc.stdout.rstrip().endswith("-rpr1")


def test_every_block_the_script_knows_is_read_by_its_launcher():
    script = (REPO / "scripts" / "harbor_repair.sh").read_text()
    for block in ("evaluator", "tracer"):
        hints = [line.split("HINT_VAR=")[1].strip(" ;") for line in script.splitlines() if line.strip().startswith(f"{block}) HINT_VAR=")]
        assert len(hints) == 1, block
        hint = hints[0]
        launcher = (REPO / "blocks" / block / "scripts" / "start.sh").read_text()
        assert "${" + hint + ":-}" in launcher
        assert "${" + hint[: -len("_REPAIR_OF")] + "_REPAIR_PLATFORM:" in launcher


@pytest.mark.parametrize("final_event", [True, False])
def test_a_trial_that_ran_out_of_turns_is_not_repaired(tmp_path, final_event):
    job = tmp_path / "main"
    job.mkdir()
    (job / "config.json").write_text(json.dumps({"agents": [{"kwargs": {"max_turns": 80}}]}))
    capped(job, "cap__reported-1", final_event=final_event, turns=80)
    capped(job, "crash__early-1", final_event=False, turns=12)                      # a real crash well inside the budget

    result = status.classify(job)

    assert result["retry"] == ["crash__early-1"] and result["keep"] == ["cap__reported-1"]
    assert result["reasons"] == {"infrastructure_failure": 1, "turn_cap": 1}


def test_without_a_turn_budget_only_claude_codes_own_event_marks_the_cap(tmp_path):
    job = tmp_path / "main"
    capped(job, "cap__reported-1", final_event=True, turns=80)                     # no job config: the final event is enough
    capped(job, "crash__early-1", final_event=False, turns=80)                     # nothing says these were the budget

    result = status.classify(job)

    assert result["keep"] == ["cap__reported-1"] and result["retry"] == ["crash__early-1"]


def test_only_tasks_with_no_usable_trial_are_retried(job):
    result = status.classify(job)
    assert result["retry"] == ["retry__build-1", "retry__crashed-1", "retry__gaveup-1"]
    assert result["keep"] == ["keep__env_once-1", "keep__failed-1", "keep__passed-1", "keep__timedout-1"]
    assert result["reasons"] == {"give_up": 1, "infrastructure_failure": 2}


def test_a_dead_agent_scored_zero_by_the_verifier_is_still_a_failure_of_infrastructure(job):
    trial(job, "retry__killed-1", 0.0, "NonZeroAgentExitCodeError")            # ended by the stall watchdog
    trial(job, "retry__killed-1", 0.0, "NonZeroAgentExitCodeError", suffix="ghijkl2")
    trial(job, "retry__crashed-1", 0.0, "NonZeroAgentExitCodeError", suffix="zzzzzz9")   # Harbour retried it; scored 0
    retry = status.classify(job)["retry"]                                      # keep__failed-1: the agent finished, tests failed
    assert "retry__killed-1" in retry and "retry__crashed-1" in retry and "keep__failed-1" not in retry


def test_a_one_turn_pass_is_a_result_not_a_failure(job):
    trial(job, "keep__quick-1", 1.0, turns=1)
    assert "keep__quick-1" in status.classify(job)["keep"]


def test_unscored_verifier_timeouts_are_not_repaired(job):
    trial(job, "keep__verifier-1", None, "VerifierTimeoutError")
    assert "keep__verifier-1" in status.classify(job)["keep"]


def test_an_agent_that_quit_soon_after_starting_is_told_from_a_turn_cap_and_a_missing_environment(tmp_path):
    job = tmp_path / "main"
    now = time.time()

    def finished(name, seconds, exception="NonZeroAgentExitCodeError", suffix="abcdef1"):
        folder = job / f"{name}__{suffix}"
        folder.mkdir(parents=True)
        (folder / "result.json").write_text(json.dumps({
            "task_name": name, "exception_info": {"exception_type": exception},
            "agent_execution": {"started_at": "2026-11-27T22:00:00Z",
                                "finished_at": f"2026-11-27T22:{seconds // 60:02d}:{seconds % 60:02d}Z"}}))

    finished("refused__task-1", 26)                      # every call rejected
    finished("refused__task-1", 26, suffix="ghijkl2")    # Harbor retried it
    finished("capped__task-2", 3 * 3600)                 # worked for three hours, then ran out of turns
    finished("unbuilt__task-3", 5, "RuntimeError")       # no agent ever ran
    finished("refused__task-4", 26)
    os.utime(job / "refused__task-4__abcdef1" / "result.json", (now - 3600, now - 3600))
    assert status.agents_quit_since(job, 0) == ["refused__task-1"]                     # one task, however many retries
    assert status.agents_quit_since(job, now - 60) == ["refused__task-1"]              # only since the watchdog began
    assert status.agents_quit_since(job, 0, now=now + status.QUIT_WINDOW + 1) == []     # and only in the last quarter hour


def test_cli_prints_shell_ready_lines(job):
    proc = subprocess.run([sys.executable, str(STATUS), "--job-dir", str(job)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    lines = proc.stdout.splitlines()
    assert lines[0] == "RETRY=3"
    assert lines[1].startswith("EXCLUDE_ARGS=--exclude-task-name ")
    assert "--exclude-task-name keep__passed-1" in lines[1] and "retry__" not in lines[1]
    assert json.loads(lines[2].split("=", 1)[1]) == {"give_up": 1, "infrastructure_failure": 2}
    missing = subprocess.run([sys.executable, str(STATUS), "--job-dir", str(job / "nowhere")], capture_output=True, text=True)
    assert missing.returncode == 2


def test_evaluator_repair_run_excludes_what_the_main_job_measured(tmp_path):
    block, state = make_stub_tree(tmp_path, repeats=1, command_override="")
    main = block / "artifacts" / "jobs" / "harnessjob-00000000000000"      # this profile's job-name prefix
    trial(main, "harness__keep-1", 0.0, turns=20)
    trial(main, "harness__retry-1", None, "RuntimeError")

    proc = run_start_sh(block, state, extra_env={"EVAL_REPAIR_OF": str(main)})

    assert proc.returncode == 0, proc.stdout + proc.stderr
    command = " ".join(state_lines(state, "uv_calls.txt"))
    assert "--job-name harnessjob-00000000000000-rpr1" in command
    assert "--exclude-task-name harness__keep-1" in command
    assert "--exclude-task-name harness__retry-1" not in command
    assert sorted(path.name for path in (block / "artifacts" / "litellm").iterdir()) == ["harnessjob-00000000000000-rpr1"]


def test_evaluator_repair_run_refuses_a_job_of_another_profile(tmp_path):
    block, state = make_stub_tree(tmp_path, repeats=1, command_override="")
    other = block / "artifacts" / "jobs" / "someone-elses-job"
    trial(other, "harness__retry-1", None, "RuntimeError")
    proc = run_start_sh(block, state, extra_env={"EVAL_REPAIR_OF": str(other)})
    assert proc.returncode != 0 and "is not a job of this profile" in proc.stderr


def test_without_the_hint_nothing_is_excluded_beyond_the_configured_ones(tmp_path):
    block, state = make_stub_tree(tmp_path, repeats=1, command_override="")
    proc = run_start_sh(block, state)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "--exclude-task-name" not in " ".join(state_lines(state, "uv_calls.txt"))
    assert not list((block / "artifacts" / "jobs").glob("*-rpr*"))


def test_tracer_repair_run_is_named_and_scoped_the_same_way(staging):
    block, source, config_path, _ = staging
    (block / "scripts").mkdir(exist_ok=True)
    for name in ("start.sh", "resolve_exclude_tasks.py", "prepare_tasks.sh", "stage_tasks.py", "task_source.py"):
        shutil.copy2(REPO / "blocks" / "tracer" / "scripts" / name, block / "scripts" / name)
    root_scripts = block.parents[1] / "scripts"
    root_scripts.mkdir(exist_ok=True)
    for name in ("redact_archive_config.py", "legoflow_proxy_guard.py", "harbor_trial_status.py", "docker_capacity.sh"):
        shutil.copy2(REPO / "scripts" / name, root_scripts / name)
    # the committed tracer config, with this fixture's task source plugged in
    import yaml
    defaults = yaml.safe_load((REPO / "blocks" / "tracer" / "config.yaml").read_text())
    current = yaml.safe_load(config_path.read_text())
    defaults["meta_info"] = current["meta_info"]
    defaults["runtime_info"]["input"]["task_source"] = current["runtime_info"]["input"]["task_source"]
    defaults["runtime_info"]["input"]["litellm_proxy"]["config_template"] = "proxy.example.yaml"
    defaults["runtime_info"]["input"]["llm_api"] = {"model": "openai/fake", "api_key": "fake-fixture"}
    defaults["runtime_info"]["input"]["env_extra"] = {}
    config_path.write_text(yaml.safe_dump(defaults))
    harbor = block / "repos" / "harbor"
    (harbor / "proxy.example.yaml").write_text("{}\n")
    (harbor / "scripts" / "serve_llm").mkdir(parents=True, exist_ok=True)
    (harbor / "scripts" / "serve_llm" / "trajectory_logger.py").write_text("# fixture\n")
    (block / "scripts" / "dryrun.sh").write_text("#!/bin/bash\nexit 0\n")

    def dry(env_extra: dict | None = None) -> tuple[int, str]:
        env = {k: v for k, v in os.environ.items() if k not in ("OPENAI_MODEL", "ANTHROPIC_MODEL", "OPENAI_API_KEY", "ANTHROPIC_API_KEY",
                                                               "OPENAI_API_BASE_URL", "OPENAI_BASE_URL", "ANTHROPIC_AUTH_TOKEN")}
        env.update({"TRAJGEN_CONFIG": str(config_path)})
        if env_extra:
            env.update(env_extra)
        proc = subprocess.run(["bash", str(block / "scripts" / "start.sh"), "--dry-run-command"], env=env, cwd=block,
                              text=True, capture_output=True, timeout=120)
        return proc.returncode, proc.stdout + proc.stderr

    code, output = dry()
    assert code == 0, output
    command = next(line for line in output.splitlines() if line.startswith("uv run harbor run --path "))
    main_name = command.split("--job-name ", 1)[1].split(" ", 1)[0].strip("\"'")
    main = block / "artifacts" / "jobs" / main_name
    trial(main, "tc-verified-keep", 1.0, turns=9)
    trial(main, "tc-verified-retry", None, "EnvironmentStartTimeoutError")

    code, output = dry({"TRAJGEN_REPAIR_OF": str(main)})
    assert code == 0, output
    command = output[output.index("uv run harbor run --path "):]           # spans the embedded heredoc
    assert f"--job-name {main_name}-rpr1" in command
    assert "--exclude-task-name tc-verified-keep" in command and "--exclude-task-name tc-verified-retry" not in command
