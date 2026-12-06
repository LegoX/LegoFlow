#!/usr/bin/env python3
"""Qualify a benchmark's tasks on the host that will evaluate them.

A benchmark score means something on a host only for the tasks whose untouched base fails the task's own tests and
whose tree with the reference solution passes them. On a task whose reference solution fails, no agent can pass, and
its failure says nothing about the agent; on a task whose base passes, every agent passes for nothing. Both have to
leave an evaluation's denominator, and that can be known only by running the tests on the evaluating host.

`scripts/qualify_agent.py` (QualifyAgent) runs the task's tests twice in the container Harbor starts for a trial:
on the untouched base and on the reference-fixed tree. This driver sends it over a dataset exactly as an evaluation
would resolve it (`--dataset <name>[@<version>] --registry-path <registry.json>`), reads what it wrote, and writes
two files: a manifest with every task's state, and the list an evaluation must exclude.

Usage, from blocks/evaluator:
  python3 scripts/qualify_tasks.py command [--dataset NAME[@VERSION] [--registry PATH]] [--jobs-dir DIR] [--job-name NAME] [--run]
  python3 scripts/qualify_tasks.py summarize --job <job dir> [--dataset NAME] [--version VERSION] [--registry PATH] \
      [--out manifest.json] [--exclude exclude.txt]
  python3 scripts/qualify_tasks.py exclude --manifest <manifest.json>       # the value of HARBOR_EXCLUDE_TASKS

A task is `sound` when its base scores 0 and its reference 1, `unpassable` when the reference does not score 1,
`unsound` when the base scores 1, and `unresolved` when a reward is missing or is not 0 or 1, the record could not
be read, or no trial qualified it at all (a registry given to `summarize` brings every task of the dataset into the
manifest). Only sound tasks are kept. A task with several trials keeps the state that saw a defect.

The conditions are an evaluation's where they decide something: the tests get `harbor_job.timeout_multiplier`, and
`harbor_job.platform` is passed to Docker as `start.sh` passes it. Image builds and the agent's own budget, which
covers the solution script, are multiplied by 50 instead, since neither is a verdict. With `task_source.no_hack` an
evaluation of swebench-verified runs the hardened `swebench-verified-nohack` dataset on other images: qualify that
dataset with the registry `scripts/prepare_nohack.sh` prints.

No model is called and no model credential is passed to Harbor: the command runs in a bare environment.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Iterator

import yaml

SCHEMA = "legoflow.qualification.v1"
STATES = ("sound", "unpassable", "unsound", "unresolved")
RANK = {"unresolved": 0, "sound": 1, "unpassable": 2, "unsound": 3}    # a task with several trials keeps its highest
AGENT = "qualify_agent:QualifyAgent"
BLOCK = Path(__file__).resolve().parents[1]
ROOT = BLOCK.parents[1]
DEFAULT_HARBOR = BLOCK / "artifacts" / "env" / "harbor-uv" / "bin" / "harbor"
DEFAULT_JOBS = BLOCK / "artifacts" / "qualification" / "jobs"
PASSED_ENV = (
    "PATH", "HOME", "USER", "TMPDIR", "LANG", "DOCKER_DEFAULT_PLATFORM", "DOCKER_HOST", "DOCKER_CONTEXT",
    "http_proxy", "https_proxy", "no_proxy", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY",
)
BUILD_MULTIPLIER = "50"          # an image build is no verdict: it may take its time
AGENT_MULTIPLIER = "50"          # the agent's budget covers the solution script and two runs of the tests
HARDENED = {"swebench-verified": "swebench-verified-nohack"}     # what task_source.no_hack makes an evaluation run
SUMMARY = "Qualify a benchmark's tasks on the host that will evaluate them."


def reward_of(record: dict | None, tree: str) -> float | None:
    """The reward the tests gave one tree; None when they wrote none. A reward the tests do not give is an error."""
    tree_record = (record or {}).get(tree)
    reward = tree_record.get("reward") if isinstance(tree_record, dict) else None
    if reward is not None and float(reward) not in (0.0, 1.0):
        raise ValueError(f"the tests gave {reward!r} on the {tree} tree; they write 0 or 1")
    return None if reward is None else float(reward)


def classify(record: dict | None) -> str:
    """One task's state from its record; anything that could not be read, or a reward other than 0 or 1 (a task
    with partial credit), is `unresolved`."""
    if record is None or record.get("error"):
        return "unresolved"
    try:
        base, reference = reward_of(record, "base"), reward_of(record, "reference")
    except ValueError:
        return "unresolved"
    if base is None or reference is None:
        return "unresolved"
    if base == 1.0:
        return "unsound"
    return "sound" if reference == 1.0 else "unpassable"


def host() -> dict:
    """The host whose verdicts the manifest records."""
    return {"machine": platform.machine(), "system": platform.system()}


def registry_tasks(registry: Path, dataset: str, version: str | None) -> list[str]:
    """The task names of one dataset entry of a Harbor registry, sorted; exactly one entry must match."""
    try:
        entries = json.loads(registry.read_text(encoding="utf-8"))
    except (OSError, ValueError) as failure:
        print(f"ERROR: cannot read registry {registry}: {failure}", file=sys.stderr)
        sys.exit(2)
    matching = [entry for entry in entries if isinstance(entry, dict) and entry.get("name") == dataset
                and (version is None or str(entry.get("version")) == version)]
    if len(matching) != 1:
        print(f"ERROR: expected exactly one registry entry named {dataset!r}"
              f"{f' version {version!r}' if version else ''} in {registry}, found {len(matching)}", file=sys.stderr)
        sys.exit(2)
    return sorted({str(task["name"]) for task in matching[0].get("tasks") or [] if isinstance(task, dict) and task.get("name")})


def trials_of(job: Path) -> Iterator[tuple[str, dict | None, dict]]:
    """Each trial of a job: the name of the task Harbor ran, the record the agent wrote beside it (None when it
    wrote none: the image never built, or the agent was cancelled), and the trial's config. The name comes from
    the config: Harbor names a trial's directory after the first 32 characters of its task, which does not always
    tell tasks apart, and the exclude list has to match the whole name."""
    for path in sorted(job.glob("*/config.json")):
        try:
            config = json.loads(path.read_text(encoding="utf-8"))
            name = Path(config["task"]["path"]).name
        except (OSError, ValueError, KeyError, TypeError):
            config, name = {}, path.parent.name.rsplit("__", 1)[0]
        try:
            record = json.loads((path.parent / "agent" / "qualification.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            record = None
        yield name, record if isinstance(record, dict) else None, config if isinstance(config, dict) else {}


def summarize(job: Path, dataset: str | None = None, registry: Path | None = None,
              version: str | None = None) -> dict:
    """The manifest of one qualification job: every task's state and the counts. With a registry, every task of
    the dataset entry is in the manifest: one no trial qualified stays `unresolved`, so it is excluded too."""
    names = registry_tasks(registry, dataset, version) if registry and dataset is not None else []
    tasks: dict[str, str] = {name: "unresolved" for name in names}
    multipliers: set = set()
    platforms: set = set()
    for name, record, config in trials_of(job):
        state = classify(record)
        if name not in tasks or RANK[state] > RANK[tasks[name]]:
            tasks[name] = state
        if isinstance(config.get("timeout_multiplier"), (int, float)):
            multipliers.add(config["timeout_multiplier"])
        if record and record.get("platform"):
            platforms.add(str(record["platform"]))
    counts = {state: sum(1 for value in tasks.values() if value == state) for state in STATES}
    return {"schema": SCHEMA, "dataset": dataset, "version": version, "registry": str(registry) if registry else None,
            "registry_tasks": len(names) if registry else None, "job": str(job), "host": host(),
            "timeout_multiplier": sorted(multipliers), "docker_platforms": sorted(platforms),
            "counts": counts, "tasks": tasks}


def exclude_of(manifest: dict) -> list[str]:
    """The tasks an evaluation must leave out: every one that is not sound."""
    return sorted(task for task, state in manifest["tasks"].items() if state != "sound")


def command(dataset: str, registry: Path, jobs_dir: Path, job_name: str, harbor: Path = DEFAULT_HARBOR,
            n_concurrent: int = 2, version: str | None = None, timeout_multiplier: float = 1.0) -> list[str]:
    """Harbor's command for one qualification: the dataset an evaluation resolves, the qualification agent, no
    verifier (the agent runs the tests itself), no retries. The tests get an evaluation's own timeout multiplier:
    a reference that passes only with more time is not passable there."""
    spec = f"{dataset}@{version}" if version else dataset
    return ["env", f"PYTHONPATH={ROOT / 'scripts'}", str(harbor), "run", "--dataset", spec,
            "--registry-path", str(registry), "--jobs-dir", str(jobs_dir), "--job-name", job_name,
            "--n-concurrent", str(n_concurrent), "--agent-import-path", AGENT, "--disable-verification",
            "--timeout-multiplier", f"{timeout_multiplier:g}", "--agent-timeout-multiplier", AGENT_MULTIPLIER,
            "--environment-build-timeout-multiplier", BUILD_MULTIPLIER, "--max-retries", "0", "--quiet", "--yes"]


def bare_environment(platform: str | None = None) -> dict[str, str]:
    """What Harbor and its containers may inherit: strips model keys, model endpoints, and task overrides while
    preserving outbound HTTP/HTTPS network proxy variables needed for Docker BuildKit and git behind firewalls.
    An image platform given here goes in over whatever the shell holds, as `start.sh` exports the config's."""
    inherited = {name: os.environ[name] for name in PASSED_ENV if os.environ.get(name)}
    if platform:
        inherited["DOCKER_DEFAULT_PLATFORM"] = platform
    return inherited


