# trainer

The Trainer block — an SFT (supervised fine-tuning) training pipeline for SWE-bench coding models.

This repo is organized as a tree of blocks. The root directory is the root block; every directory under `blocks/` is a child block. Each block is operated by a dedicated agent that reads its own `CLAUDE.md`, and follows the principles in `<repo_root>/.claude/plugins/root-plugin/resources/BLOCK_DEFINITION.md` (resolve from the repo root, not from this block's directory). Every agent with this repo SHOULD READ that file before any actions.

## Block Identity

- **Name**: trainer
- **Role**: Training - supervised fine-tuning on agent trajectories
- **Parent**: legoflow
- **Children**: none (leaf block)

## What To Read First

1. `config.yaml` — block identity and one-shot training configuration; live progress comes from the active output directory/dashboard
2. `memory/overview.mdx` — current state narrative

## Input/Output Contract

**Inputs** (read from `config.yaml` → `runtime_info.input`):
- `source`: Dataset source. `source.type` is `harbor_job` (default; convert raw trajectories from a supported scaffold + Harbor `job_dir`), `hf_lf` (load a ready-made LF/ShareGPT dataset from `source.hf_hub_url`), or `local_lf` (register an existing LF json at `source.lf_path`). For `hf_lf`, a non-empty `source.hf_file_name` downloads and registers only that Hub file; when empty, LLaMA-Factory loads the selected Hub dataset config/split at train time. `hf_lf`/`local_lf` skip trajectory conversion.
- `conversion`: Data conversion settings (max_instances, exclude_repos_file, data_name). For `hf_lf`/`local_lf`, only `data_name` (dataset key) and `max_instances` (→ `num_samples`) apply.
- `dataset`: LLaMA-Factory dataset registration
- `model`: Base model path and config
- `training`: Training hyperparameters (stage, deepspeed, template, cutoff_len, batch size, learning rate, epochs, etc.)
- `infrastructure`: GPU configuration
- `experiment`: WandB tracking settings
- `credentials`: optional local-only fallback values; prefer private runtime environment variables for API keys

**Outputs** (written to `config.yaml` → `runtime_info.output`):
- `checkpoint_path`: Path to trained model checkpoint
- `training_metrics`: Final loss, total steps, runtime
- `artifacts`: Paths to train_results.json, loss plot, training log
- `training_curves`: WandB run id, when available

## Repos

- `repos/LLaMA-Factory/`: Training framework (LLaMA-Factory + DeepSpeed ZeRO-3)
- `repos/LegoFlow-Trace-Crafter/`: Installable LegoFlow-Trace-Crafter package. Runtime scripts call `python -m legoflow_trace_crafter...` with `PYTHONPATH=repos/LegoFlow-Trace-Crafter/src`.

## Environment

uv env: `artifacts/env/lf` (Python 3.12 by default, configured at `meta_info.environment.sft_uv`). Prepare or refresh it with:

```bash
bash scripts/install_env.sh
```

`scripts/install_env.sh` recreates the env, installs PyTorch 2.10.0 CUDA 12.8 wheels, the editable `legoflow-trace-crafter[llm]` (from `repos/LegoFlow-Trace-Crafter`) and patched LLaMA-Factory repos plus metrics/DeepSpeed/Liger requirements, builds `flash-attn` against that PyTorch, installs Qwen3.5's `flash-linear-attention` and `tilelang` dependencies, then installs `wandb`.

## How To Run

- `scripts/start.sh`: Launch an SFT training run (reads config.yaml)
- `scripts/install_env.sh`: Recreate the uv training environment and install local repos
- `scripts/train.sh`: End-to-end pipeline (obtain/convert LF data → dataset registration → training)
- `scripts/dataprep.sh`: Data-only pipeline (conversion only, no training)
- `scripts/dryrun.sh`: Validate config, paths, and uv environment
- `scripts/clean.sh`: Remove a run's temporary output (logs, generated training YAML, offline WandB state). Keeps the uv env, `artifacts/data/` and `artifacts/model/`. `--all` wipes `artifacts/` entirely except git-tracked files, confirming twice

## Artifact Archiving

After each successful run, `scripts/train.sh` updates `config.yaml.runtime_info.output`.
If archiving is needed, create `artifacts/archives/run_NNN/` containing metadata,
a credential-redacted config snapshot, and a scripts copy, then append the
terminal record to `artifacts/index.yaml`.

## RSI Loop (round receipt)

`scripts/train.sh` STEP 3 writes a **round receipt**
(`artifacts/model/<run>/round_receipt.json`, via
`scripts/round_receipt.py`) alongside the `checkpoint_path` writeback —
`{round, checkpoint_sha256, mix_manifest_sha256, n_instances, tokens,
final_loss}` pinning the run's plant identity. `round` comes from
`LEGOFLOW_RSI_ROUND` (set it from the evaluator/targeting ledger round;
unset, the receipt stamps round 1 with a loud warning). The receipt gives every
downstream eval an attributable identity (which checkpoint + which data mix),
and keys rows in evaluator's loop ledger. `checkpoint_path` feeds evaluator's
optional `local_model_serving.from_trainer_checkpoint` edge (the `to:` mirror
declared in this block's `config.yaml`); serve it with evaluator's
`scripts/serve_local_model.sh`, never from this block.

## Fake-train (no GPU): the identity checkpoint

`runtime_info.input.training.fake_train: true` runs every data step — dataset
registration, the train YAML — and then writes no weights: the checkpoint is
the base model, unchanged. It needs neither a GPU nor the SFT environment (the
dryrun treats both as warnings in this mode), so the loop can be exercised
end to end on a CPU-only host. Everything it writes says so:

- `<output_dir>/checkpoint-identity/legoflow_identity_checkpoint.json`
  (`legoflow.identity_checkpoint.v1`: `fake_train`, `mode: identity`,
  `base_model`, the round, the data mix and the task ids trained on)
- `train_results.json` (`fake_train: true`, `train_loss: null`) and
  `trainer_state.json` (`global_step: 0`), the files STEP 3 and the dashboard
  read
- the round receipt, which then carries `training: "identity"` and
  `base_model`

STEP 3 also writes `runtime_info.output.round_receipt.value` — the receipt's
path, consumed by the curator's trained-supply check. The receipt lists the
trained task ids (`instances`, from the LF records' `_instance_id`) so the
curator can count SFT data per tag.

## What a long record becomes

LLaMA-Factory encodes a conversation turn by turn from its first turn and stops
at `training.cutoff_len`; the rest of the record is dropped. An agent
trajectory's first turns are its search and its last are its repair, so a
solved rollout longer than the cutoff trains on the search and never on the
fix. With this block's default (`qwen3_5`, 131,072) none of the first round's
seven records, 153k–516k tokens each, would have shown the student an edit.
Before a merge the Tracer measures each record against this block's own
template and cutoff (`scripts/lf_supervised_view.py` at the repository root,
`blocks/tracer/scripts/admit_sft_records.py`); the view must be kept in step
when `training.template` or `training.cutoff_len` changes, since those two
are what it models. A profile that sets `training.mask_history` or
`training.train_on_prompt` is refused there — by the round driver's `sft`
stage and by the admission script — because a verdict computed against a
Trainer the view does not model would describe nothing. What a solved
record's fix is made of is judged in `scripts/sft_record_provenance.py` beside
the view.

The training-derived signal is measured against this block's own preprocessing:
`scripts/training_signal.py` (repository root) holds whole repositories out of a
round's admitted records and scores each held-out record where the encoder
supervises it, so that a run trained on a candidate mix can be compared with one
trained on a control mix (`U = L_control − L_candidate`, per task, then per
repository). Given the same model twice, as an identity round's two arms are, it
returns exactly 0; nothing more can be shown until a checkpoint has weights.
`scripts/prepare_quality_contrast.py` (repository root) prepares the two runs it
compares: `head.jsonl` and `tail.jsonl` in `--out`, token rows in the form this
block's `tokenized_path` loads (load them with `datasets.load_dataset("json", …)`
and `save_to_disk`). Passing that path through this block's generated YAML, and
binding the arm file's hash into the round receipt, is not built yet: the receipt
pins the LF file a run was given, not a tokenized one.

## Dashboard

`dashboard/` is a real-time, read-only web UI (React + a Python `server.py`) for
monitoring training runs. It parses `artifacts/model/<run>/`
(`trainer_log.jsonl`, `trainer_state.json`, `*_results.json`) and the console
logs under `artifacts/logs/`, and can compare multiple runs or connect to wandb.

```bash
cd dashboard && ./start_dashboard.sh    # builds the frontend (first run), serves :8091
```

Defaults read `../artifacts/model` (runs) and `../artifacts/logs` (logs); set
`TUNNEL=true` for a Cloudflare quick tunnel. See `dashboard/README.md`. It only
monitors — it never launches or controls training.

## Memory

Long-form notes, architecture overview, experiment log, and design decisions are kept in `memory/`.

## Remote Execution

This block requires 8× A100/H100 GPUs. If `meta_info.resources.ip` is set, execute remotely via SSH + tmux.
