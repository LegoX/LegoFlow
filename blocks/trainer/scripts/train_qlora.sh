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
# 3. An isolated environment from the pinned, read-only LLaMA-Factory. It is built
#    once; the versions it resolved are written down beside the run.
# ------------------------------------------------------------------------------
INSTALL=("uv" "pip" "install" "--python" "$ENV_DIR/bin/python" "$FACTORY[torch,metrics,bitsandbytes]")
BUILD=()
[[ -x "$ENV_DIR/bin/llamafactory-cli" ]] || BUILD=("uv" "venv" "$ENV_DIR" "--python" "3.12" "${INSTALL[@]}")

echo "plan for $REQUEST:"
echo "  card:        $GPU ($USED of $TOTAL MiB taken)"
[[ ${#BUILD[@]} -gt 0 ]] && echo "  environment: ${BUILD[*]}"
echo "  training:    $ENV_DIR/bin/llamafactory-cli train $RUN_DIR/train.yaml"
echo "  recorded:    $RUN_DIR/env_versions.txt, $RUN_DIR/peak_vram.txt, $RUN_DIR/trainer_state.json"
if [[ "$DRY_RUN" == "1" ]]; then
  echo "  (dry run: nothing built, nothing started)"
  exit 0
fi

if [[ ${#BUILD[@]} -gt 0 ]]; then
  "${BUILD[@]}"
fi
ENV_DIR="$ENV_DIR" "$ENV_DIR/bin/python" -m pip freeze > "$RUN_DIR/env_versions.txt" 2>/dev/null || uv pip freeze --python "$ENV_DIR/bin/python" > "$RUN_DIR/env_versions.txt"

# ------------------------------------------------------------------------------
# 4. Training in the foreground; the card's peak memory sampled beside it.
# ------------------------------------------------------------------------------
mkdir -p "$RUN_DIR"
echo 0 > "$RUN_DIR/peak_vram.txt"     # before the sampler starts: a run that dies still reports what it saw
( PEAK=0; while true; do
    NOW="$(nvidia-smi --query-gpu=memory.used --format=csv,noheader,nounits --id="$GPU" 2>/dev/null | head -1)"
    [[ "${NOW:-0}" =~ ^[0-9]+$ ]] && (( NOW > PEAK )) && PEAK="$NOW" && echo "$PEAK" > "$RUN_DIR/peak_vram.txt"
    sleep 10
  done ) &
SAMPLER=$!
trap 'kill "$SAMPLER" 2>/dev/null || true' EXIT
"$ENV_DIR/bin/llamafactory-cli" train "$RUN_DIR/train.yaml"
kill "$SAMPLER" 2>/dev/null || true
wait "$SAMPLER" 2>/dev/null || true
echo "peak: $(cat "$RUN_DIR/peak_vram.txt" 2>/dev/null || echo '?') MiB on card $GPU"
echo "done: $RUN_DIR (trainer_state.json holds the steps and the time; train_results.json the loss)"
