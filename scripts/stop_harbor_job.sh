#!/usr/bin/env bash
# Stop every running Harbor job of one block, in the order that loses nothing.
#
#   bash scripts/stop_harbor_job.sh <block-dir> [--job NAME] [--dry-run] [--grace SECONDS]
#
#   --job stops only the jobs whose name starts with NAME (their proxies and
#   leftovers included) and leaves the block's other jobs running.
#
#   1. Harbor (`harbor run`) gets SIGINT, its own cancellation path: it stops
#      accepting trials and tears down the environments it built.
#   2. Only then is the block's LiteLLM proxy stopped. The other order is how a
#      paused campaign produced trials that died on "Unable to connect to API
#      (ConnectionRefused)": agents were still running against a proxy that was
#      already gone.
#   3. Whatever is left — containers and networks of trials Harbor did not get
#      to remove — is removed. A leaked trial network is not free: each one takes
#      one of Docker's address pools, and once those run out every new
#      environment fails to start.
#
# Block scope is the block directory: a process counts only when its command
# line names that block's paths, so a job of another block is never touched.
set -uo pipefail

BLOCK_DIR="${1:?usage: stop_harbor_job.sh <block-dir> [--job NAME] [--dry-run] [--grace SECONDS]}"
shift
DRY_RUN=0
GRACE=180
JOB=""
while [ $# -gt 0 ]; do
    case "$1" in
        --job) JOB="${2:?--job needs a job name}"; shift ;;
        -n|--dry-run) DRY_RUN=1 ;;
        --grace) GRACE="${2:?--grace needs a value}"; shift ;;
        *) echo "stop_harbor_job.sh: unknown arg: $1" >&2; exit 2 ;;
    esac
    shift
done
BLOCK_DIR="$(cd "$BLOCK_DIR" 2>/dev/null && pwd)" || { echo "stop_harbor_job.sh: no such block: $1" >&2; exit 2; }
# Escape the path for use inside an extended regex.
BLOCK_RE="${BLOCK_DIR//./\\.}"

say() { printf 'stop_harbor_job.sh: %s\n' "$*"; }
run() { if [ "$DRY_RUN" -eq 1 ]; then say "dry-run: $*"; else "$@"; fi; }

# PIDs whose command line matches the pattern, without this script's own tree.
pids_of() {
    local pattern="$1" pid
    pgrep -f -- "$pattern" 2>/dev/null | while IFS= read -r pid; do
        [ "$pid" = "$$" ] && continue
        ps -o command= -p "$pid" 2>/dev/null | grep -qv 'stop_harbor_job\.sh' && echo "$pid"
    done | awk '!seen[$0]++'
}

stop_pids() {  # stop_pids <label> <signal> <pids...>
    local label="$1" signal="$2"; shift 2
    local grace="${GRACE_OVERRIDE:-$GRACE}"
    [ $# -eq 0 ] && { say "no $label running."; return 0; }
    say "$label:"; local pid; for pid in "$@"; do say "  pid=$pid  $(ps -o command= -p "$pid" 2>/dev/null | cut -c1-140)"; done
    [ "$DRY_RUN" -eq 1 ] && return 0
    for pid in "$@"; do
        # A process that leads its own group (the proxy is started in its own
        # session) is signalled as a group: its worker holds the port.
        if [ "$(ps -o pgid= -p "$pid" 2>/dev/null | tr -d ' ')" = "$pid" ]; then
            kill -"$signal" -- "-$pid" 2>/dev/null || kill -"$signal" "$pid" 2>/dev/null || true
        else
            kill -"$signal" "$pid" 2>/dev/null || true
        fi
    done
    local end=$(( $(date +%s) + grace ))
    while [ "$(date +%s)" -lt "$end" ]; do
        local alive=0; for pid in "$@"; do kill -0 "$pid" 2>/dev/null && alive=1; done
        [ "$alive" -eq 0 ] && return 0
        sleep 2
    done
    say "$label still alive after ${grace}s; sending SIGKILL"
    for pid in "$@"; do kill -KILL "$pid" 2>/dev/null || true; done
}

# A job filter narrows every match: Harbor's command line names its job, and
# the proxy's names the job's LiteLLM artifact directory.
# --job is a prefix, so that "arm-a" names arm-a-<timestamp> and its repair passes.
# A whole job name (it ends in its -20<timestamp>) names that job alone: the stall
# watchdog of a job must not reach the repair pass that follows it.
JOB_RE=".*--job-name ${JOB//./\\.}"
PROXY_JOB_RE=".*artifacts/litellm/${JOB//./\\.}"
case "$JOB" in
    *-20[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9])
        JOB_RE="${JOB_RE}( |\$)"
        PROXY_JOB_RE="${PROXY_JOB_RE}(/|\$)" ;;
esac
HARBOR_PIDS="$(pids_of "harbor run .*${BLOCK_RE}${JOB_RE}")"
stop_pids "Harbor job(s) of $(basename "$BLOCK_DIR")" INT $HARBOR_PIDS
# Anything that ignored the interrupt (or was listed in a dry run) is terminated.
left="$(for pid in $HARBOR_PIDS; do kill -0 "$pid" 2>/dev/null && echo "$pid"; done)"
[ -n "$left" ] && stop_pids "Harbor job(s) of $(basename "$BLOCK_DIR") that ignored SIGINT" TERM $left

# The proxy runs from this block's own Harbor checkout; match the launcher and
# the litellm server under it.
PROXY_PIDS="$(pids_of "serve_litellm\.sh.*${BLOCK_RE}${PROXY_JOB_RE}" ; pids_of "litellm.*--port.*" | while IFS= read -r pid; do
    ps -o command= -p "$pid" 2>/dev/null | grep -q -- "${BLOCK_RE}${PROXY_JOB_RE}" && echo "$pid"; done)"
# Harbor gets the full grace to tear environments down; a proxy has no state
# to lose once no agent is left to serve.
GRACE_OVERRIDE=30 stop_pids "LiteLLM proxy (es) of $(basename "$BLOCK_DIR")" TERM $PROXY_PIDS

# Leftovers: compose projects whose working directory is a trial of this block.
if command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; then
    leftovers="$(docker ps -aq --filter 'label=com.docker.compose.project' 2>/dev/null)"
    if [ -n "$leftovers" ]; then
        for container in $leftovers; do
            workdir="$(docker inspect "$container" --format '{{ index .Config.Labels "com.docker.compose.project.working_dir" }}' 2>/dev/null)"
            case "$workdir" in
                "$BLOCK_DIR"/*) [[ -z "$JOB" || "$(basename "$workdir")" == "$JOB"* ]] || continue
                           say "removing leftover trial container $(docker inspect "$container" --format '{{.Name}}')"; run docker rm -f "$container" >/dev/null ;;
            esac
        done
    fi
    for network in $(docker network ls -q --filter 'label=com.docker.compose.network' 2>/dev/null); do
        workdir="$(docker network inspect "$network" --format '{{ index .Labels "com.docker.compose.project.working_dir" }}' 2>/dev/null)"
        case "$workdir" in
            "$BLOCK_DIR"/*) [[ -z "$JOB" || "$(basename "$workdir")" == "$JOB"* ]] || continue
                       say "removing leftover trial network $(docker network inspect "$network" --format '{{.Name}}')"; run docker network rm "$network" >/dev/null ;;
        esac
    done
fi
say "done."
exit 0
