#!/usr/bin/env bash
# Stop this block's running Harbor job(s) and proxy cleanly (Harbor first, so
# its environments are torn down while the proxy is still up), then remove any
# leftover trial containers and networks.
#
#   bash scripts/stop.sh [--job NAME] [--dry-run] [--grace SECONDS]
#
# Stops every running job of this block. See scripts/stop_harbor_job.sh at the
# repo root for the order of operations and why it matters.
set -uo pipefail
BLOCK_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
bash "$BLOCK_DIR/../../scripts/stop_harbor_job.sh" "$BLOCK_DIR" "$@"
