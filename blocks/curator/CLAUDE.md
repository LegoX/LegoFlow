# Curator Agent Workbench

This file declares that the current directory is a `block`.

This repo is organized as a tree of blocks. The root directory is the root block; every directory under `blocks/` is a child block. Each block is operated by a dedicated agent that reads its own `CLAUDE.md`, and follows the principles in `<repo_root>/.claude/plugins/root-plugin/resources/BLOCK_DEFINITION.md` (resolve from the repo root, not from this block's directory). Every agent with this repo SHOULD READ that file before any actions.

## Block Summary

```md
Name: curator
Type: data
Config: `config.yaml`  (identity, resources, runtime I/O — one-shot per run)
Main doc: `dashboard/overview.mdx`
Definition reference: `BLOCK_DEFINITION.md`
```

Automated pipeline that converts GitHub PRs into verified SWE-Bench tasks across 8 programming languages.

## Environment Setup

### Required Environment Variables

legoflow-curator calls the LLM over **two different API paths**. The recommended way to
configure both is to fill `config.yaml -> runtime_info.input.llm_api` and let
`scripts/load_runtime_env.sh` export the env vars for you — every `create_*.sh`,
`dryrun.sh`, and the skills source it. You normally do **not** set these env
vars by hand. The mapping is:

| config.yaml `llm_api` field | Env var it hydrates | Purpose |
|---|---|---|
| `api_key` | `OPENAI_API_KEY` / `ANTHROPIC_AUTH_TOKEN` | LLM API key (mirrored to the Anthropic path) |
| `api_base_url` | `OPENAI_API_BASE_URL` | OpenAI-compatible endpoint (PR eval + instruction generation) |
| `pr_model` | `OPENAI_MODEL` | Model for PR evaluation + instruction generation |
| `task_model` | `ANTHROPIC_MODEL` | Model for the Claude Code path |
| `anthropic_base_url` | `ANTHROPIC_BASE_URL` | Claude Code path endpoint (task completion + verification) |
| `cc_provider_mode` | `LEGOFLOW_CURATOR_CC_PROVIDER_MODE` | `native` or `openai_proxy` (see below) |
| `cc_proxy_port` | `LEGOFLOW_CURATOR_CC_PROXY_PORT` | local LiteLLM proxy port (openai_proxy only) |

GitHub token values are never stored in `config.yaml`. Set
`runtime_info.input.github_token` to the local TXT path; explicit token
environment variables remain overrides.

`scripts/load_runtime_env.sh` preserves explicit environment values, then
hydrates remaining values from the curator and root configs. It reads GitHub
tokens only from the configured path instead of searching fallback directories.

### LLM provider modes (read this before your first run)

The two paths matter because the **Claude Code path is what writes
`verifiable_tasks.txt`** — get it wrong and verification fails *silently*: task
skeletons stay as templates, no task is verified, yet batch state still reports
`success`. There are two supported modes, selected by
`llm_api.cc_provider_mode` in `config.yaml`:

- **`native`** — your provider already speaks the Anthropic Messages API (real
  Claude, or a gateway exposing `/v1/messages`). Point `anthropic_base_url`
  straight at it. No proxy needed.
- **`openai_proxy`** — your provider is **OpenAI-only** (Qwen / GLM / sglang /
  vLLM and most self-hosted endpoints). These reject `role:system` on
  `/v1/messages` with HTTP 400, so you must run a local **LiteLLM** proxy that
  translates Anthropic → OpenAI, and point `anthropic_base_url` at it:

  ```bash
  # one-time, before `legoflow-curator create`; fill in your endpoint/model/key first.
  # The config maps the Claude Code SDK's claude-* calls to your OpenAI endpoint
  # via use_chat_completions_url_for_anthropic_messages.
  litellm --config scripts/litellm_cc_proxy.example.yaml \
          --port 4010 --host 127.0.0.1 &
  curl -sf http://127.0.0.1:4010/health   # must succeed before generating
  ```

`scripts/dryrun.sh` probes this endpoint and fails loudly when
`cc_provider_mode=openai_proxy` but the proxy is down — always run it first.

> **Pick a stable PR-evaluation endpoint.** The PR-evaluation step (OpenAI path,
> `pr_model`) expects a single JSON reply and does **not** retry on an empty or
> non-JSON response, so a flaky endpoint silently drops those PRs (logged as
> `Combined LLM call failed: Expecting value`). Two gotchas seen in practice:
> some Claude-via-OpenAI gateways force a `tool_calls` reply with empty
> `content` for this prompt (send `tool_choice: "none"`, e.g. via the proxy, to
> get text back); and reasoning models can spend the whole `max_tokens` budget on
> reasoning and return empty content. Prefer a non-reasoning, JSON-reliable model
> for `pr_model`; the `task_model` (Claude Code path) is unaffected.

### Install

`/curator:setup` does this for you (submodule init, venv, `pip install -e`,
dryrun). To do it by hand, create the venv at the path the scripts and skills
expect — `config.yaml`'s `meta_info.environment.venv_path`
(`artifacts/envs/legoflow-curator-env`); `dryrun.sh` and `load_runtime_env.sh` look for it
there:

```bash
python3 -m venv artifacts/envs/legoflow-curator-env && source artifacts/envs/legoflow-curator-env/bin/activate
pip install -e repos/legoflow-curator/
```

### Verify Docker

```bash
docker run --rm hello-world
```

## Core Workflow

The recommended way to operate this block is through its Claude plugin
(`curator-plugin`). Launch Claude from inside `blocks/curator/` and use the
slash commands for their documented preflight and confirmation steps. Only
`/curator:create-tasks` full mode passes through `start.sh` and creates an archive;
smoke and single-language modes do not:

| Command | Wraps | Purpose |
|---|---|---|
| `/curator:setup` | submodule init, venv, `pip install -e`, dryrun | Bootstrap the block |
| `/curator:check` | `scripts/dryrun.sh` + token/LLM/docker probes | Read-only preflight |
| `/curator:collect-prs` | `scripts/collect_all_bg.sh` / collector | Collect PR IDs and wait for completion (Step 1 below) |
| `/curator:create-tasks` | Full: `scripts/start_with_*.sh` → `create_all_bg.sh`; smoke/single: direct command | Generate and verify tasks from existing PR IDs (Step 2) |
| `/curator:dashboard` | `dashboard/` tagger + HTML generator + Cloudflare deploy | Dataset analytics (difficulty + tags), not run-progress monitoring |

`/curator:create-tasks` does not invoke `/curator:collect-prs`. For production modes,
wait for collection to finish before starting generation; the create scripts
read fixed files under `artifacts/collected_prs/`. The create-tasks skill's smoke
mode is an exception and uses a sample PR file bundled in `repos/legoflow-curator`.

The knobs each command reads live in `config.yaml`: LLM under
`runtime_info.input.llm_api`, PR collection under
`runtime_info.input.pr_collection`, per-language generation under
`runtime_info.input.languages`. Edit `config.yaml`, not the scripts. The steps
below document the underlying commands for manual operation.

### Quick Verification

Before running a large batch, a new AI agent should run the short verification flow in [`memory/quick-verify.md`](memory/quick-verify.md). It checks GitHub/LLM/Docker preflight, validates a known task, and runs a small Python smoke test with `--min-source-files 1`.

### Step 1: Collect PRs

PR collection is configured in `config.yaml -> runtime_info.input.pr_collection`
(`languages`, `repo_num`, `max_prs_per_repo`, `output_dir`, `token_limit`, and
global `filters`). `scripts/load_runtime_env.sh` exports these as
`LEGOFLOW_CURATOR_COLLECT_*` / `LEGOFLOW_CURATOR_PR_*` / `COLLECT_TOKEN_LIMIT`; the collector reads
them, falling back to its built-in defaults. Per-language threshold overrides
live in the collector's `LANGUAGE_OVERRIDES` and win over the global `filters`.
Collection tokens come from the collector's token file plus
`GITHUB_TOKENS` / `GITHUB_TOKEN`, never from `config.yaml`.

Config-driven wrapper (reads `pr_collection` via `load_runtime_env.sh`):

```bash
# full: languages from config
bash scripts/collect_all_bg.sh

# single language, other knobs from config
LANGUAGES=python bash scripts/collect_all_bg.sh
```

Or call the collector directly (small smoke; filters still from config/defaults):

```bash
source scripts/load_runtime_env.sh && load_runtime_env
python repos/legoflow-curator/tools/collect_prs_wo_image.py \
  --languages python \
  --repo_num 2 \
  --max_prs_per_repo 10 \
  --output_dir ./artifacts/collected_prs \
  --disable_progress_bar
```

Output: `artifacts/collected_prs/{language}_pr_ids.txt` (format: `owner/repo:pr-NUMBER`)

Supported languages: `python`, `javascript`, `typescript`, `go`, `c`, `cpp`, `java`, `rust`

### Step 2: Create SWE Tasks

```bash
legoflow-curator create \
  --input-ids-file ./artifacts/collected_prs/python_pr_ids.txt \
  --n-concurrent 8 \
  --output ./artifacts/swe_tasks/py-cc \
  --timeout 3600 \
  --cc-timeout 2400 \
  --no-require-issue \
  --min-source-files 2 \
  --max-source-files 10
```

The `--timeout`/`--cc-timeout` here are illustrative. The per-language
`scripts/create_<lang>.sh` read the real values from `config.yaml`
(`languages.<lang>.params`, e.g. py `3200`/`2400`); `--timeout` is the overall
per-case budget and must stay >= `--cc-timeout`. Prefer the scripts over a
hand-written invocation.

Output: task directories under `artifacts/swe_tasks/{lang}-cc/`. Verified task IDs appended to `verifiable_tasks.txt`.

`--min-source-files` controls the yield/difficulty tradeoff: `1` keeps the most PRs (including small fixes, highest throughput), while higher values keep only larger changes. Use `1` for maximum data; every current per-language script uses `2`.

Per-language scripts with tuned parameters: `bash scripts/create_{lang}.sh` where lang = py, js, ts, go, c, cpp, java, rust.

#### Launching all languages — pick by `cc_provider_mode`

Two mode-specific launchers live in `scripts/`; each refuses to run if the
config's `cc_provider_mode` does not match it, then delegates to
`scripts/start.sh` (which calls `scripts/create_all_bg.sh` and archives on exit):

```bash
# native: real Claude or any Anthropic-format gateway (no local proxy needed)
bash scripts/start_with_anthropic_api.sh

# openai_proxy: OpenAI-only provider (Qwen / GLM / sglang / vLLM); starts the
# local LiteLLM proxy (Anthropic -> OpenAI) on cc_proxy_port first, then runs
# the pipeline. Fill scripts/litellm_cc_proxy.example.yaml placeholders first.
bash scripts/start_with_openai_api.sh
```

`create_all_bg.sh` starts one `nohup` worker per language whose `enabled` is
`true` and returns immediately; it does not wait for workers, and it exits
non-zero if every language is disabled rather than reporting success having
started nothing. Consequently, `start.sh` archives launcher completion, not worker
completion. In `openai_proxy` mode the wrapper also stops its LiteLLM proxy when
the launcher returns, so the current wrapper does not supervise that proxy for
the detached workers' full lifetime.

### Scaled parallel runs (proven recipe)

To accumulate hundreds of verified tasks, run several `legoflow-curator create` shards
**writing to the same `--output` pool but different `--state-dir`** — appends to
`verifiable_tasks.txt` are atomic (O_APPEND), so shards never collide. Keep
`--n-concurrent` around 16–20 (CPU-bound; higher causes Docker/LLM contention).
All shards share one CC proxy (see provider modes above); confirm the LLM
endpoint's QPS supports the combined concurrency. Downstream trajectory
collection can start incrementally as soon as a pool has a handful of verified
tasks — no need to wait for the full run.

### Step 3: Validate (optional, built into create)

```bash
legoflow-curator validate ./artifacts/swe_tasks/py-cc --max-parallel 8 \
  --jobs-dir artifacts/experiments/validate-jobs
```

`--jobs-dir` defaults to `.legoflow-curator/harbor-jobs` (relative to CWD) if omitted —
always pass it explicitly so Harbor job artifacts land under `artifacts/`,
not the block root.

### Step 4: Difficulty + metadata tagging

Difficulty is scored inline during `legoflow-curator create` (via `legoflow_curator.scoring`), so a
separate batch scoring pass is no longer required. Dataset-level difficulty +
the 4-tag `[language, area, topic, bug_class]` metadata (used by the databoard)
are produced by the **single canonical tagger**,
`repos/legoflow-curator/tools/tag_task_metadata.py`, over unified JSONL datasets:

```bash
# from blocks/curator/ — tag a task pool in place; the board reads task.toml
python3 repos/legoflow-curator/tools/tag_task_metadata.py \
  --tasks-dir artifacts/swe_tasks/py-cc --jobs 64 --retries 3
```

The board reads each task's own `task.toml`, so tagging is done over the task
directories themselves. The `dashboard/datasets/*.jsonl` export this used to
describe is gone, along with the static-dataset board it fed.

See `dashboard/README.md` for what the board reads and how to publish it.

### Step 5: Extract Verified Tasks

```bash
python scripts/extract_verified_tasks.py
```

Reads `verifiable_tasks.txt` from each language, copies verified task directories to `artifacts/merged_swe_tasks/`.

Optionally, build a stratified sub-pool for tracer rollouts (coverage-first selection by difficulty bin × language, per-repo floor, √-proportional quotas; `selection.count` in config.yaml, `null` = whole pool):

```bash
python3 scripts/select_stratified_tasks.py            # writes artifacts/stratified_swe_tasks/
python3 scripts/select_stratified_tasks.py --count 120 --dry-run   # preview the coverage report
```

Tracer consumes it by setting `task_source.pool: stratified` in its config; its `task_source.stratified_dataset_dir` defaults to this block's `artifacts/stratified_swe_tasks`. Deterministic — re-running over an unchanged pool reproduces the same manifest.

## RSI Loop (targeting + decontamination, default off)

Curator is the actuation point of the RSI loop — evaluator feedback becomes
next-run curation knobs here. Two default-off input
groups arrive through conditional, `required: false` dependency edges (their
optionality is the cycle-breaker that keeps `/root:run` dispatch deadlock-free):

- **`runtime_info.input.targeting`** (`enabled: false` by default;
  `directives_path` → evaluator's `artifacts/weakness/weakness_report.json`;
  `min_tag_n: 20`, `noise_gate_multiplier: 2.0`,
  `supply_satisfaction_threshold: 40`): `python3 scripts/apply_targeting.py`
  turns a weakness report into `artifacts/targeting/directives_round_NNN.yaml`
  — bounded per-language quota deltas (`languages.<lang>.params.max_verified_tasks`),
  `pr_collection.filters` tweaks, and a skip-file reference for the **next**
  run. It refuses to run while any prior verdict in
  `artifacts/targeting/hypothesis_ledger.yaml` is still open, refuses
  weak-but-already-supplied tags and sub-noise deltas, ranks survivors by
  learning progress, and pre-registers the hypothesis before anything is
  actuated. Directives reach `config.yaml` only through the
  `/curator:create-tasks` agent gate: the agent audits the directives, the
  user confirms, then the numbers are applied to the next-run config/profile
  as a reviewable diff — the terminal-curator semantic-audit pattern.
  - **What counts as supplied.** By default a tag is "already supplied" when
    the pool holds `supply_satisfaction_threshold` tasks carrying it. That
    could never fire on a real pool: a tag needs `min_tag_n` evaluated tasks,
    the evaluated set is a sample of the pool, so any measured tag has far
    more pool tasks than the threshold. With `targeting.supply_basis: sft` (or
    `--supply-basis sft`) only tasks a round actually trained on count — the
    instance list in the trainer's round receipt (`targeting.receipt_path`).
    Without a receipt nothing is trained yet and every tag has zero supply.
  - **A first round.** No earlier report means no delta. With
    `targeting.allow_absolute_weakness: true` (or
    `--allow-absolute-weakness`) the gate acts on weakness alone (still
    sample-gated, supply-gated and weak-gated), weakest first. Both choices
    are recorded in the pre-registered hypothesis (`actuation_basis`,
    `supply_basis`).
- **Actuation is mechanical.** Directives carry `target_tags`;
  `python3 scripts/select_stratified_tasks.py --plan directives_round_NNN.yaml
  --exclude-ids <eval split> --exclude-level repo --count N --out
  artifacts/targeting/pool_round_NNN` builds the training pool toward them:
  strata of a targeted language get `(1 + selection.target_boost)` times their
  share and tasks carrying a target tag are taken first. `--bands` orders
  candidates by Tracer's outcome bands (`selection.frontier_path`); a task
  Tracer banded `invalid` (passed once without a repair to learn from) is left
  out of every pool and named in the report (`frontier_bands.invalid_excluded`).
  Tasks of the frozen evaluation split are never selected — at `task` level, or at
  `repo` level, which also leaves out every other task of their repositories
  (training on the repository an evaluation task comes from inflates the score
  through familiarity alone). A configured split that cannot be read is an
  error, never a silent skip.
- **The verdict** (`--close-round --new-report`) records each target tag's
  sample size on both sides (`n_baseline`, `n_closing`): a tag delta over a
  few trials, or over two different task sets, should be visible as such.
- **`runtime_info.input.decontam`** (`enabled: false` until the evaluator's
  identity index exists; `benchmark_index` →
  `../evaluator/artifacts/bench_identity/<base>.identity.json`):
  `python3 scripts/decontam_check.py --index <benchmark_index> --stage pr_ids`
  filters `artifacts/collected_prs/{lang}_pr_ids.txt` **before** `create`
  (skips the expensive Docker Oracle/NOP minutes) and `--stage pool` scrubs
  `verifiable_tasks.txt` post-hoc. Matching is identity-based (repo+PR exact →
  patch-path Jaccard → test-file overlap → normalized patch hash), fail-closed
  on a missing index; every hit lands in `artifacts/decontam/quarantine.yaml`
  with its match basis and similarity, never a silent boolean. The durable
  skip file uses `owner__repo-<PR>` task-ID lines (double underscore, bare PR
  number, e.g. `owner__repo-101`) — the exact form
  `legoflow-curator --skip-pr-files` actually matches: `cli.py` parses a task
  id as `owner__repo-<PR>`, so a literal `owner__repo-pr-101` line would parse
  its repo as `repo-pr` and never suppress anything. `owner/repo:pr-N` and
  `owner__repo-pr-N` lines are accepted on input and normalized. Pool-stage
hits are also pruned from the derived `merged_swe_tasks/` /
`stratified_swe_tasks/` exports tracer consumes — re-running
`extract_verified_tasks.py` alone can never purge them (its manifest is
presence-derived); re-run `select_stratified_tasks.py` if the stratified pool
is in use. The skip file is passed automatically by every
`scripts/create_<lang>.sh` whenever it exists with content.

`artifacts/targeting/` and `artifacts/decontam/` are loop memory: a local
run record that is never committed. `scripts/clean.sh` keeps them in both
modes, so `--all` cannot wipe the hypothesis history. (Only
`artifacts/attach/manifest.json` and the repair ledger
`artifacts/attach/image_repairs.json` are tracked.) Both groups stay
disabled in the committed config; enable them per run profile only.

## Images that keep the reference fix

`import_legoflow_swe.py` skips a task whose image leaves the reference fix
within the agent's reach: the repository's `.git` as the clone made it (HEAD is
the fixed commit, so `git diff` prints the fix reversed), the buggy tree
committed on top of it, or a copy of `bug.patch` among the files.
`image_layout` in `scripts/sft_record_provenance.py` at the repository root
reads which from the Dockerfile. The first attach came before that check and
let 69 such tasks in (66, 2 and 1).

`scripts/repair_leaky_images.py` repairs them and leaves the pool alone until
the repair is validated:

1. `stage --pool <pool> --out <copies>` writes a repaired copy of every such
   task, with `RUN rm -rf <repository>/.git` appended after the last step, the
   line most images already have, and any leftover copy of `bug.patch` removed.
   `--recipe re-init` commits the buggy tree instead, for a task whose tests
   need a repository, and gives the new repository to whoever owns its
   directory, as the clone was. The report `repairs.json` lists every task
   looked at.
2. Validate the copies with Harbor's `oracle` and `nop` agents (reward 1 and
   reward 0, as in Step 3). Those two rewards show that the task is still
   valid, not that the fix can no longer be read.
