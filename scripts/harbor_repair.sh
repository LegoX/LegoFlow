#!/usr/bin/env bash
# Re-run the tasks of a finished Harbor job whose trials measured nothing.
#
#   bash scripts/harbor_repair.sh <block-dir> --job <job-dir> [--passes N] [--max-one-turn 1] [--platform linux/amd64]
#
# With --platform the passes run under that image platform and re-run only the
# tasks whose environment never came up. On an arm64 host that is how a task
# image that only builds for amd64 gets its run: under emulation, with the
# agent runtime mounted from its image instead of a path extracted for the
# host. Everything else about the launch is unchanged.
#
# For each pass, scripts/harbor_trial_status.py decides which tasks of the
# latest job directory need another run; if there are none, it stops. Otherwise
# the block's own start.sh is invoked with its repair hint (EVAL_REPAIR_OF or
# TRAJGEN_REPAIR_OF) pointing at that job directory, so the repair runs through
# the exact launch path of a normal job (preflight, proxy and its guard,
# trajectory logging, conversion) and only differs in two ways: the job is named <main job>-rpr<N> and every task that
# already has a usable trial is excluded.
#
# A repair is a job of its own on purpose: the main job's result.json keeps
# describing the main run, which is what the converter and the weakness report
# read. Hand a consumer every job that should count:
#   build_weakness_report.py --jobs <main> <main>-rpr1 ...
#   merge_sft_data.py --jobs <main>,<main>-rpr1
set -euo pipefail

BLOCK_DIR="${1:?usage: harbor_repair.sh <block-dir> --job <job-dir> [--passes N]}"
shift
BLOCK_DIR="$(cd "$BLOCK_DIR" && pwd)"
BLOCK="$(basename "$BLOCK_DIR")"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
JOB=""
PASSES=2
MAX_ONE_TURN=1
PLATFORM=""
while [[ $# -gt 0 ]]; do
    case "$1" in
        --job) JOB="${2:?--job needs a job directory}"; shift ;;
        --passes) PASSES="${2:?--passes needs a number}"; shift ;;
        --max-one-turn) MAX_ONE_TURN="${2:?--max-one-turn needs a number}"; shift ;;
        --platform) PLATFORM="${2:?--platform needs a value, e.g. linux/amd64}"; shift ;;
        *) echo "harbor_repair.sh: unknown argument: $1" >&2; exit 2 ;;
    esac
    shift
done
[[ -n "$JOB" ]] || { echo "harbor_repair.sh: --job is required" >&2; exit 2; }
[[ "$PASSES" =~ ^[0-9]+$ && "$MAX_ONE_TURN" =~ ^[0-9]+$ ]] || { echo "harbor_repair.sh: --passes/--max-one-turn must be integers" >&2; exit 2; }
[[ -f "$BLOCK_DIR/scripts/start.sh" ]] || { echo "harbor_repair.sh: $BLOCK_DIR has no scripts/start.sh" >&2; exit 2; }
LATEST="$(cd "$JOB" && pwd)"
# The name each launcher reads, which is not derived from the block's directory
# name: deriving it (EVALUATOR_REPAIR_OF) handed the launcher a variable it
# never looked at, so the pass ran as a full job with nothing excluded.
case "$BLOCK" in
    evaluator) HINT_VAR=EVAL_REPAIR_OF ;;
    tracer) HINT_VAR=TRAJGEN_REPAIR_OF ;;
    *) echo "harbor_repair.sh: $BLOCK has no repair contract (evaluator, tracer)" >&2; exit 2 ;;
esac
PLATFORM_VAR="${HINT_VAR%_REPAIR_OF}_REPAIR_PLATFORM"      # tells start.sh to mount the runtime from the image

for ((pass = 1; pass <= PASSES; pass++)); do
    status="$(python3 "$ROOT/harbor_trial_status.py" --job-dir "$LATEST" --max-one-turn "$MAX_ONE_TURN" ${PLATFORM:+--build-failures-only})"
    retry="$(sed -n 's/^RETRY=//p' <<<"$status")"
    reasons="$(tr -d '{}' <<<"$(sed -n 's/^REASONS=//p' <<<"$status")")"
    echo "harbor_repair.sh: pass $pass/$PASSES — $(basename "$LATEST"): $retry task(s) to re-run ($reasons)"
    [[ "$retry" =~ ^[0-9]+$ && "$retry" -gt 0 ]] || { echo "harbor_repair.sh: nothing left to repair."; break; }

    jobs_root="$(dirname "$LATEST")"
    main="$(basename "$LATEST")"
    main="${main%-rpr*}"
    env "$HINT_VAR=$LATEST" ${PLATFORM:+"$PLATFORM_VAR=$PLATFORM" DOCKER_DEFAULT_PLATFORM="$PLATFORM"} bash "$BLOCK_DIR/scripts/start.sh"
    repair="$(ls -dt "$jobs_root/$main"-rpr* 2>/dev/null | head -1 || true)"
    [[ -n "$repair" && -d "$repair" ]] || { echo "harbor_repair.sh: start.sh left no $main-rpr* job directory in $jobs_root" >&2; exit 1; }
    echo "REPAIR_JOB_DIR=$repair"
    LATEST="$repair"
done
