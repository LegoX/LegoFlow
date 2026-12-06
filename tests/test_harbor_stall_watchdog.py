"""scripts/harbor_stall_watchdog.sh: end a stalled agent so Harbor reruns the trial.

Docker is a stand-in that answers from files, so these tests say nothing about
Harbor and everything about what the watchdog decides and who it kills.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
WATCHDOG = REPO / "scripts" / "harbor_stall_watchdog.sh"

FAKE_DOCKER = """#!/usr/bin/env bash
# stand-in for docker: state and process tables come from the directory in FAKE_DIR
set -euo pipefail
case "$1" in
    inspect) [[ -f "$FAKE_DIR/${@: -1}.running" ]] && echo true || echo false ;;
    exec)
        if [[ "$3" == kill ]]; then echo "$2 $4 $5" >>"$FAKE_DIR/kills.log"; exit 0; fi
        cat "$FAKE_DIR/$2.ps" ;;
    *) exit 0 ;;
esac
"""
AGENT = "/opt/custom-agent-runtime/opencode/opencode-home/glibc/bin/opencode --model=openai/m run"
PS_IDLE = f"""  PID  PPID COMMAND
    1     0 sleep infinity
  148     0 bash -c set -o pipefail; CUSTOM_AGENT_RUNTIME_ROOT=/opt/custom-agent-runtime/opencode; ... | tee /logs/agent/opencode.txt
  169   148 {AGENT}
  170   148 tee /logs/agent/opencode.txt
"""
PS_BUSY = PS_IDLE + "  200   169 bash -c mvn -q test\n"

# Stand-ins for the clock: every `sleep` advances a fake clock by 4 seconds, the
# second of them by three hours instead (the machine fell asleep), and `date`
# reads that clock. Log timestamps come from it too.
FAKE_CLOCK = """#!/usr/bin/env bash
set -euo pipefail
[[ -f "$FAKE_DIR/offset" ]] || echo 0 >"$FAKE_DIR/offset"
[[ -f "$FAKE_DIR/sleeps" ]] || echo 0 >"$FAKE_DIR/sleeps"
case "$(basename "$0")" in
    sleep)
        n=$(( $(cat "$FAKE_DIR/sleeps") + 1 )); echo $n >"$FAKE_DIR/sleeps"
        if [[ "$n" == 2 ]]; then echo $(( $(cat "$FAKE_DIR/offset") + 10800 )) >"$FAKE_DIR/offset"; else echo $(( $(cat "$FAKE_DIR/offset") + 4 )) >"$FAKE_DIR/offset"; fi
        ;;
    date)
        epoch=$(( $(/bin/date +%s) + $(cat "$FAKE_DIR/offset") ))
        if [[ "$*" == "+%s" ]]; then echo "$epoch"; else exec /bin/date -u -r "$epoch" "$@"; fi
        ;;