3. List what each repaired image holds with the inventory agent,
   `scripts/image_inventory_agent.py`:
   `PYTHONPATH=scripts harbor run --path <copies> --agent-import-path image_inventory_agent:InventoryAgent --disable-verification --jobs-dir <dir>`.
   Run in a container built from the image, it changes nothing: it lists every
   git store with what is in it, the patch remnants, the touched files that
   hold a line the reference change adds, the added files that are already
   there, and the files outside the repository that hold two or more of its
   lines. For every git store it says which of the task's fixed commits it
   holds (the 40-hex ids its Dockerfile fetches) and whether one of its
   remotes is the task's own repository. A dependency's repository (a cargo
   or uv cache, a meson subproject, a vendored library) holds a history of
   its own and is listed without being a finding. The listing is the trial's
   `agent/inventory.txt`.
4. `apply --stage <copies> --pool <pool> [--pool <merged pool>] --oracle-jobs
   <dir> --nop-jobs <dir> --harbor <harbor> --inventory-jobs <dir> --ledger
   <file>` copies a staged Dockerfile into each pool only for a task that got
   both rewards; whose trials recorded, as Harbor's checksum of the task, the
   very task directory about to be applied (`--harbor`); whose listing found
   the repository Harbor makes at the start of a trial (it captures an agent's
   patch against that one) and no store holding one of the task's fixed
   commits, no store of the task's own repository besides it, and no patch
   remnant (`--inventory-jobs`); and whose pool still holds the bytes
   that were staged. Everything else is refused with its reason, and the ledger records
   both, with what else the listing found. `--dry-run` shows the decisions and
   writes nothing. Without `--harbor` only the Dockerfile's own hash is
   compared with the report. Pass each platform's job directories to a run of
   its own: an image that builds under `linux/amd64` only is validated there.
   A job directory may hold several runs of one agent, which is what a stopped
   and resumed pass leaves (`scripts/harbor_trials.py` reads them).

