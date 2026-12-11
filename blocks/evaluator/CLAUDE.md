# evaluator

Runs registered evaluation benchmarks (SWE-bench Verified, SWE-bench Multilingual,
SWE-bench Pro, Terminal-Bench 2.0, plus 100-task subsets and a handful of
general coding benchmarks) through Harbor against a configurable upstream LLM.
It also accepts Terminal Curator's generated local registry through the same
benchmark interface.

This repo is organized as a tree of blocks. The root directory is the root block; every directory under `blocks/` is a child block. Each block is operated by a dedicated agent that reads its own `CLAUDE.md`, and follows the principles in `<repo_root>/.claude/plugins/root-plugin/resources/BLOCK_DEFINITION.md` (resolve from the repo root, not from this block's directory). Every agent with this repo SHOULD READ that file before any actions.

## Block Identity

- **Name**: evaluator
- **Role**: Evaluator - runs Harbor benchmarks end-to-end and stores per-task results / trajectories
- **Parent**: legoflow
- **Children**: none (leaf block)

## What To Read First

1. `config.yaml` — block identity, Harbor config, runtime values (one-shot per run; live state in `artifacts/index.yaml`)
2. `memory/overview.mdx` — current state narrative

## Input/Output Contract

**Inputs** (read from `config.yaml`):
- `meta_info.repositories.harbor`: Harbor Git URL, branch, commit, path, and read-only policy
- `meta_info.environment`: Harbor uv environment path and LiteLLM venv path
- `runtime_info.input.llm_api`: raw upstream API config (model, api_base_url, api_key, optional token costs) — used to build the per-job LiteLLM proxy config
- `runtime_info.input.litellm_proxy`: LiteLLM config template, port, and master key
- `runtime_info.input.task_source`: benchmark selection — `provider: harbor_registry`, `dataset_name` (one of `swebench-verified`, `swebench-verified-100`, `swebench_multilingual`, `swebench_multilingual-100`, `swebenchpro`, `swebenchpro-100`, `terminal-bench`, `aider-polyglot`, `livecodebench`, `humanevalfix`, `bigcodebench-hard-complete`), `version`, `registry_path` pointing at `repos/harbor/registry.json`, and `no_hack` (`false` by default; when `true`, remap `swebench-verified` to the local hardened `swebench-verified-nohack` registry with agent egress allowlisted to the LiteLLM host)
- `runtime_info.input.harbor_job`: jobs directory, concurrency, retries, timeout multiplier, optional `n_tasks` smoke cap
- `runtime_info.input.agent`: agent name, version, runtime image, max turns, temperature
- `runtime_info.input.agent.import_path` (optional): a Harbor import path for another agent built on the block's own (default per `agent.name`); `runtime_info.input.agent.kwargs` (default `{}`): extra agent keyword arguments, passed as Harbor `--ak` after the agent's own flags. Together they run, for example, the fork agent (`scripts/fork_agent.py` at the repository root, started with `PYTHONPATH=<repository>/scripts`), which continues a finished trial of each task from where it stopped: `fork_map` gives each task the trial to continue and `fork_message_file` the message to continue it from.
- `runtime_info.input.env_extra.HARBOR_EXCLUDE_TASKS`: space-separated list of task IDs Harbor must skip (prior timeouts/OOMs)

**Outputs** (written to `config.yaml` → `runtime_info.output`):
- `eval_results_dir`: Harbor job directories with per-task evaluation outputs at `artifacts/jobs/<job>/<task>/{agent,verifier}/`, plus LiteLLM trajectory logs at `artifacts/jobs/<job>/<task>/agent/litellm-trajectory.jsonl`

## Benchmark Selection

The evaluator block is registry-driven: it does not stage tasks locally. Switch benchmark
by editing two fields in `config.yaml → runtime_info.input.task_source`:

| `dataset_name` | `version` | Tasks | Source |
|---|---|---|---|
| `swebench-verified` | `1.0` | 500 | human-validated SWE-bench |
| `swebench-verified-100` | `1.0` | 100 | 100-task subset of swebench-verified |
| `swebench_multilingual` | `1.0` | 300 | multilingual SWE-bench |
| `swebench_multilingual-100` | `1.0` | 100 | random subset of swebench_multilingual (seed=42) |
| `swebenchpro` | `1.0` | 731 | SWE-bench Pro multi-language |
| `swebenchpro-100` | `1.0` | 100 | 100-task subset of swebenchpro |
| `terminal-bench` | `2.0` | 89 | Terminal-Bench 2.0 |
| `aider-polyglot` | `1.0` | 225 | polyglot code editing |
| `livecodebench` | `6.0` | 100 | competitive programming |
| `humanevalfix` | `1.0` | 164 | bug fixing on HumanEval programs |
| `bigcodebench-hard-complete` | `1.0.0` | 145 | function-level code completion (hard split) |

Harbor resolves `(dataset_name, version)` against the configured `registry_path`.
The default is `repos/harbor/registry.json`; remote entries fetch their task data
automatically. A local registry can reference existing task directories without
an upload or a task-staging step.

### Terminal Curator's verified task pool

After Terminal Curator publishes a passing batch, select these fields under
`runtime_info.input` in Evaluator's full config or private `EVAL_CONFIG` profile:

```yaml
task_source:
  provider: harbor_registry
  dataset_name: terminal-curator
  version: "1.0"
  registry_path: ../terminal-curator/artifacts/tasks/registry.json
  no_hack: false
job_analysis:
  enabled: false
```

`terminal-curator.output.eval_registry` and this block's
`dependencies.from.task_source.registry_path` declare the mirrored conditional
hand-off, active for `dataset_name: terminal-curator`. The generated registry
lists only manifest-verified tasks with absolute immutable-batch paths. Ensure
those paths are readable on this block's execution host; a later publication
does not change the task paths already loaded by a job.

`no_hack` must be false for this dataset: its remap applies only to SWE-bench
Verified. Set `job_analysis.enabled: false` because the SWE gold-data analysis
does not describe terminal pytest verifiers. Raw rewards, trial exceptions,
and trajectories remain available. Use the ordinary evaluator check/run
workflow with its configured model/agent; evaluating this registry does not
automatically run Terminal Curator.

Set `task_source.no_hack: true` to run the hardened SWE-Bench Verified variant
(`swebench-verified-nohack`): `start.sh` calls `scripts/prepare_nohack.sh` to
generate the local dataset/registry if missing, then passes
`--agent-extra-allowed-host` so agent egress is limited to the LiteLLM host
(verifier stays public). Currently supports `swebench-verified` only — the
`-100` subset is rejected (cap a smoke run with `harbor_job.n_tasks` instead).
Refresh with `NOHACK_REFRESH=1`. Details: Harbor `docs_dev/network-policy-nohack.md`
and docs page [Select Benchmark](docs/content/docs/usage/select-benchmark.mdx).

For smoke runs you can either pick a `-100` subset above, or set
`runtime_info.input.harbor_job.n_tasks` to a small integer (Harbor will cap the run).

### Other registry entries

The table above is the **curated** set — these are the benchmarks validated to
run end-to-end under `agent.name: custom-claude-code`. The full
`registry.json` contains ~80 more entries (e.g. `aider-polyglot`,
`bigcodebench-hard-complete`, `livecodebench`, `terminal-bench-pro`,
`swesmith`, `swtbench-verified`, plus many non-code benchmarks like
`gpqa-diamond`, `aime`, `gaia`, `lawbench`, …). The scripts will accept any
of them as `dataset_name` without code changes, but two caveats apply:

- **Agent compatibility is your problem.** Math/MCQ/QA benchmarks (`aime`,
  `gpqa-diamond`, `simpleqa`, `mmau`, …) and benchmarks that ship their own
  agent runtime (`gaia`, `mlgym-bench`, `replicationbench`, …) generally do
  not work as-is with the custom Claude Code agent configured here. Verify
  against the adapter README under Harbor's `adapters/<name>/` before adding
  one to a production run profile.
- **List the full set with:**
  `python3 -c 'import json; [print(e["name"]+"@"+e["version"]) for e in json.load(open("repos/harbor/registry.json"))]'`

## Evaluating a custom local model (vLLM + LiteLLM)

By default this block evaluates a remote upstream API (`runtime_info.input.llm_api.api_base_url`).
To benchmark a **local checkpoint** (e.g. an SFT/RL output) instead, serve it with
vLLM and point `llm_api` at it — no code change to `start.sh` is needed, because
the block only ever talks to an OpenAI/Anthropic-compatible HTTP endpoint.

Topology (the evaluator node is CPU-only, so vLLM must run elsewhere):

```
eval node (CPU)                                  GPU node
  agent container → eval LiteLLM :4101  ─────────▶ vLLM :8000/v1  (local ckpt)
                    (start.sh, trajectory_logger)   api_base_url
```

The model-serving layer is **vLLM only**. Do not start a second LiteLLM next to
vLLM — `start.sh` already runs the per-job LiteLLM proxy (with `trajectory_logger`,
sticky routing, Anthropic-format support); a second proxy would collide on the
port and bypass that logging.

Steps:

0. **One-time, on the GPU node**, create the vLLM conda env (the evaluator node's
   `/evaluator:setup` does *not* build this — it only builds the CPU-side Harbor uv
   env + LiteLLM venv). For a standard bf16/fp16 checkpoint a plain pip install
   is enough:
   ```bash
   conda create -y -n vllm_0.18.1 python=3.12
   conda activate vllm_0.18.1
   pip install vllm==0.18.1
   ```
   Only FP8 models with custom kernels (e.g. GLM-5.1-FP8) need the heavy
   source build in `repos/harbor/scripts/serve_llm/install_vllm_32b717_cu128.sh`.
   `serve_local_model.sh` activates `$VLLM_CONDA_ENV` (default `vllm_0.18.1`)
   and errors with this exact recipe if `vllm` isn't found.

1. **On a GPU node**, serve the checkpoint:
   ```bash
   bash scripts/serve_local_model.sh   # runs in foreground; use tmux
   ```
   The checkpoint path and served name are read from `config.yaml →
   runtime_info.input.local_model_serving` (`model_path` / `model_name`) — that
   is the source of truth, not a hardcoded script default. Key settings are
   env-overridable (`MODEL_PATH`, `MODEL_NAME`, `VLLM_PORT`,
   `TENSOR_PARALLEL_SIZE`, `API_KEY`, `VLLM_CONDA_ENV`,
   `TOOL_CALL_PARSER`, `LANGUAGE_MODEL_ONLY`, `GDN_PREFILL_BACKEND`, …);
   it serves on `:8000` by default. When ready it prints the exact `llm_api`
   block to paste.
2. **On the evaluator node**, confirm the active `config.yaml →
   runtime_info.input.llm_api` matches the local-vLLM recipe: set
   `api_base_url: http://<GPU_NODE_IP>:8000/v1`, `model: openai/<MODEL_NAME>`,
   `api_key` matching vLLM's `--api-key`, and costs to `0.0`.
3. Run `scripts/dryrun.sh`, then `scripts/probe_llm_completion.sh` to send a
   real completion and verify the endpoint. `scripts/start.sh` repeats both
   launch gates before starting Harbor.

## Repos

- `repos/harbor/`: pinned tracked submodule containing the Harbor runtime and `registry.json`; never edit its managed worktree in place.

## How To Run

- `scripts/update_repos.sh`: clone or update repos/harbor at the pinned commit.
- `scripts/dryrun.sh`: validate config, Harbor repo state, environments, model API, and confirm the configured `(dataset_name, version)` exists in the configured `registry_path` (also validates `no_hack` when enabled).
- `scripts/start.sh`: run dryrun + real-completion preflight → generate LiteLLM config → start proxy on `runtime_info.input.litellm_proxy.port` → run Harbor job with `--dataset <name>@<version> --registry-path …` and any `--exclude-task-name` flags from `HARBOR_EXCLUDE_TASKS` → **post-eval job analysis** (unless disabled). When `task_source.no_hack: true`, also prepares the local nohack registry and passes `--agent-extra-allowed-host`.
- `scripts/prepare_nohack.sh`: generate the local `swebench-verified-nohack` dataset + registry (called by `start.sh` when `no_hack` is true; `NOHACK_REFRESH=1` forces regenerate).
- `scripts/analyze_job.sh [<job_dir>]`: run the Harbor `job_analysis` pipeline on a completed job and write results into `<job_dir>/analysis/` (the layout the dashboard reads). No arg → newest job under `jobs_dir`. Safe to re-run and to run on old jobs. `start.sh` calls this automatically after each eval (non-fatal). If the gold dataset is missing it auto-invokes `prepare_dataset.sh` first (disable with `JOB_ANALYSIS_PREPARE_DATASET=0`).
- `scripts/prepare_dataset.sh [<dataset_name>]`: generate a Harbor gold dataset under `artifacts/datasets/<gold_base>/` for analysis — step 1 runs the matching `repos/harbor/adapters/<name>` adapter (from HuggingFace) to produce `tests/config.json` gold; step 2 runs `repos/harbor/scripts/task_analysis/tag_task_metadata.py` to complete each `task.toml`'s `[language, area, topic, bug_class]` + difficulty tags via an LLM. Idempotent (skips populated datasets unless `PREP_FORCE=1`). Tagging is best-effort: gold is still produced if it fails.
- `scripts/clean.sh`: remove disposable logs and generated proxy state while preserving jobs, prepared datasets, runtime extractions, environments, archives, `index.yaml`, and the RSI loop memory (`loop/`, `weakness/`, `reserve/`, `response_matrix.jsonl`, `bench_identity/`). `--all` wipes `artifacts/` entirely except git-tracked files and the loop memory, confirming twice.

Evaluator scripts need PyYAML in the runtime Python (used by inline `python3 -` config readers). If you see `ERROR: PyYAML is required`, `pip install pyyaml` into the active interpreter.

## Job Analysis

After each eval, `start.sh` runs `scripts/analyze_job.sh "$JOB_DIR"` to produce
attribution/scoring artifacts under `<job_dir>/analysis/` — the exact files the
dashboard (`dashboard/server.py`) reads: `report_failed/resolved.json`,
`report_task_analysis.json`, `traj_analysis/score_comparison.json`,
`instance_analysis/{summary,correlations}.json`, `instances.jsonl`, and a
self-contained `analysis_config.yaml`.

- **Opt-out**: set `runtime_info.input.job_analysis.enabled: false` in `config.yaml`.
- **Non-fatal**: a failed analysis never fails a completed eval run.
- **Cost**: LLM judge is off by default → pure-CPU, zero token cost. Enable with
  `JOB_ANALYSIS_JUDGE=1` (needs `ANTHROPIC_API_KEY`).
- **Engine**: uses `artifacts/env/harbor-uv` (has `scipy`+`pyyaml`); the read-only
  Harbor repo is only `cd`-ed into for `from src...` imports — all output lands in
  the writable job dir.
- **Gold dependency / auto-generation**: the pipeline needs the gold dataset at
  `artifacts/datasets/<gold_base>/` (per-instance `<id>/tests/config.json`). When
  absent, `analyze_job.sh` auto-runs `scripts/prepare_dataset.sh <dataset_name>`
  (adapter → tagger) to build it, then proceeds; if it still can't be produced it
  **skips cleanly** instead of crashing. Supported datasets:
  `swebench-verified` (adapter `swebench`, HF `princeton-nlp/SWE-bench_Verified`),
  `swebench_multilingual` (HF `SWE-bench/SWE-bench_Multilingual`),
  `swebenchpro` (HF `ScaleAI/SWE-bench_Pro`); `-100` subsets map to the same base.
  Generation needs network (HuggingFace) and the `harbor-uv` env (has `datasets` +
  `swebench`). No Docker — only the gold metadata files are written.
- **Tagging model**: `tag_task_metadata.py` POSTs to `<base_url>/chat/completions`
  and parses a JSON object — it needs a model that returns **clean JSON**. The
  default endpoint is the block's `llm_api`. A reasoning model that emits
  `<think>…` (e.g. `Qwen3.5-35B-A3B` served with thinking on) produces unparseable output
  and tags fail; point tagging at a JSON-clean / instruct endpoint via
  `PREP_TAG_BASE_URL` / `PREP_TAG_MODEL` / `PREP_TAG_API_KEY`. Tagging failure does
  not lose the gold — analysis still runs, only Language/Area breakdown is limited.
- **Caveat (Harbor-managed)**: `task_analysis` domain classification relies on
  `repos/harbor/scripts/job_analysis/src/task_analysis/classifier.py`'s repo→domain
  map, which is Python-SWE-bench-Verified-centric. For multilingual repos
  (apache/druid, lucene, …) domain falls back to `other`. Any local customization
  of that classifier is overwritten by `update_repos.sh` — keep such tweaks out of
  the read-only repo.

## RSI Loop (repeats, weakness report, identity index — default off)

Evaluator is the loop's measurement point:

- **`runtime_info.input.harbor_job.repeats`** (default `1`): `k > 1` runs the
  Harbor + analyze section k times sequentially, **restarting the LiteLLM
  proxy per repeat** (its trajectory root is fixed at fork time) — stochastic
  repeats at agent temperature 1.0 that feed the variance-gated decision rule:
  a tag directive fires only when its delta clears the measured between-repeat
  noise floor. Join per-task rewards across repeats by `result.json`'s
  `task_name`, never by trial-directory prefix.
- **Post-run builders** (CPU-only, zero tokens): `scripts/build_weakness_report.py`
  writes `artifacts/weakness/weakness_report.json` (`legoflow.weakness.v1`:
  noise floor, per-tag pass rates with Wilson CIs, `failure_mix` from
  online-eligible fields only, `directives_blocked`), appends an immutable
  copy under `artifacts/weakness/history/`, a measurement row to
  `artifacts/loop/ledger.yaml`, and rows to `artifacts/response_matrix.jsonl`.
  `--placebo <seed>` emits a schema-identical permuted report for blinded
  control arms. Only the weakness report is wired into `start.sh` (the k>1
  repeat loop plus the EXIT-trap salvage path), so a partial round still
  reports; `scripts/build_identity_index.py` writes
  `artifacts/bench_identity/<base>.identity.json` for curator-side
  decontamination and is rebuilt by `prepare_dataset.sh` itself: its
  `rebuild_identity_index()` runs at all three completion paths (full tagged
  build, `PREP_SKIP_TAGGING=1` gold-only exit, no-LLM-endpoint gold-only
  exit), best-effort so a failed rebuild warns and leaves decontamination
  fail-closed rather than losing the gold (covered by
  `test_prepare_dataset_wires_identity_index_rebuild` in
  `tests/test_evaluator_weakness.py`).
- **Repair passes in a report**: `--jobs <job> <job>-rpr1 …` is one repeat. A repair pass (`scripts/harbor_repair.sh`) re-runs what its job could not measure and only fills in; it is never a second sample of the model. A trial whose agent never worked on the task (the environment failed, the agent process died or quit within minutes of starting) is still scored by the verifier, and that 0 is left out of every rate: the task is listed with its exception and counts in no denominator until something measures it (`measured_in` says per repeat whether it was); a tag none of whose tasks was measured is listed with a null pass rate and blocked as `unmeasured`. One quota that ran out left 51 such trials in a 60-task job. The rule is `scripts/harbor_trial_status.py`'s, the one the repair pass decides by. A report is written once per checkpoint and repeat: a repair pass is counted under the job it repaired, so a report written before a hand-run repair pass and one written after it are the same measurement, and the second is refused. `rsi_round.sh report` also refuses to run while a repair pass of the closing eval is still running.
- **Audit slice**: `scripts/make_audit_slice.py` freezes a seeded stratified
  slice (`artifacts/reserve/audit_slice.txt` + `audit_slice.meta.json`;
  served through the frozen `legoflow-audit` Harbor registry).
  Audit-slice IDs are excluded from every directive-feeding aggregate and are
  the only readout promotion decisions trust.
- **Outputs `weakness_report` and `benchmark_identity_index`** feed curator
  conditionally (the `to:` mirrors activate only while curator enables
  `targeting` / `decontam`). **`local_model_serving.from_trainer_checkpoint`**
  (optional edge from `trainer.output.checkpoint_path`) is preferred by
  `serve_local_model.sh` when non-empty; `model_path` remains the live
  external knob for checkpoints outside the loop.

`artifacts/loop/`, `artifacts/weakness/history/`, the two audit-slice files,
the per-round `artifacts/response_matrix.jsonl` (M2's IRT seed),
`artifacts/eval_split/` and `artifacts/bench_identity/` are loop memory: a
local run record on the machine that runs the loop, never committed. Like
everything else under `artifacts/` they stay ignored, and `scripts/clean.sh`
keeps them in both modes, so `--all` cannot wipe loop history. Back them up
with the machine: nothing else does.

## Launch resilience and retries (on by default)

- `runtime_info.input.harbor_job.agent_timeout_multiplier` (default null = follow `timeout_multiplier`): stretches only the agent's execution timeout (Harbor `--agent-timeout-multiplier`). A slow gateway needs hours per trial — 50 gives 30,000 s — without also stretching build and verifier waits.
- `runtime_info.input.harbor_job.max_concurrent` (default null): operator cap on `n_concurrent`. Independent of it, every launch counts Docker's free network pools (`scripts/docker_capacity.sh`): a trial holds one pool, leaks from interrupted runs are pruned, and `n_concurrent` is lowered to what is free.
- `runtime_info.input.harbor_job.platform` (default null): one image platform for every environment of the job, e.g. `linux/amd64` on an arm64 host for tasks whose Dockerfiles only build for amd64. The agent then needs an amd64 runtime too — leave `agent.runtime_host_path` empty so the runtime image is mounted.
- `runtime_info.input.harbor_job.stall_timeout_minutes` (default 45, 0 = off): an agent that has completed no LLM call and has no command running for this long is waiting on a connection that will never answer (seen with OpenCode, which has no request timeout: 2 of 4 trials in a two-hour window, each set to hold its container for the whole agent budget). `scripts/harbor_stall_watchdog.sh` ends that agent process so Harbor's own retry reruns the trial; a build or test suite running under the agent is never touched. System sleep is not a stall: after a suspension the watchdog rests for the same interval before it judges any trial again (a sleeping laptop that dark-wakes every so often otherwise loses every running trial). Its log is `<job>/stall_watchdog.log`. The same watchdog stops the whole job when four different tasks have an agent that quit within minutes of starting, all in the last quarter of an hour, which is what an upstream that rejects every call looks like (a quota that ran out at night consumed 99 trials in three hours): the tasks the job had not started stay unrun, for a repair pass once the upstream answers. Counted by task and over that window because Harbor's own retries turn one task with a broken runtime into three such trials. The watchdog keeps watching afterwards.
- `runtime_info.input.harbor_job.repair_passes` (default 0): after the run, re-run the tasks whose every trial died of infrastructure or gave up after one turn (`scripts/harbor_repair.sh` at the repo root, deciding with `scripts/harbor_trial_status.py`). Each pass is a job of its own named `<job>-rpr<N>`; hand consumers every job that should count. A trial whose agent ran out of its turn budget is kept, not re-run: Claude Code exits with an error code there, which Harbor records as an agent error, but a re-run is handed the same budget.
- `runtime_info.input.harbor_job.repair_platform` (default null): with `repair_passes` above 0, the pass runs under this image platform (`linux/amd64` on an arm64 host) and re-runs only the tasks whose environment never came up, with the agent runtime mounted from its image. In one round's pool 15 of 36 tasks attempted were images that only build for amd64, so natively they produced nothing. Tasks that failed for any other reason are left to an ordinary pass. The same by hand: `bash scripts/harbor_repair.sh blocks/evaluator --job <job dir> --passes 1 --platform linux/amd64`.

- `runtime_info.input.agent.env` (default `{}`): extra agent environment, passed as Harbor `--ae`. For Claude Code: `CLAUDE_CODE_MAX_RETRIES`, `API_TIMEOUT_MS`, `CLAUDE_CODE_EFFORT_LEVEL`, `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC`.
- `runtime_info.input.litellm_proxy.guard.enabled` (default true): the proxy never hands the agent a response whose upstream stream was cut. `scripts/legoflow_proxy_guard.py` (repo root) is a LiteLLM callback that re-issues such a request through the proxy before the agent sees it; a text-only first turn of a tool-bearing conversation, a bare preamble, or a reply with neither text nor a tool call is re-issued with a forced tool call. Without it a cut stream arrives as HTTP 200 with `stop_reason: end_turn`, the agent takes a one-line preamble as its final answer, and no retry ever sees an error. Its log is `artifacts/litellm/<job>/logs/proxy_guard.jsonl`.
- `runtime_info.input.litellm_proxy.guard.repair_thinking` (default true): LiteLLM 1.83 opens the first block of a translated chat stream as `text` whatever the first delta is, so a reasoning model's output arrives as `thinking_delta` events inside a text block. Claude Code throws on that and recovers by sending the whole request again without streaming, so every step at which the model reasons was generated and billed twice (half of all calls in every Claude Code job, including the earlier baselines). The callback moves the reasoning into a `thinking` block of its own before the agent sees the stream. Switch it off to measure the waste.
- `runtime_info.input.litellm_proxy.request_timeout` (default 1800, null = the proxy build's own 6,000 s): seconds of silence from one upstream call before it is cut and retried. It is a per-read limit: a stream that keeps flowing is never cut. Without a short one, a stream the gateway stops answering holds the agent for 100 minutes (14 such streams in one afternoon; Claude Code gives up on a silent stream after 5 minutes by itself, OpenCode never does).

Stop a job with `bash scripts/stop.sh [--job NAME] [--dry-run]` (`NAME` is a prefix and names the job's repair passes too; a whole job name, with its timestamp, names that job alone): Harbor first (its own cancellation path tears down the environments it built), then the proxy, then leftover trial containers and networks. The other order leaves agents running against a dead proxy ("Unable to connect to API (ConnectionRefused)"). Without `--job` it stops every running job of this block.

## Evaluation split and paired arms

- **`scripts/freeze_eval_split.py --registry <registry.json> --name <dataset> --out artifacts/eval_split`** freezes the task ids of the benchmark this block evaluates. Tracer and Evaluator draw from the same pool, so without a boundary a model can be trained on the tasks it is scored on; the curator's pool selector excludes the split from every training pool (`selection.eval_split_path`), down to the repository. A frozen split never changes on its own: a second run that would move it is refused unless `--refreeze` is given. `runtime_info.output.eval_split` is the edge; the split is loop memory (kept local, like the rest of it).
- **`scripts/make_eval_arm.py --baseline-jobs <job> ... --per-stratum 20 --out artifacts/eval_arms/<arm> --name <arm>`** samples a paired arm from prior job outcomes — 20 tasks the baseline solved, 20 it finished without passing, 20 that hit its time limit — round-robin over languages. An ablation is only readable when the new arm re-runs the same tasks. `--rescue` instead picks tasks no baseline trial ever scored (their environment failed every time), for a run under `harbor_job.platform: linux/amd64`. Build the arm's Harbor registry with `scripts/build_pool_registry.py --manifest <arm>/task_ids.txt`.

## RSI loop: the closing evaluation

A round's closing eval must be attributable to what was trained: set `local_model_serving.from_trainer_checkpoint` to the checkpoint the trainer wrote back (`runtime_info.output.checkpoint_path.value` in its profile). `prepare_repeat` copies the round receipt next to it into every job directory of the closing eval, its repair passes included, and `build_weakness_report.py --receipt` keys the measurement to `checkpoint_sha256`. `scripts/rsi_round.sh` (repo root) refuses a closing eval whose profile points elsewhere.

## Repository Policy

Harbor is a managed local dependency. Do not edit Harbor source inside this Live block. Use `scripts/update_repos.sh` to clone/fetch/checkout the configured ref. The script refuses to update if the Harbor worktree has local modifications.

## Artifact Archiving

After each run, create `artifacts/archives/run_NNN/` containing metadata.yaml, config snapshot, scripts copy, session.log, and monitor.md. Append entry to `artifacts/index.yaml`.

## Memory

Long-form notes, repo policy, and operational decisions are kept in `memory/`.

## Remote Execution

This block runs on the node declared in `config.yaml` → `meta_info.resources.ip`
(the checked-in developer default is `local`).

- For `local` / null: run scripts directly in a local tmux session
  (`tmux new-session -d -s evaluator …`).
- For a configured remote hostname/IP: connect using SSH keys or
  `~/.ssh/config` and operate inside a tmux session there — never commit
  host credentials or passwords to this repository.

Either way, all execution must happen on the configured IP, in a named tmux session (e.g. `evaluator`), so the run survives shell disconnects.
