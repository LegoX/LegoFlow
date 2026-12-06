#!/usr/bin/env bash
# End the agent of a trial that has stalled, so Harbor's own retry reruns it.
#
#   bash scripts/harbor_stall_watchdog.sh <block-dir> --job <job-dir> [--idle-minutes N] [--interval S] [--grace S] [--dry-run]
#
# An agent is stalled when it has completed no LLM call and written nothing to
# its transcript for --idle-minutes, AND no command of its own is running. That
# combination has exactly one cause: the agent is waiting on a connection that
# will never answer. OpenCode has no request timeout, so once such a request
# is sent it waits until the agent time limit — with a 30,000 s budget that is
# eight hours of a container slot for a trial that can only end as a timeout.
#
# A long command (a build, a test suite) has a process of its own under the
# agent and is never touched. A slow LLM call returns within the proxy's own
# per-attempt timeout, well under the default idle threshold.
#
# The agent process is sent SIGTERM, then SIGKILL after a grace period. Harbor
# sees the agent exit non-zero, records a retryable agent error and reruns the
# trial (its own max_retries; scripts/harbor_repair.sh afterwards). Every action
# is appended to <job-dir>/stall_watchdog.log.
#
# System sleep is not a stall. When the machine sleeps, nothing can write; in
# the short dark-wake windows of a sleeping laptop every agent then looks
# stalled, and ending them there threw away hours of work (12 trials in one
# night). So a pause far longer than the interval between two passes puts the
# watchdog at rest for --idle-minutes: every trial gets a fresh idle window.

# The watchdog also ends the job itself when the upstream refuses every call.
# An agent whose model calls are all rejected gives up seconds after its first
# one; Harbor retries it and moves on, and each further task dies the same way.
# One quota that ran out at night consumed 99 trials in three hours like this.
# Four different tasks whose agent quit within minutes of starting, all within
# a quarter of an hour, is never a model result, so the job is stopped while
# the tasks it has not started are still unstarted; scripts/harbor_repair.sh
# re-runs what was cut once the upstream answers. Counted by task (Harbor's own
# retries make three trials of one) and over that window (quits hours apart
# have nothing in common). The watchdog keeps watching afterwards: a stop that
# found nothing to stop must not leave the job unguarded.
#
# The loop ends when the job is finished, when the job is stopped this way, or
# when the process that started it is gone. Harbor writes the job's result.json
# as soon as the first trial finishes and keeps updating it; only a non-null
# finished_at marks the end.
set -uo pipefail

BLOCK_DIR="${1:?usage: harbor_stall_watchdog.sh <block-dir> --job <job-dir> [--idle-minutes N] [--interval S] [--dry-run]}"
shift
JOB=""
IDLE_MINUTES=45
INTERVAL=60
GRACE=20
DRY_RUN=0
while [[ $# -gt 0 ]]; do
    case "$1" in
        --job) JOB="${2:?--job needs a job directory}"; shift ;;
        --idle-minutes) IDLE_MINUTES="${2:?--idle-minutes needs a number}"; shift ;;
        --interval) INTERVAL="${2:?--interval needs a number}"; shift ;;
        --grace) GRACE="${2:?--grace needs a number}"; shift ;;
        --dry-run) DRY_RUN=1 ;;
        *) echo "harbor_stall_watchdog.sh: unknown argument: $1" >&2; exit 2 ;;
    esac
    shift
done
[[ -n "$JOB" && -d "$JOB" ]] || { echo "harbor_stall_watchdog.sh: --job must name an existing job directory" >&2; exit 2; }
[[ "$IDLE_MINUTES" =~ ^[1-9][0-9]*$ && "$INTERVAL" =~ ^[1-9][0-9]*$ && "$GRACE" =~ ^[0-9]+$ ]] || {
    echo "harbor_stall_watchdog.sh: --idle-minutes and --interval must be positive integers, --grace a non-negative one" >&2; exit 2; }
DOCKER="${HARBOR_DOCKER:-docker}"
LOG="$JOB/stall_watchdog.log"
CLASSIFIER="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/harbor_trial_status.py"
REFUSED_AFTER=4      # different tasks whose agent quit soon after starting, in the last quarter hour
PARENT=$PPID
KILLED=" "      # trials already ended in this run: Harbor needs a moment to react
LAST_PASS=0     # when the previous pass ran
SETTLED_AT=0    # when a suspension was last noticed; 0 = none

log() { printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >>"$LOG"; }
now() { date +%s; }
command -v "$DOCKER" >/dev/null 2>&1 || { echo "harbor_stall_watchdog.sh: $DOCKER not found" >&2; exit 2; }

job_finished() {
    [[ -f "$JOB/result.json" ]] && python3 -c 'import json, sys; sys.exit(0 if json.load(open(sys.argv[1])).get("finished_at") else 1)' "$JOB/result.json" 2>/dev/null
}

# container <trial name>: Harbor names the trial's compose project after the
# trial (lower-cased, any other character becomes "-").
container_of() { printf '%s' "$1" | tr -c 'a-zA-Z0-9_-' '-' | tr 'A-Z' 'a-z'; }

# running <container>: 0 when the container exists and is running.
running() { [[ "$("$DOCKER" inspect --format '{{.State.Running}}' "$1" 2>/dev/null)" == "true" ]]; }