A task whose repaired image fails a check stays as it was. A listing that
finds no repository at all means Harbor could not make its baseline in the
image: it adds the whole tree under a limit of 120 s, and a trial in such an
image could not capture an agent's patch. The task is refused, and takes
`--recipe re-init`, which makes the repository while the image is built. The Tracer's
record admission still refuses a pass that took the fix from it. What an image
compiled from the fixed source before `bug.patch` was applied, and any copy of
the fixed tests or sources it keeps, is not removed by this tool; a listing
shows the second, as a sign and not as a proof.

## Downstream Agent Interface

Downstream agents consume verified SWE tasks for trajectory inference. The **authoritative consumer contract** is the manifest file:

- `artifacts/swe_tasks/{lang}-cc/verifiable_tasks.txt` — newline-delimited list of task IDs that passed NOP/Oracle validation.

Consumers MUST filter by this manifest, not by scanning `artifacts/swe_tasks/{lang}-cc/` directly — the latter also contains in-progress and failed skeletons. The tracer block does this via `prepare_tasks.sh`, which stages a manifest-filtered directory of symlinks back into this pool — so tasks are read here in place, never duplicated.

Two interfaces are supported:

1. **In-place** (recommended): consumer reads tasks directly from `artifacts/swe_tasks/{lang}-cc/<task_id>/`, gated by entries in `verifiable_tasks.txt`. tracer uses this path.
2. **Merged**: run `python scripts/extract_verified_tasks.py` to materialize a flat `artifacts/merged_swe_tasks/` directory containing only verified tasks.
3. **Stratified**: run `python3 scripts/select_stratified_tasks.py` to materialize `artifacts/stratified_swe_tasks/` — a deterministic, coverage-first sub-pool (one symlink per selected task + its own `verifiable_tasks.txt` + `selection_report.json`), selected by difficulty bin × language strata with a per-repo floor and √-proportional quotas. Tracer opts in via `task_source.pool: stratified`.

