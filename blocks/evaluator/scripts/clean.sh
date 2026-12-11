#!/usr/bin/env bash
# Clean this block's run artifacts.
#
#   (default)   Remove the temporary output of a run: disposable logs and
#               generated proxy state. Keeps the environments and everything
#               expensive or impossible to reconstruct from artifacts/archives
#               alone — job results, prepared gold datasets, extracted agent
#               runtimes, and run records.
#
#   --all       Wipe artifacts/ completely except git-tracked files and the RSI
#               loop memory. Asks for confirmation twice.
#
# Git-tracked files and RSI loop memory are never removed in either mode.
set -euo pipefail

BLOCK_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BLOCK_NAME="$(basename "$BLOCK_DIR")"
ARTIFACTS_DIR="${EVAL_ARTIFACTS_DIR:-$BLOCK_DIR/artifacts}"

# Kept in default mode. Rationale for the non-obvious ones:
#   jobs     — per-task eval results and trajectories; rerunning costs tokens
#   datasets — prepared Harbor gold datasets (adapter + LLM tagging)
#   runtime  — extracted agent runtimes
# RSI loop memory — measurement ledger, weakness history, frozen audit slice, frozen eval split,
#   response matrix (append-only longitudinal IRT history; regenerating it
#   destroys the record) and the benchmark identity index. It is a local run
#   record that is never committed, so it is kept in BOTH modes: nothing else
#   stands between `clean.sh --all` and losing the loop's history.
KEEP_LOOP_MEMORY=(loop weakness reserve response_matrix.jsonl bench_identity eval_split)
# Kept in default mode only.
KEEP_DEFAULT=(env envs index.yaml archives jobs datasets runtime "${KEEP_LOOP_MEMORY[@]}")
# Concurrency-control files, never data. Kept in BOTH modes so a clean-all cannot
# break the mutual exclusion that protects a running smoke.
KEEP_ALWAYS=(.archive.lock .smoke.lock)

MODE=default
DRY_RUN=0
ASSUME_YES=0

for arg in "$@"; do
    case "$arg" in
        -n|--dry-run) DRY_RUN=1 ;;
        --all)        MODE=all ;;
        --yes)        ASSUME_YES=1 ;;
        --outputs)
            echo "ERROR: --outputs is not supported; primary outputs are kept by" >&2
            echo "  default and only removed by --all, which wipes artifacts/" >&2
            echo "  entirely after confirmation." >&2
            exit 2
            ;;
        -h|--help)
            cat <<EOF
Usage: $(basename "$0") [--dry-run] [--all [--yes]]

  (no flags)  Remove temporary run output under $ARTIFACTS_DIR.
              Keeps: ${KEEP_DEFAULT[*]}
  --all       Wipe artifacts/ except git-tracked files and RSI loop memory (confirms twice).
  --dry-run   Print what would be removed and exit.
EOF
            exit 0
            ;;
        *) echo "Unknown arg: $arg" >&2; exit 2 ;;
    esac
done

# Resolve symlinks and reject broad/custom roots before any recursive deletion.
# EVAL_ARTIFACTS_DIR exists for isolated tests and alternate artifact volumes,
# but the final path must still be an explicitly named artifacts directory.
ARTIFACTS_DIR="$(python3 -c 'import sys,pathlib;print(pathlib.Path(sys.argv[1]).expanduser().resolve())' "$ARTIFACTS_DIR")"
if [[ "$(basename "$ARTIFACTS_DIR")" != "artifacts" || "$ARTIFACTS_DIR" == "/" \
   || "$ARTIFACTS_DIR" == "$BLOCK_DIR" || ( -n "${HOME:-}" && "$ARTIFACTS_DIR" == "$HOME" ) ]]; then
    echo "ERROR: refusing to clean unsafe artifacts path: $ARTIFACTS_DIR" >&2
    exit 2
fi

is_tracked() {
    [[ -n "$(git -C "$BLOCK_DIR" ls-files -- "$1" 2>/dev/null | head -1)" ]]
}

if [[ ! -d "$ARTIFACTS_DIR" ]]; then
    echo "  (no artifacts/ dir at $ARTIFACTS_DIR — skipping artifacts cleanup)"
else
    if command -v flock >/dev/null 2>&1; then
        exec 8>"$ARTIFACTS_DIR/.smoke.lock"
        if ! flock -n 8; then
            echo "ERROR: refusing to clean while an eval smoke is running" >&2
            exit 2
        fi
    fi

    if [[ "$MODE" == "all" && "$DRY_RUN" == "0" && "$ASSUME_YES" == "0" ]]; then
        echo "############################################################"
        echo "  CLEAN ALL — $BLOCK_NAME: wipes $ARTIFACTS_DIR entirely,"
        echo "  keeping only git-tracked files and the RSI loop memory (ledger,"
        echo "  weakness history, audit slice, eval split, response matrix)."
        echo "  This deletes the Harbor uv env and LiteLLM venv, every eval job"
        echo "  result and trajectory, the prepared gold datasets, the extracted"
        echo "  agent runtimes, and all run archives."
        echo ""
        echo "  Make sure no eval job is running."
        echo "############################################################"
        if [[ ! -t 0 ]]; then
            echo "ERROR: --all needs an interactive terminal (or pass --yes)." >&2
            exit 2
        fi
        read -r -p "Type 'yes' to continue: " reply
        [[ "$reply" == "yes" ]] || { echo "Aborted."; exit 1; }
        read -r -p "Type 'clean all $BLOCK_NAME' to proceed: " reply2
        [[ "$reply2" == "clean all $BLOCK_NAME" ]] || { echo "Aborted."; exit 1; }
    fi

    shopt -s nullglob dotglob
    for entry in "$ARTIFACTS_DIR"/*; do
        name="$(basename "$entry")"
        skip=0
        for k in "${KEEP_ALWAYS[@]}" "${KEEP_LOOP_MEMORY[@]}"; do
            [[ "$name" == "$k" ]] && { skip=1; break; }
        done
        if [[ "$skip" == "0" && "$MODE" == "default" ]]; then
            for k in "${KEEP_DEFAULT[@]}"; do
                [[ "$name" == "$k" ]] && { skip=1; break; }
            done
        fi
        if [[ "$skip" == "0" ]] && is_tracked "$entry"; then
            echo "  keeping (git-tracked): $name"
            skip=1
        fi
        [[ "$skip" == "1" ]] && continue
        if [[ "$DRY_RUN" == "1" ]]; then
            echo "  [dry-run] would remove: $entry"
        else
            echo "  removing: $entry"
            rm -rf "$entry"
        fi
    done
    shopt -u nullglob dotglob
fi

# Stale nohack limit-registries: smoke runs create one file per --limit value
# under the (gitignored) hack_control dir. The full registry and the nohack
# task dataset are kept — only the disposable limitN variants are removed.
NOHACK_CONTROL_DIR="$BLOCK_DIR/repos/harbor/scripts/git_ignore/hack_control"
shopt -s nullglob
for entry in "$NOHACK_CONTROL_DIR"/registry.swebench_verified_nohack.limit*.json; do
    if [[ "$DRY_RUN" == "1" ]]; then
        echo "  [dry-run] would remove: $entry"
    else
        echo "  removing: $entry"
        rm -f "$entry"
    fi
done
shopt -u nullglob

echo "  clean done for $BLOCK_NAME (mode: $MODE)."
