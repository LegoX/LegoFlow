"""blocks/evaluator/scripts/qualify_tasks.py: qualifying a benchmark's tasks on the host that evaluates them.

A benchmark score means something on a host only for tasks whose untouched base fails the task's own tests and
whose reference solution passes them. The driver builds the Harbor command that runs the qualification agent over
a dataset, reads what the agent wrote in each trial, writes a manifest and the list of tasks an evaluation must
exclude. These tests cover the classification, the manifest and the exclude list over a made-up job, and the
command.
"""

from __future__ import annotations

import importlib.util
import json
import platform
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "blocks" / "evaluator" / "scripts" / "qualify_tasks.py"
spec = importlib.util.spec_from_file_location("qualify_tasks", SCRIPT)
assert spec is not None and spec.loader is not None
qualify = importlib.util.module_from_spec(spec)
spec.loader.exec_module(qualify)


def record(base: float | None, reference: float | None, error: str | None = None,
           solution_exit: int | None = 0, platform: str | None = None) -> dict:
    """What the qualification agent writes for one task."""
    return {"task": "t", "base": None if base is None else {"reward": base, "seconds": 1.0, "note": None},
            "solution_exit": solution_exit, "platform": platform,
            "reference": None if reference is None else {"reward": reference, "seconds": 1.0, "note": None},
            "error": error}


def trial(job: Path, task: str, qualification: dict | None, suffix: str = "AbC123",
          multiplier: float = 1.0) -> Path:
    """A trial directory as Harbor lays it out: its name is the first 32 characters of the task's name and an id,
    its config names the task's directory, and the agent's record lies beside it unless `qualification` is None."""
    tasks = job.parent / "tasks"
    (tasks / task).mkdir(parents=True, exist_ok=True)
    folder = job / f"{task[:32].rstrip('_-')}__{suffix}"
    (folder / "agent").mkdir(parents=True)
    (folder / "config.json").write_text(json.dumps({"task": {"path": str(tasks / task)}, "timeout_multiplier": multiplier}))
    if qualification is not None:
        (folder / "agent" / "qualification.json").write_text(json.dumps({**qualification, "task": task}))
    return folder


def test_each_outcome_of_the_tests_has_its_state() -> None:
    assert qualify.classify(record(0.0, 1.0)) == "sound"                   # the base fails, the reference passes
    assert qualify.classify(record(0.0, 0.0)) == "unpassable"               # no agent can pass the task here
    assert qualify.classify(record(1.0, 1.0)) == "unsound"                  # the untouched base already passes
    assert qualify.classify(record(1.0, 0.0)) == "unsound"
    assert qualify.classify(record(None, 1.0)) == "unresolved"              # the tests wrote no reward
    assert qualify.classify(record(0.0, None)) == "unresolved"              # the solution script did not run
    assert qualify.classify(record(0.0, 1.0, error="RuntimeError: gone")) == "unresolved"
    assert qualify.classify(None) == "unresolved"
    assert qualify.classify(record(0.0, 0.5)) == "unresolved"               # partial credit has no state here