def config_value(config: Path, dotted: str) -> str:
    """One leaf of a block config by dotted path; empty when unset."""
    try:
        node = yaml.safe_load(config.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as failure:
        print(f"ERROR: cannot read {config}: {failure}", file=sys.stderr)
        sys.exit(2)
    for part in dotted.split("."):
        node = node.get(part) if isinstance(node, dict) else None
    return "" if node is None else str(node)


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=SUMMARY)
    sub = parser.add_subparsers(dest="subcommand", required=True)
    run = sub.add_parser("command", help="print, or run, the Harbor command that qualifies a dataset")
    run.add_argument("--dataset", required=True, help="dataset name as an evaluation resolves it")
    run.add_argument("--version", help="dataset version (default: the config's)")
    run.add_argument("--registry", type=Path, help="Harbor registry.json (default: the config's task_source.registry_path)")
    run.add_argument("--jobs-dir", type=Path, default=DEFAULT_JOBS)
    run.add_argument("--job-name", help="default: qualify-<dataset>[-<version>]")
    run.add_argument("--harbor", type=Path, default=DEFAULT_HARBOR)
    run.add_argument("--n-concurrent", type=int, default=2)
    run.add_argument("--timeout-multiplier", type=float,
                     help="for the tests (default: the config's harbor_job.timeout_multiplier, as an evaluation runs them)")
    run.add_argument("--config", type=Path, default=Path(os.environ.get("EVAL_CONFIG") or BLOCK / "config.yaml"))
    run.add_argument("--run", action="store_true", help="run the command in a bare environment instead of printing it")
    add = sub.add_parser("summarize", help="read a qualification job; write its manifest and exclude list")
    add.add_argument("--job", type=Path, required=True)
    add.add_argument("--dataset", help="recorded in the manifest; with --registry, the entry reconciled with the job")
    add.add_argument("--version", help="dataset version of the registry entry")
    add.add_argument("--registry", type=Path, help="Harbor registry.json: every task of the dataset entry enters the manifest")
    add.add_argument("--out", type=Path, help="default: <job>/qualification.json")
    add.add_argument("--exclude", type=Path, help="default: <job>/exclude.txt")
    show = sub.add_parser("exclude", help="print the value of HARBOR_EXCLUDE_TASKS for a manifest")
    show.add_argument("--manifest", type=Path, required=True)
    return parser.parse_args(argv)