esac
"""


@pytest.fixture
def world(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "docker").write_text(FAKE_DOCKER)
    (bin_dir / "docker").chmod(0o755)
    job = tmp_path / "job"
    sixty_minutes_ago = time.time() - 3600

    def trial(name: str, idle: bool, ps: str | None = None, finished: bool = False) -> None:
        folder = job / f"{name}__abcdef1"
        (folder / "agent").mkdir(parents=True)
        (folder / "trial.log").write_text("")
        (folder / "agent" / "litellm-trajectory.jsonl").write_text("{}\n")
        if idle:
            for path in folder.rglob("*"):
                os.utime(path, (sixty_minutes_ago, sixty_minutes_ago))
            os.utime(folder, (sixty_minutes_ago, sixty_minutes_ago))
        if ps is not None:
            (tmp_path / f"{name.lower()}__abcdef1-main-1.ps").write_text(ps)
            (tmp_path / f"{name.lower()}__abcdef1-main-1.running").write_text("")
        if finished:
            (folder / "result.json").write_text("{}")

    return tmp_path, job, trial


def start(tmp_path: Path, *args: str, block: Path | None = None) -> subprocess.Popen:
    env = {**os.environ, "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}", "FAKE_DIR": str(tmp_path)}
    command = " ".join(f"'{part}'" for part in (str(WATCHDOG), str(block or REPO / "blocks/tracer"), "--job", str(tmp_path / "job"),
                                                 "--interval", "1", "--grace", "1", *args))
    # a starter that lives as long as the test needs it
    return subprocess.Popen(["bash", "-c", f"({command}) & wd=$!; sleep 8; kill $wd 2>/dev/null; wait $wd; true"],
                           env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def kills(tmp_path: Path) -> list[str]:
    path = tmp_path / "kills.log"
    # one line per signal: "<container> <-TERM|-KILL> <pid>"
    return [line.removeprefix("exec ") for line in path.read_text().splitlines()] if path.exists() else []


def quit_trial(job: Path, name: str, seconds: int, exception: str = "NonZeroAgentExitCodeError", suffix: str = "abcdef1") -> None:
    """A finished trial whose agent exited with an error `seconds` after starting."""
    folder = job / f"{name}__{suffix}"
    folder.mkdir(parents=True)
    (folder / "result.json").write_text(json.dumps({
        "task_name": name, "verifier_result": {"rewards": {"reward": 0.0}}, "exception_info": {"exception_type": exception},
        "agent_execution": {"started_at": "2026-11-27T22:00:00Z",
                            "finished_at": f"2026-11-27T22:{seconds // 60:02d}:{seconds % 60:02d}Z"}}))


def block_with_a_recording_stop(tmp_path: Path) -> Path:
    block = tmp_path / "block"
    (block / "scripts").mkdir(parents=True)
    (block / "scripts" / "stop.sh").write_text('#!/usr/bin/env bash\necho "stop.sh $*" >>"$FAKE_DIR/stop.log"\n')
    (block / "scripts" / "stop.sh").chmod(0o755)
    return block


def test_the_job_is_stopped_when_agents_keep_quitting_right_after_they_start(world):
    """Every model call rejected: each agent gives up within seconds and Harbor moves on to the next
    task, so a quota that ran out consumed 99 trials in three hours. Stopping the job leaves the
    tasks it has not started yet unrun."""
    tmp_path, job, trial = world
    for i in range(1, 5):
        quit_trial(job, f"refused__task-{i}", seconds=26)
    proc = start(tmp_path, block=block_with_a_recording_stop(tmp_path))
    proc.wait(timeout=40)
    stops = (tmp_path / "stop.log").read_text().splitlines()
    assert stops and set(stops) == {"stop.sh --job job"}      # asked for on every pass: the job must not run on unguarded
    log = (job / "stall_watchdog.log").read_text()
    assert "4 tasks whose agent quit within minutes of starting in the last quarter hour: the upstream is refusing their calls" in log


def test_harbors_retries_of_one_or_two_tasks_do_not_stop_the_job(world):
    """Harbor retries a trial whose agent exited with an error: a task with a broken runtime
    makes three quick exits of its own. That is two tasks, not an upstream refusing calls."""
    tmp_path, job, trial = world
    for name in ("broken__task-1", "odd__task-2"):
        for suffix in ("abcdef1", "ghijkl2", "ijklmn3"):
            quit_trial(job, name, seconds=26, suffix=suffix)
    proc = start(tmp_path, block=block_with_a_recording_stop(tmp_path))
    proc.wait(timeout=40)
    assert not (tmp_path / "stop.log").exists()


def test_a_few_quick_exits_do_not_stop_the_job(world):
    tmp_path, job, trial = world
    quit_trial(job, "refused__task-1", seconds=26)
    quit_trial(job, "refused__task-2", seconds=26)
    quit_trial(job, "capped__task-3", seconds=3 * 3600)                      # ran out of its turn budget after three hours
    quit_trial(job, "unbuilt__task-4", seconds=5, exception="RuntimeError")  # the environment never came up
    proc = start(tmp_path, block=block_with_a_recording_stop(tmp_path))
    proc.wait(timeout=40)
    assert not (tmp_path / "stop.log").exists()
    assert "refusing" not in (job / "stall_watchdog.log").read_text()


def test_a_dry_run_reports_the_refusing_upstream_and_stops_nothing(world):
    tmp_path, job, trial = world
    for i in range(1, 5):
        quit_trial(job, f"refused__task-{i}", seconds=26)
    proc = start(tmp_path, "--dry-run", block=block_with_a_recording_stop(tmp_path))
    proc.wait(timeout=40)
    assert not (tmp_path / "stop.log").exists()
    assert "would stop the job" in (job / "stall_watchdog.log").read_text()
    assert not (job / "stall_watchdog.log").read_text().count("watchdog started") > 1


def test_it_ends_only_the_agent_of_a_stalled_trial(world):
    tmp_path, job, trial = world
    trial("stalled__task-1", idle=True, ps=PS_IDLE)
    trial("busy__task-2", idle=True, ps=PS_BUSY)          # a build is running under the agent
    trial("fresh__task-3", idle=False, ps=PS_IDLE)
    trial("finished__task-4", idle=True, ps=PS_IDLE, finished=True)
    proc = start(tmp_path)
    proc.wait(timeout=40)
    log = (job / "stall_watchdog.log").read_text()
    # ended once — TERM, then KILL when the agent is still there — not on every pass
    assert sorted(kills(tmp_path)) == ["stalled__task-1__abcdef1-main-1 -KILL 169", "stalled__task-1__abcdef1-main-1 -TERM 169"]
    assert all("task-1" in line for line in kills(tmp_path)), kills(tmp_path)
    assert "busy__task-2__abcdef1: idle" in log and "a command is running; left alone" in log
    assert "task-3" not in log and "task-4" not in log


def test_a_trial_whose_container_is_gone_is_left_alone(world):
    tmp_path, job, trial = world
    trial("stalled__task-1", idle=True)                   # no process table, not running
    proc = start(tmp_path)
    proc.wait(timeout=40)
    assert kills(tmp_path) == [] and "stalled" not in (job / "stall_watchdog.log").read_text()


def test_dry_run_decides_but_does_nothing(world):
    tmp_path, job, trial = world
    trial("stalled__task-1", idle=True, ps=PS_IDLE)
    proc = start(tmp_path, "--dry-run")
    proc.wait(timeout=40)
    assert kills(tmp_path) == []
    assert "would end agent pid(s) 169" in (job / "stall_watchdog.log").read_text()


def test_a_running_job_counts_as_unfinished_however_early_harbor_wrote_its_result(world):
    tmp_path, job, trial = world
    trial("stalled__task-1", idle=True, ps=PS_IDLE)
    # Harbor writes the job's result.json when the first trial finishes and fills finished_at at the end
    (job / "result.json").write_text('{"finished_at": null, "stats": {"n_trials": 1}}')
    proc = start(tmp_path, "--dry-run")
    proc.wait(timeout=40)
    assert "would end agent pid(s) 169" in (job / "stall_watchdog.log").read_text()
    assert "job finished; exiting" not in (job / "stall_watchdog.log").read_text()


def test_a_finished_job_needs_no_watchdog(world):
    tmp_path, job, trial = world
    trial("stalled__task-1", idle=True, ps=PS_IDLE)
    (job / "result.json").write_text('{"finished_at": "2026-01-01T01:00:00"}')
    proc = start(tmp_path)
    proc.wait(timeout=40)
    assert kills(tmp_path) == [] and "job finished; exiting" in (job / "stall_watchdog.log").read_text()


@pytest.mark.parametrize("flag,value", [("--idle-minutes", "0"), ("--idle-minutes", "x"), ("--grace", "-1"), ("--interval", "0")])
def test_it_refuses_settings_that_would_kill_eagerly(tmp_path, flag, value):
    (tmp_path / "job").mkdir()
    proc = subprocess.run(["bash", str(WATCHDOG), str(REPO / "blocks/tracer"), "--job", str(tmp_path / "job"), flag, value],
                         capture_output=True, text=True)
    assert proc.returncode == 2 and "positive integers" in proc.stderr


def test_a_system_sleep_is_not_a_stall(world):
    """A sleeping laptop dark-wakes for a few seconds every so often. Nothing can
    write during the sleep, so every agent looks stalled in those windows; the
    watchdog once ended twelve trials that way, some after hours of work."""
    tmp_path, job, trial = world
    clock = tmp_path / "clock"
    clock.mkdir()
    for name in ("sleep", "date"):
        (clock / name).write_text(FAKE_CLOCK)
        (clock / name).chmod(0o755)
    trial("stalled__task-1", idle=False, ps=PS_IDLE)         # healthy when the machine goes to sleep
    env = {**os.environ, "PATH": f"{tmp_path / 'bin'}:{clock}:{os.environ['PATH']}", "FAKE_DIR": str(tmp_path)}
    watchdog = subprocess.Popen(["bash", str(WATCHDOG), str(REPO / "blocks/tracer"), "--job", str(job),
                                "--interval", "1", "--grace", "1", "--idle-minutes", "1"], env=env,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.time() + 60
        while len(kills(tmp_path)) < 2 and time.time() < deadline:
            time.sleep(0.2)
    finally:
        watchdog.kill()
        watchdog.wait()
    log = (job / "stall_watchdog.log").read_text().splitlines()
    assert sorted(kills(tmp_path)) == ["stalled__task-1__abcdef1-main-1 -KILL 169", "stalled__task-1__abcdef1-main-1 -TERM 169"]
    slept = next(i for i, line in enumerate(log) if "the machine was suspended for 180 min" in line)
    ended = next(i for i, line in enumerate(log) if "ending agent pid(s)" in line)
    assert slept < ended
    # it acted only once the machine had been awake for the whole idle window
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    awake = time.mktime(time.strptime(log[ended].split()[0], fmt)) - time.mktime(time.strptime(log[slept].split()[0], fmt))
    assert awake >= 60, awake


def copy_into_harness(block: Path, root: Path) -> None:
    root.mkdir(exist_ok=True)
    shutil.copy2(REPO / "scripts" / "harbor_stall_watchdog.sh", root / "harbor_stall_watchdog.sh")


def test_the_evaluator_starts_it_only_when_configured(tmp_path):
    from test_evaluator_repeats import make_stub_tree, run_start_sh
    import yaml
    block, state = make_stub_tree(tmp_path, repeats=1, command_override="")
    copy_into_harness(block, block.parents[1] / "scripts")
    config_path = block / "config.yaml"
    config = yaml.safe_load(config_path.read_text())

    config["runtime_info"]["input"]["harbor_job"]["stall_timeout_minutes"] = 0
    config_path.write_text(yaml.safe_dump(config))
    proc = run_start_sh(block, state)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    job = next((block / "artifacts" / "jobs").glob("harnessjob-*"))
    assert not (job / "stall_watchdog.log").exists()

    config["runtime_info"]["input"]["harbor_job"]["stall_timeout_minutes"] = 5
    config_path.write_text(yaml.safe_dump(config))
    proc = run_start_sh(block, state)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    newest = max((block / "artifacts" / "jobs").glob("harnessjob-*"), key=lambda path: path.stat().st_mtime)
    log = (newest / "stall_watchdog.log").read_text()
    assert "watchdog started: idle threshold 5 min" in log
    # and it was stopped again when the launcher finished
    time.sleep(1)
    alive = subprocess.run(["pgrep", "-f", f"harbor_stall_watchdog.sh .* --job {newest} "], capture_output=True, text=True).stdout
    assert alive.strip() == "", alive


def test_gnu_stat_does_not_crash_on_linux(world):
    """GNU stat accepts `-c %Y` while `-f %m` writes `File: ...` before failing, which must not trigger set -u."""
    tmp_path, job, trial = world
    stat_bin = tmp_path / "bin" / "stat"
    stat_bin.write_text(
        "#!/usr/bin/env bash\n"
        "if [[ \"${1:-}\" == \"-c\" && \"${2:-}\" == \"%Y\" ]]; then\n"
        "  /usr/bin/env python3 -c 'import os, sys; print(int(os.stat(sys.argv[1]).st_mtime))' \"$3\"\n"
        "  exit 0\n"
        "fi\n"
        "printf '  File: \"%s\"\\n' \"${@: -1}\"\n"
        "exit 1\n",
        encoding="utf-8",
    )
    stat_bin.chmod(0o755)
    trial("stalled__task-1", idle=True, ps=PS_IDLE)
    proc = start(tmp_path, "--dry-run")
    proc.wait(timeout=40)
    stderr = proc.stderr.read() if proc.stderr else ""
    assert "unbound variable" not in stderr and "syntax error" not in stderr, stderr
    assert "would end agent pid(s) 169" in (job / "stall_watchdog.log").read_text()