# processes <container>: "pid ppid args" lines from inside the container.
processes() { "$DOCKER" exec "$1" sh -c 'ps -eo pid,ppid,args 2>/dev/null || ps -eo pid,ppid,args' 2>/dev/null; }

# True when a command of the agent's own is running under it.
has_tool_running() {  # <ps lines> <agent pids...>
    local lines="$1"; shift
    local pid ppid _
    while read -r pid ppid _; do
        [[ -n "${pid:-}" ]] || continue
        for agent in "$@"; do [[ "$ppid" == "$agent" ]] && return 0; done
    done <<<"$lines"
    return 1
}

# agent_pids <ps lines>: the agent processes — they run from the mounted
# runtime; their wrappers (bash -c, tee) do not match.
agent_pids() {
    local pid _ args
    while read -r pid _ args; do
        [[ -n "${pid:-}" && "$args" == *"/opt/custom-agent-runtime/"* && "$args" != *"bash -c"* && "$args" != *"ps -eo"* ]] && echo "$pid"
    done <<<"$1"
}

newest_write() {  # newest_write <trial dir> <now>: seconds since the agent last wrote anything
    local newest="" path mtime=""
    for path in "$1/agent/litellm-trajectory.jsonl" "$1"/agent/*.txt "$1/trial.log"; do
        [[ -f "$path" ]] || continue
        [[ -z "$newest" || "$path" -nt "$newest" ]] && newest="$path"
    done
    [[ -n "$newest" ]] || { echo 0; return 0; }
    mtime="$(stat -c %Y "$newest" 2>/dev/null || stat -f %m "$newest" 2>/dev/null || true)"
    [[ "$mtime" =~ ^[0-9]+$ ]] && echo "$(( $2 - mtime ))" || echo 0
}

log "watchdog started: idle threshold ${IDLE_MINUTES} min, every ${INTERVAL} s$( [[ "$DRY_RUN" == 1 ]] && echo ' (dry run)')"
STARTED=$(now)
while ! job_finished; do
    kill -0 "$PARENT" 2>/dev/null || { log "starter is gone; exiting"; exit 0; }
    quit="$(python3 "$CLASSIFIER" --job-dir "$JOB" --quit-since "$STARTED" --quit-only 2>/dev/null | sed -n 's/^QUIT=//p')"
    if [[ "${quit:-0}" -ge "$REFUSED_AFTER" ]]; then
        if [[ "$DRY_RUN" == 1 ]]; then
            log "$quit tasks whose agent quit within minutes of starting in the last quarter hour: the upstream is refusing their calls; would stop the job"
            echo "$quit tasks quit soon after starting; would stop the job"
            exit 0
        fi
        log "$quit tasks whose agent quit within minutes of starting in the last quarter hour: the upstream is refusing their calls; stopping the job so its unstarted tasks stay unrun"
        bash "$BLOCK_DIR/scripts/stop.sh" --job "$(basename "$JOB")" >>"$LOG" 2>&1 || log "stop.sh failed"
        sleep "$INTERVAL"
        continue
    fi
    NOW=$(now)
    if (( LAST_PASS > 0 && NOW - LAST_PASS > INTERVAL * 5 )); then
        SETTLED_AT=$NOW
        log "the machine was suspended for $(( (NOW - LAST_PASS) / 60 )) min; no agent is judged stalled before it has been awake for ${IDLE_MINUTES} min"
    fi
    LAST_PASS=$NOW
    if (( SETTLED_AT > 0 && NOW - SETTLED_AT < IDLE_MINUTES * 60 )); then
        sleep "$INTERVAL"
        continue
    fi
    for trial in "$JOB"/*/; do
        trial="${trial%/}"
        [[ -f "$trial/trial.log" && ! -f "$trial/result.json" && -d "$trial/agent" ]] || continue
        name="$(basename "$trial")"
        [[ " $KILLED " == *" $name "* ]] && continue
        idle=$(( $(newest_write "$trial" "$NOW") / 60 ))
        (( idle >= IDLE_MINUTES )) || continue
        container="$(container_of "$name")-main-1"
        running "$container" || continue
        ps_lines="$(processes "$container")"
        pids=($(agent_pids "$ps_lines"))
        [[ ${#pids[@]} -gt 0 ]] || continue
        if has_tool_running "$ps_lines" "${pids[@]}"; then
            log "$name: idle ${idle} min but a command is running; left alone"
            continue
        fi
        if [[ "$DRY_RUN" == 1 ]]; then
            log "$name: stalled ${idle} min with no command running; would end agent pid(s) ${pids[*]}"
            echo "$name stalled ${idle} min; would end agent pid(s) ${pids[*]}"
            continue
        fi
        log "$name: stalled ${idle} min with no command running; ending agent pid(s) ${pids[*]}"
        KILLED+="$name "
        for pid in "${pids[@]}"; do "$DOCKER" exec "$container" kill -TERM "$pid" >/dev/null 2>&1 || true; done
        sleep "$GRACE"
        for pid in "${pids[@]}"; do "$DOCKER" exec "$container" kill -KILL "$pid" >/dev/null 2>&1 || true; done
    done
    sleep "$INTERVAL"
done
log "job finished; exiting"