Each task directory contains:
- `instruction.md` — problem description (input to the solving agent)
- `environment/Dockerfile` — Docker build environment
- `environment/bug.patch` — patch that introduces the bug
- `solution/fix.patch` — ground truth fix
- `tests/test.sh` — verification script (writes reward to `/logs/verifier/reward.txt`)

## Directory Layout

```
repos/legoflow-curator/         # Core Python package + tools
  src/legoflow-curator/         # Python package (CLI, task generation, validation, scoring)
  tools/              # Standalone scripts (PR collection; tag_task_metadata.py difficulty + 4-tag tagging)
scripts/              # Per-language create scripts and the two mode-specific launchers
artifacts/
  collected_prs/      # PR ID lists (input to legoflow-curator create)
  swe_tasks/          # Generated SWE tasks per language ({lang}-cc/)
  merged_swe_tasks/   # Optional flat verified-task export
  stratified_swe_tasks/  # Optional stratified sub-pool (symlinks + own manifest + selection_report.json)
  logs/               # Per-language create logs
```

## Key Files

| File | Purpose |
|------|---------|
| `config.yaml` | Single source of truth for inputs: identity, resources, runtime I/O, per-language params (`languages.<lang>.params`). One-shot per run; worker progress lives in logs and batch state. |
| `artifacts/swe_tasks/{lang}-cc/verifiable_tasks.txt` | Authoritative manifest of validated task IDs per language. Consumers (e.g. tracer) must filter by this file. |
| `artifacts/swe_tasks/{lang}-cc/.legoflow-curator-create-batch/` | Per-batch state JSON used by `legoflow-curator create` for resume/dedup. |
| `scripts/extract_verified_tasks.py` | Optional: merges all verified tasks into a flat `artifacts/merged_swe_tasks/` directory. |
| `scripts/select_stratified_tasks.py` | Optional: writes a deterministic stratified sub-pool `artifacts/stratified_swe_tasks/` (difficulty bin × language strata, per-repo floor, √ quotas; knob `runtime_info.input.selection.count`). |
| `scripts/repair_leaky_images.py` | Repairs task images that keep the reference fix in reach: `stage` repaired copies, validate with Oracle/NOP, `apply` the ones that passed (see *Images that keep the reference fix*). |
| `scripts/image_inventory_agent.py` | A Harbor agent that lists what a task image holds of the task's history and of the reference change; `read_listing` reads a listing back. |
| `scripts/harbor_trials.py` | Reads Harbor's trial records strictly (reward, agent, exception, exit code, task checksum) and computes Harbor's checksum of a task. |
| `artifacts/attach/image_repairs.json` | Ledger of every `apply` run: per task the rewards, the decision and the Dockerfile hashes before and after. |