def test_the_manifest_counts_every_task_and_lists_what_an_evaluation_must_exclude(tmp_path: Path, capsys) -> None:
    job = tmp_path / "jobs" / "qualify-swebench-verified-100"
    trial(job, "alpha__repo-1", record(0.0, 1.0, platform="linux/amd64"))
    trial(job, "beta__repo-2", record(0.0, 1.0, platform="linux/amd64"))
    trial(job, "gamma__repo-3", record(0.0, 0.0))
    trial(job, "delta__repo-4", record(1.0, 1.0))
    trial(job, "eps__repo-5", record(0.0, None))
    manifest = qualify.summarize(job, dataset="swebench-verified-100")
    assert (manifest["schema"], manifest["dataset"]) == (qualify.SCHEMA, "swebench-verified-100")
    assert manifest["counts"] == {"sound": 2, "unpassable": 1, "unsound": 1, "unresolved": 1}
    assert manifest["tasks"] == {"alpha__repo-1": "sound", "beta__repo-2": "sound", "gamma__repo-3": "unpassable",
                                 "delta__repo-4": "unsound", "eps__repo-5": "unresolved"}
    assert (manifest["host"]["machine"], manifest["timeout_multiplier"], manifest["docker_platforms"]) == (
        platform.machine(), [1.0], ["linux/amd64"])
    assert qualify.exclude_of(manifest) == ["delta__repo-4", "eps__repo-5", "gamma__repo-3"]
    out, exclude = tmp_path / "m.json", tmp_path / "x.txt"
    assert qualify.main(["summarize", "--job", str(job), "--dataset", "swebench-verified-100",
                         "--out", str(out), "--exclude", str(exclude)]) == 0
    assert json.loads(out.read_text())["tasks"] == manifest["tasks"]
    assert exclude.read_text() == "delta__repo-4 eps__repo-5 gamma__repo-3\n"
    capsys.readouterr()
    assert qualify.main(["exclude", "--manifest", str(out)]) == 0
    assert capsys.readouterr().out.split() == ["delta__repo-4", "eps__repo-5", "gamma__repo-3"]
    broken = tmp_path / "broken.json"
    broken.write_text("{not json")
    for path in (broken, tmp_path / "absent.json"):
        assert qualify.main(["exclude", "--manifest", str(path)]) == 2
    assert "ERROR" in capsys.readouterr().err


def test_a_record_that_cannot_be_read_counts_as_unresolved(tmp_path: Path) -> None:
    folder = trial(tmp_path / "job", "broken", None)
    (folder / "agent" / "qualification.json").write_text("{not json")
    assert qualify.summarize(tmp_path / "job")["tasks"] == {"broken": "unresolved"}


def test_a_task_whose_trial_wrote_no_record_or_whose_name_harbor_truncated_is_still_in_the_manifest(tmp_path: Path) -> None:
    """Harbor names a trial after the first 32 characters of its task's name, and a trial whose image never
    built or whose agent was cancelled has no record. Reading records alone would lose the second kind, which
    is exactly the tasks that fail on this host, and the exclude list would not match the first."""
    job = tmp_path / "jobs" / "q"
    long = "swebenchpro" + "-x" * 20 + "-name-longer-than-32-characters"
    trial(job, long, record(0.0, 1.0))
    trial(job, "never-built__repo-9", None)
    manifest = qualify.summarize(job)
    assert manifest["tasks"] == {long: "sound", "never-built__repo-9": "unresolved"}
    assert qualify.exclude_of(manifest) == ["never-built__repo-9"]
    (truncated,) = [path.name for path in job.iterdir() if path.name.startswith("swebenchpro")]
    assert len(truncated.rsplit("__", 1)[0]) <= 32 and truncated.rsplit("__", 1)[0] != long   # the directory alone could not tell


def test_when_a_task_has_several_trials_the_one_that_saw_a_defect_decides(tmp_path: Path) -> None:
    job = tmp_path / "job"
    trial(job, "flaky__repo-1", record(0.0, 1.0))
    trial(job, "flaky__repo-1", record(0.0, 0.0), suffix="Zx9QwE")
    trial(job, "retried__repo-2", None)
    trial(job, "retried__repo-2", record(0.0, 1.0), suffix="Zx9QwE")
    assert qualify.summarize(job)["tasks"] == {"flaky__repo-1": "unpassable", "retried__repo-2": "sound"}