def resolved(args: argparse.Namespace) -> dict:
    """What the command needs, with the config's values where an argument is absent: the dataset name, its
    version, the registry, the job name and the timeout multiplier an evaluation's tests get."""
    config = args.config if args.config.is_absolute() else BLOCK / args.config
    version = args.version or config_value(config, "runtime_info.input.task_source.version") or None
    registry = args.registry or Path(config_value(config, "runtime_info.input.task_source.registry_path"))
    if not registry.is_absolute():
        registry = BLOCK / registry
    if not registry.is_file():
        print(f"ERROR: no Harbor registry at {registry}", file=sys.stderr)
        sys.exit(2)
    try:
        multiplier = float(args.timeout_multiplier or config_value(config, "runtime_info.input.harbor_job.timeout_multiplier") or 1)
    except ValueError:
        print("ERROR: runtime_info.input.harbor_job.timeout_multiplier is not a number", file=sys.stderr)
        sys.exit(2)
    return {"dataset": args.dataset, "version": version, "registry": registry, "config": config,
            "job_name": args.job_name or f"qualify-{args.dataset}{('-' + version) if version else ''}",
            "timeout_multiplier": multiplier}


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv if argv is not None else sys.argv[1:])
    if args.subcommand == "command":
        chosen = resolved(args)
        hardened = HARDENED.get(args.dataset)
        if hardened and config_value(chosen["config"], "runtime_info.input.task_source.no_hack").lower() == "true":
            print(f"WARNING: task_source.no_hack is true: an evaluation of {args.dataset} runs the hardened dataset "
                  f"{hardened} on other images. Qualify that dataset, with the registry scripts/prepare_nohack.sh "
                  "prints.", file=sys.stderr)
        built = command(chosen["dataset"], chosen["registry"], args.jobs_dir, chosen["job_name"], args.harbor,
                        args.n_concurrent, chosen["version"], chosen["timeout_multiplier"])
        if not args.run:
            print(shlex.join(built))
            return 0
        if not args.harbor.is_file():
            print(f"ERROR: no Harbor at {args.harbor}", file=sys.stderr)
            return 2
        args.jobs_dir.mkdir(parents=True, exist_ok=True)
        platform_ = os.environ.get("EVAL_REPAIR_PLATFORM") or config_value(chosen["config"], "runtime_info.input.harbor_job.platform") or None
        return subprocess.run(built, env=bare_environment(platform_), check=False).returncode
    if args.subcommand == "summarize":
        if not args.job.is_dir():
            print(f"ERROR: no qualification job at {args.job}", file=sys.stderr)
            return 2
        if args.registry and not args.dataset:
            print("ERROR: --registry needs --dataset", file=sys.stderr)
            return 2
        manifest = summarize(args.job, args.dataset, args.registry, args.version)
        out = args.out or args.job / "qualification.json"
        exclude = args.exclude or args.job / "exclude.txt"
        out.write_text(json.dumps(manifest, indent=1) + "\n", encoding="utf-8")
        excluded = exclude_of(manifest)
        exclude.write_text(" ".join(excluded) + ("\n" if excluded else ""), encoding="utf-8")
        counts = manifest["counts"]
        print(f"qualified {len(manifest['tasks'])} tasks on {manifest['host']['machine']}: "
              f"{counts['sound']} sound, {counts['unpassable']} unpassable here, {counts['unsound']} unsound, "
              f"{counts['unresolved']} unresolved; manifest {out}; to exclude {len(excluded)} ({exclude})")
        return 0
    try:
        manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
        tasks = manifest["tasks"]
    except (OSError, ValueError, KeyError, TypeError) as failure:
        print(f"ERROR: cannot read the manifest {args.manifest}: {failure}", file=sys.stderr)
        return 2
    print(" ".join(sorted(task for task, state in tasks.items() if state != "sound")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
