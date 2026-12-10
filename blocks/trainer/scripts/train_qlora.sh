#!/usr/bin/env bash
# Train one round's adapter on a single card, in QLoRA, from a request file.
#
# Everything the plan validates before a larger run: a 4-bit base and a LoRA adapter
# trained over it, 4,096 tokens a sequence, one sequence at a time. The request is
# `qlora_config.py`'s; this script turns it into LLaMA-Factory's YAML, builds an
# isolated environment from the Trainer's pinned read-only LLaMA-Factory (so the
# block's own heavy environment is left alone), refuses a card that is in use, runs
# the training in the foreground, and writes down what it cost: the time a step took
# and the card's peak memory.
#
#   WHERE THIS RUNS: on the GPU host, under /local/data/<user>/legoflow on a shared
#   machine (never under a home directory with a quota). Serve nothing on the card
#   while this runs: `serve_local_model.sh` and this script are scheduled one after
#   the other, not together.
#
#   USAGE:
#     bash scripts/train_qlora.sh --request run.json [--env DIR] [--llama-factory DIR] [--dry-run]
#
#   --dry-run shows every command the run would execute, with the checks that need no
#   card: the request, the YAML and the dataset registration (which it writes, as
#   the run would), the environment, the card's memory. It builds no environment
#   and starts no training.
#
#   Exit status: 0 done (or the plan shown); 2 a request or a path that cannot be
#   used; 3 the card is in use; anything else is LLaMA-Factory's own.
set -euo pipefail

BLOCK_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
REQUEST=""
ENV_DIR="${ENV_DIR:-}"
FACTORY="${LLAMA_FACTORY:-}"
DRY_RUN=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --request) REQUEST="$2"; shift 2 ;;
    --env) ENV_DIR="$2"; shift 2 ;;
    --llama-factory) FACTORY="$2"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    *) echo "ERROR: unknown argument $1" >&2; exit 2 ;;
  esac
done
[[ -n "$REQUEST" ]] || { echo "ERROR: --request <run.json> is required" >&2; exit 2; }
[[ -f "$REQUEST" ]] || { echo "ERROR: no request at $REQUEST" >&2; exit 2; }
ENV_DIR="${ENV_DIR:-$(dirname "$REQUEST")/env}"
FACTORY="${FACTORY:-$BLOCK_DIR/repos/LLaMA-Factory}"

die() { echo "ERROR: $*" >&2; exit 2; }

# ------------------------------------------------------------------------------
# 1. The request into LLaMA-Factory's YAML, registered dataset beside it. A request
#    that cannot run stops here, before any environment is built.
# ------------------------------------------------------------------------------
python3 "$BLOCK_DIR/scripts/qlora_config.py" --request "$REQUEST" --check || exit 2
RUN_DIR="$(python3 - "$REQUEST" <<'PY'
import json, sys
print(json.load(open(sys.argv[1]))["output_dir"])
PY
)"
[[ -f "$FACTORY/pyproject.toml" ]] || die "no LLaMA-Factory at $FACTORY (give --llama-factory or LLAMA_FACTORY)"
python3 "$BLOCK_DIR/scripts/qlora_config.py" --request "$REQUEST" --out "$RUN_DIR" >&2
GPU="$(python3 - "$REQUEST" <<'PY'
import json, sys
print(int(json.load(open(sys.argv[1])).get("gpu", 0)))
PY
)"
PRECISION="$(python3 - "$REQUEST" <<'PY'
import json, sys
print(str(json.load(open(sys.argv[1])).get("precision", "nf4")).strip().lower())
PY
)"