def test_the_environment_harbor_runs_in_holds_no_credential_and_takes_the_configured_platform(monkeypatch) -> None:
    for name in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_BASE_URL", "HARBOR_EXCLUDE_TASKS", "LF_LLM_API_KEY"):
        monkeypatch.setenv(name, "a-secret-or-an-override")
    for proxy_var, value in (
        ("HTTP_PROXY", "http://proxy.example:8000/"),
        ("HTTPS_PROXY", "http://proxy.example:8000/"),
        ("http_proxy", "http://proxy.example:8000/"),
        ("https_proxy", "http://proxy.example:8000/"),
        ("NO_PROXY", "localhost,127.0.0.1"),
        ("no_proxy", "localhost,127.0.0.1"),
    ):
        monkeypatch.setenv(proxy_var, value)
    inherited = qualify.bare_environment(platform="linux/amd64")
    assert not {"OPENAI_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_BASE_URL", "HARBOR_EXCLUDE_TASKS", "LF_LLM_API_KEY"} & set(inherited)
    for proxy_var in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "NO_PROXY", "no_proxy"):
        assert proxy_var in inherited
    assert inherited["DOCKER_DEFAULT_PLATFORM"] == "linux/amd64"          # as an evaluation's launcher exports it
    monkeypatch.setenv("DOCKER_DEFAULT_PLATFORM", "linux/arm64")
    assert qualify.bare_environment(platform="linux/amd64")["DOCKER_DEFAULT_PLATFORM"] == "linux/amd64"   # the config wins, as in start.sh
    assert qualify.bare_environment()["DOCKER_DEFAULT_PLATFORM"] == "linux/arm64"       # nothing configured: the shell's stays, as in start.sh
    monkeypatch.delenv("DOCKER_DEFAULT_PLATFORM")
    assert "DOCKER_DEFAULT_PLATFORM" not in qualify.bare_environment()


def test_the_command_qualifies_a_dataset_with_the_agent_and_without_verification(tmp_path: Path) -> None:
    harbor = tmp_path / "harbor-uv" / "bin" / "harbor"
    command = qualify.command("swebench-verified-100", tmp_path / "registry.json", tmp_path / "jobs", "qualify-sv100",
                              harbor, n_concurrent=4, version="1.0", timeout_multiplier=2.5)
    assert command[:4] == ["env", f"PYTHONPATH={SCRIPT.parents[3] / 'scripts'}", str(harbor), "run"]
    assert command[command.index("--dataset") + 1] == "swebench-verified-100@1.0"
    assert command[command.index("--registry-path") + 1] == str(tmp_path / "registry.json")
    assert command[command.index("--agent-import-path") + 1] == "qualify_agent:QualifyAgent"
    assert "--disable-verification" in command
    assert command[command.index("--jobs-dir") + 1] == str(tmp_path / "jobs")
    assert command[command.index("--job-name") + 1] == "qualify-sv100"
    assert command[command.index("--n-concurrent") + 1] == "4"
    assert command[command.index("--timeout-multiplier") + 1] == "2.5"
    assert not any("key" in part.lower() or "deepseek" in part.lower() for part in command)
    plain = qualify.command("swebench-verified-100", tmp_path / "r.json", tmp_path / "j", "q", harbor, 2)
    assert plain[plain.index("--dataset") + 1] == "swebench-verified-100"        # no version: no "@"
    assert plain[plain.index("--timeout-multiplier") + 1] == "1"


def registry_of(tmp_path: Path, names: list[str], dataset: str = "bench-100", version: str = "1.0") -> Path:
    path = tmp_path / "registry.json"
    path.write_text(json.dumps([{"name": dataset, "version": version, "tasks": [{"name": n, "path": f"/tasks/{n}"} for n in names]}]))
    return path


def config_of(tmp_path: Path, registry: Path, multiplier: str = "2.5", no_hack: str = "false") -> Path:
    """A block config with the three settings the command reads."""
    path = tmp_path / "config.yaml"
    path.write_text(f"runtime_info:\n  input:\n    task_source:\n      registry_path: '{registry}'\n      version: '1.0'\n"
                    f"      no_hack: {no_hack}\n    harbor_job:\n      timeout_multiplier: {multiplier}\n"
                    "      platform: linux/amd64\n")
    return path