## Coding Standards

- Python 3.12, formatted with `black` + `ruff` (line-length=100)
- Install: `pip install -e repos/legoflow-curator/`
- Run tests: `pytest repos/legoflow-curator/tests/`
- CLI entry point: `legoflow-curator` (defined in pyproject.toml)

## Per-Language Parameters

`config.yaml -> runtime_info.input.languages.<lang>.params` holds four knobs per language:

| Field | Meaning |
|---|---|
| `timeout` | per-task overall timeout (seconds) |
| `cc_timeout` | Claude Code SDK session timeout (seconds) |
| `n_concurrent` | concurrent task workers |
| `min_source_files` | yield/difficulty tradeoff passed as `--min-source-files` (default `2`; the knob targeting directives adjust) |

`scripts/create_<lang>.sh` reads these via `scripts/read_params.py` before launching `legoflow-curator create`. Edit them in `config.yaml`; no auto-tuning is performed.
The all-language launcher honors `enabled`; set it to `false` to drop a
language, or invoke a single `scripts/create_<lang>.sh` directly.

```bash
eval $(python scripts/read_params.py --lang py --config-yaml config.yaml)
echo $TIMEOUT $CC_TIMEOUT $N_CONCURRENT
```

## PR collection configuration

`config.yaml -> runtime_info.input.pr_collection` controls Step 1 (PR
collection). `scripts/load_runtime_env.sh` exports each key as an env var that
`repos/legoflow-curator/tools/collect_prs_wo_image.py` and `scripts/collect_all_bg.sh`
read; unset/empty values fall back to the collector's built-in defaults.
The block `.env` is sourced after the imported interactive environment, and
`config.yaml` fills only still-unset exported values.