# ------------------------------------------------------------------------------
# 2. The card: refuse one that is in use. The training needs the card alone.
# ------------------------------------------------------------------------------
CARD="$(nvidia-smi --query-gpu=memory.used,memory.total --format=csv,noheader,nounits --id="$GPU" 2>/dev/null | head -1)"
[[ -n "$CARD" ]] || die "no card $GPU: nvidia-smi names no such device"
USED="$(echo "${CARD%%,*}" | tr -d ' ')"; TOTAL="$(echo "${CARD##*,}" | tr -d ' ')"
[[ "$USED" =~ ^[0-9]+$ && "$TOTAL" =~ ^[0-9]+$ ]] || die "card $GPU reports '${CARD}', not two numbers of MiB"
if (( USED > TOTAL / 4 )); then
  echo "ERROR: card $GPU is in use (${USED} of ${TOTAL} MiB taken): stop what runs on it, or choose another with \"gpu\"" >&2
  exit 3
fi

# ------------------------------------------------------------------------------
# 3. An isolated environment from the pinned, read-only LLaMA-Factory: its own
#    dependencies at the versions the block pins (scripts/install_env.sh), the
#    trainer from a copy of its source so that nothing is written into the
#    checkout, and bitsandbytes for the 4-bit base. It is built once; the
#    versions it resolved are written down beside the run.
# ------------------------------------------------------------------------------
SOURCE="${ENV_DIR}-llamafactory"       # the trainer's source, copied: the checkout stays as it is
build_environment() {
  local pins pip
  pins="$(grep -E '^(TORCH_INDEX|TORCH_VERSION|TORCHVISION_VERSION|TORCHAUDIO_VERSION|TRANSFORMERS_VERSION|FLA_VERSION|FSSPEC_VERSION|TILELANG_VERSION)=' "$BLOCK_DIR/scripts/install_env.sh")"
  eval "$pins"
  pip=(uv pip install --python "$ENV_DIR/bin/python")
  uv venv "$ENV_DIR" --python 3.12
  "${pip[@]}" "torch==$TORCH_VERSION" "torchvision==$TORCHVISION_VERSION" "torchaudio==$TORCHAUDIO_VERSION" --index-url "$TORCH_INDEX"
  mkdir -p "$SOURCE"
  rsync -a --delete --exclude .git "$FACTORY/" "$SOURCE/"
  if [[ "$PRECISION" == "nf4" ]]; then
    "${pip[@]}" "$SOURCE" bitsandbytes
  else
    "${pip[@]}" "$SOURCE"
  fi
  "${pip[@]}" --no-deps --upgrade "flash-linear-attention==$FLA_VERSION" "fla-core==$FLA_VERSION" \
      "transformers==$TRANSFORMERS_VERSION" "fsspec==$FSSPEC_VERSION"
  "${pip[@]}" "tilelang==$TILELANG_VERSION"
}

echo "plan for $REQUEST:"
echo "  card:        $GPU ($USED of $TOTAL MiB taken)"
if [[ ! -x "$ENV_DIR/bin/llamafactory-cli" ]]; then
  if [[ "$PRECISION" == "nf4" ]]; then
    echo "  environment: build $ENV_DIR from $FACTORY with bitsandbytes (one card, 4-bit)"
  else
    echo "  environment: build $ENV_DIR from $FACTORY (one card, $PRECISION)"
  fi
fi
echo "  encode:      $ENV_DIR/bin/python $BLOCK_DIR/scripts/encode_native_sft.py --yaml $RUN_DIR/train.yaml --overwrite"
echo "  check:       $ENV_DIR/bin/python $BLOCK_DIR/scripts/check_records.py --yaml $RUN_DIR/train.yaml"
echo "  training:    $ENV_DIR/bin/llamafactory-cli train $RUN_DIR/train.yaml"
echo "  recorded:    $RUN_DIR/env_versions.txt, $RUN_DIR/peak_vram.txt, $RUN_DIR/trainer_state.json"
if [[ "$DRY_RUN" == "1" ]]; then
  echo "  (dry run: nothing built, nothing started)"
  exit 0
fi

[[ -x "$ENV_DIR/bin/llamafactory-cli" ]] || build_environment
ENV_DIR="$ENV_DIR" "$ENV_DIR/bin/python" -m pip freeze > "$RUN_DIR/env_versions.txt" 2>/dev/null || uv pip freeze --python "$ENV_DIR/bin/python" > "$RUN_DIR/env_versions.txt"
# The card is bound by name: the check and the training see this one card and no other.
export CUDA_VISIBLE_DEVICES="$GPU"
# Encode records natively into tokenized_path when configured, then verify with the trainer itself.
if python3 - "$RUN_DIR/train.yaml" <<'PY'
import sys, yaml
cfg = yaml.safe_load(open(sys.argv[1], encoding="utf-8")) or {}
raise SystemExit(0 if cfg.get("tokenized_path") else 1)
PY
then
  "$ENV_DIR/bin/python" "$BLOCK_DIR/scripts/encode_native_sft.py" --yaml "$RUN_DIR/train.yaml" --overwrite || exit 2
fi
"$ENV_DIR/bin/python" "$BLOCK_DIR/scripts/check_records.py" --yaml "$RUN_DIR/train.yaml" || exit 2

# ------------------------------------------------------------------------------
# 4. Training in the foreground; the card's peak memory sampled beside it.
# ------------------------------------------------------------------------------
mkdir -p "$RUN_DIR"
echo 0 > "$RUN_DIR/peak_vram.txt"     # before the sampler starts: a run that dies still reports what it saw
( PEAK=0; while true; do
    NOW="$(nvidia-smi --query-gpu=memory.used --format=csv,noheader,nounits --id="$GPU" 2>/dev/null | head -1)"
    [[ "${NOW:-0}" =~ ^[0-9]+$ ]] && (( NOW > PEAK )) && PEAK="$NOW" && echo "$PEAK" > "$RUN_DIR/peak_vram.txt"
    sleep 2
  done ) &
SAMPLER=$!
trap 'kill "$SAMPLER" 2>/dev/null || true' EXIT
"$ENV_DIR/bin/llamafactory-cli" train "$RUN_DIR/train.yaml"
kill "$SAMPLER" 2>/dev/null || true
wait "$SAMPLER" 2>/dev/null || true
echo "peak: $(cat "$RUN_DIR/peak_vram.txt" 2>/dev/null || echo '?') MiB on card $GPU"
echo "done: $RUN_DIR (trainer_state.json holds the steps and the time; train_results.json the loss)"