def test_the_tests_get_an_evaluation_s_own_budget_and_harbor_runs_in_a_bare_environment(tmp_path: Path, monkeypatch,
                                                                                       capsys) -> None:
    """A reference solution that passes only with more time than an evaluation gives its tests is not passable
    there, so the tests run under the evaluation's timeout multiplier; image builds and the solution script keep
    generous ones. Harbor itself inherits no model credential."""
    registry = registry_of(tmp_path, ["a"])
    config = config_of(tmp_path, registry)
    seen, harbor = tmp_path / "seen.txt", tmp_path / "harbor"
    harbor.write_text(f'#!/bin/sh\nenv | cut -d= -f1 | sort > {seen}\nprintf "platform=%s\\n" "$DOCKER_DEFAULT_PLATFORM" >> {seen}\n'
                      f'printf "%s\\n" "$@" >> {seen}\n')
    harbor.chmod(0o755)
    monkeypatch.setenv("OPENAI_API_KEY", "not-a-key")
    base = ["command", "--dataset", "bench-100", "--config", str(config), "--registry", str(registry),
            "--harbor", str(harbor), "--jobs-dir", str(tmp_path / "jobs"), "--job-name", "q"]
    assert qualify.main([*base, "--run"]) == 0
    shown = seen.read_text().split()
    assert "OPENAI_API_KEY" not in shown and "PYTHONPATH" in shown
    assert "platform=linux/amd64" in shown
    assert shown[shown.index("--timeout-multiplier") + 1] == "2.5"
    assert shown[shown.index("--environment-build-timeout-multiplier") + 1] == "50"
    assert shown[shown.index("--agent-timeout-multiplier") + 1] == "50"
    monkeypatch.setenv("EVAL_REPAIR_PLATFORM", "linux/arm64")
    assert qualify.main([*base, "--run"]) == 0
    assert "platform=linux/arm64" in seen.read_text().split()          # the repair override wins, as in start.sh
    assert qualify.main([*base, "--harbor", str(tmp_path / "absent"), "--run"]) == 2
    assert "ERROR" in capsys.readouterr().err


def test_the_command_subcommand_prints_a_command_that_runs_from_the_block(tmp_path: Path, capsys) -> None:
    harbor = tmp_path / "harbor"
    registry, jobs = tmp_path / "r.json", tmp_path / "j"
    registry.write_text("[]\n")
    assert qualify.main(["command", "--dataset", "swebench-verified-100", "--registry", str(registry),
                        "--harbor", str(harbor), "--jobs-dir", str(jobs), "--job-name", "q"]) == 0
    shown = capsys.readouterr().out.strip()
    assert shown.startswith("env ") and "--disable-verification" in shown and "--job-name q" in shown


def test_qualifying_the_unremapped_dataset_of_a_hardened_evaluation_is_warned_about(tmp_path: Path, capsys) -> None:
    """With task_source.no_hack an evaluation of swebench-verified runs other images under another dataset name:
    a qualification of the unremapped name would not describe what it scores."""
    registry = registry_of(tmp_path, ["a"], dataset="swebench-verified")
    config = config_of(tmp_path, registry, multiplier="1", no_hack="true")
    assert qualify.main(["command", "--dataset", "swebench-verified", "--config", str(config), "--registry", str(registry),
                         "--harbor", str(tmp_path / "h"), "--jobs-dir", str(tmp_path / "j"), "--job-name", "q"]) == 0
    assert "swebench-verified-nohack" in capsys.readouterr().err


def test_every_task_of_the_registry_is_in_the_manifest_even_one_no_trial_qualified(tmp_path: Path) -> None:
    """Harbor may not start a trial for every task of a dataset (an image that never builds, a run cut short):
    a manifest built from the records alone would leave those out, and so would the exclude list."""
    job, registry = tmp_path / "job", registry_of(tmp_path, ["a", "b", "c"])
    trial(job, "a", record(0.0, 1.0))
    trial(job, "b", record(0.0, 0.0))
    manifest = qualify.summarize(job, dataset="bench-100", registry=registry, version="1.0")
    assert manifest["tasks"] == {"a": "sound", "b": "unpassable", "c": "unresolved"}
    assert manifest["counts"] == {"sound": 1, "unpassable": 1, "unsound": 0, "unresolved": 1}
    assert qualify.exclude_of(manifest) == ["b", "c"]
    assert (manifest["dataset"], manifest["version"], manifest["registry_tasks"]) == ("bench-100", "1.0", 3)


def test_a_registry_entry_that_is_not_there_once_is_refused(tmp_path: Path) -> None:
    registry = registry_of(tmp_path, ["a"], version="2.0")
    with pytest.raises(SystemExit):
        qualify.summarize(tmp_path / "job", dataset="bench-100", registry=registry, version="1.0")
    with pytest.raises(SystemExit):
        qualify.summarize(tmp_path / "job", dataset="bench-100", registry=tmp_path / "missing.json")