| config key | env var | Meaning |
|---|---|---|
| `languages` | `LEGOFLOW_CURATOR_COLLECT_LANGUAGES` | comma-joined `--languages` list |
| `repo_num` | `LEGOFLOW_CURATOR_COLLECT_REPO_NUM` | repos with qualifying PRs per language |
| `max_prs_per_repo` | `LEGOFLOW_CURATOR_COLLECT_MAX_PRS_PER_REPO` | max qualifying PRs kept per repo |
| `output_dir` | `LEGOFLOW_CURATOR_COLLECT_OUTPUT_DIR` | where `{lang}_pr_ids.txt` is written |
| `token_limit` | `COLLECT_TOKEN_LIMIT` | first N combined file + environment tokens (0 = all) |
| `filters.min_stars` | `LEGOFLOW_CURATOR_PR_MIN_STARS` | min repo stars |
| `filters.min_merged_prs` | `LEGOFLOW_CURATOR_PR_MIN_MERGED_PRS` | min merged PRs in repo |
| `filters.min_language_percentage` | `LEGOFLOW_CURATOR_PR_MIN_LANGUAGE_PERCENTAGE` | min fraction of codebase in target language |
| `filters.max_days_since_push` | `LEGOFLOW_CURATOR_PR_MAX_DAYS_SINCE_PUSH` | skip repos idle longer than this |
| `filters.min_issue_body_length` | `LEGOFLOW_CURATOR_PR_MIN_ISSUE_BODY_LENGTH` | min linked-issue body length |
| `filters.min_files_changed` | `LEGOFLOW_CURATOR_PR_MIN_FILES_CHANGED` | min files changed in the PR |
| `filters.max_files_changed` | `LEGOFLOW_CURATOR_PR_MAX_FILES_CHANGED` | max files changed in the PR |
| `filters.max_lines_changed` | `LEGOFLOW_CURATOR_PR_MAX_LINES_CHANGED` | max (additions + deletions) in the PR |

The `filters` are **global** thresholds. Per-language overrides remain in the
collector's `LANGUAGE_OVERRIDES` dict and take precedence over these globals —
they are intentionally not surfaced in `config.yaml`. GitHub collection tokens
come from the collector's token file plus `GITHUB_TOKENS` / `GITHUB_TOKEN`,
never `config.yaml`.

## Collaboration Rules

When updating this block:
- read `dashboard/overview.mdx` first for current state
- read `config.yaml` for inputs: identity (`meta_info`), resources, runtime I/O (`runtime_info.input`/`output`), and per-language params (`runtime_info.input.languages.<lang>`). `config.yaml` is one-shot per run; use logs, batch state, and `verifiable_tasks.txt` for worker progress.
- treat `artifacts/swe_tasks/{lang}-cc/verifiable_tasks.txt` as the authoritative output manifest — never have downstream blocks read raw task dirs without filtering through it
- treat `artifacts/index.yaml` entries from `start.sh` as launcher archives; detached worker completion is reported by logs, batch state, and `verifiable_tasks.txt`
- use `dashboard/memory.mdx` (or `memory/`) for long-form context, experiment logs, and decisions
- use `blocks/` for nested child blocks
