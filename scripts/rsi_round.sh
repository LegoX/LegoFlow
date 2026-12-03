#!/usr/bin/env bash
# One round of the RSI loop, one stage at a time.
#
#   bash scripts/rsi_round.sh <stage> [--dry-run]        rsi_round.sh status
#
#   measure       evaluator with EVAL_CONFIG; repeats > 1 also builds the weakness report
#   target        curator gate: directives_round_NNN.yaml from the live weakness report
#   pool          training pool toward those directives, never touching the eval split
#   rollout       tracer with TRAJGEN_CONFIG over that pool
#   sft           merge the round's tracer jobs (every scaffold, repair passes) into one dataset
#   train         trainer with SFT_CONFIG: real SFT, or the identity checkpoint when
#                 training.fake_train is true (no GPU needed)
#   fork          the three children of this round's checkpoint (Active, Frozen, Teacher-only), planned or
#                 continued after an interrupt; a child trained from another parent is refused
#   closing-eval  evaluator with RSI_EVAL_CLOSING_PROFILE, pointed at the trained checkpoint
#   report        weakness report NNN+1 from the closing eval, keyed to the round receipt
#   close         two-part verdict into the curator's hypothesis ledger
#   status        which stages of the round have left their artifacts
#
# Each stage is one existing command run with a block's own profile; the driver
# only works out which command comes next and refuses a stage whose inputs are
# not on disk yet. It never edits a profile or a config.
#
# Environment (profiles are block-relative unless absolute, as the blocks expect):
#   RSI_ROUND=1                 EVAL_CONFIG  TRAJGEN_CONFIG  SFT_CONFIG
#   RSI_EVAL_CLOSING_PROFILE    evaluator profile of the closing eval
#   RSI_GATE_FLAGS              extra flags for the gate, e.g. "--supply-basis sft --allow-absolute-weakness"
#   RSI_POOL_COUNT=40  RSI_EXCLUDE_LEVEL=repo  RSI_SFT_PER_TASK_CAP=2
#   RSI_TRACER_JOBS             comma-separated main tracer job names (default: the tracer profile's prefix)
#   RSI_ROLLOUT_CUTOFF          why the sft stage may merge while a tracer job is still running
#   RSI_RECORD_ADMISSION       off | shadow (default) | apply: is each converted record usable training
#                               data? shadow records the verdict next to each job, apply lets only the
#                               records that passed into the merge (tracer admit_sft_records.py)
#   RSI_AUDIT_NOTE              free-text caveat recorded on the ledger row before closing
#   RSI_FRONTIER_BANDS          Tracer's task bands for the pool stage (default: its artifacts/pool_feedback/frontier_bands.json)
#   RSI_SEAL_DIR RSI_LESSONS RSI_ROLLOUT_LEDGER   the fork stage's inputs: the sealed audit, the lessons
#                               (one lesson a line) and the rollouts ledger; RSI_STUDENT_COLLECTORS and
#                               RSI_TOKENIZER default to "student" and to the parent's base; RSI_SERVING_REQUEST,
#                               the request that served the parent, gives each trained child its own
#   RSI_EVAL_EXPECTED_CHECKPOINT  RSI_ROUND_RECEIPT  a child of a fork for closing-eval and report: its
#                               checkpoint and its own receipt (the fork stage prints both), in place of the
#                               round's trained checkpoint
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ROUND="${RSI_ROUND:-1}"
[[ "$ROUND" =~ ^[1-9][0-9]*$ ]] || { echo "rsi_round.sh: RSI_ROUND must be a positive integer (got '$ROUND')" >&2; exit 2; }
STAGE="${1:?usage: rsi_round.sh <measure|target|pool|rollout|sft|train|fork|closing-eval|report|close|status> [--dry-run]}"
shift
DRY=0
[[ "${1:-}" != "--dry-run" ]] || DRY=1

curator="$ROOT/blocks/curator"; tracer="$ROOT/blocks/tracer"; trainer="$ROOT/blocks/trainer"; evaluator="$ROOT/blocks/evaluator"
pad="$(printf '%03d' "$ROUND")"
weakness="$evaluator/artifacts/weakness/weakness_report.json"
directives="$curator/artifacts/targeting/directives_round_$pad.yaml"
ledger="$curator/artifacts/targeting/hypothesis_ledger.yaml"
split="$evaluator/artifacts/eval_split/eval_task_ids.txt"
pool="$curator/artifacts/targeting/pool_round_$pad"
merged="$tracer/artifacts/sft_data/round_$pad"

die() { echo "rsi_round.sh: $*" >&2; exit 1; }
need() {  # need <file-or-dir> <what to do first>
    [[ -e "$1" ]] || die "$2 is not at $1"
}
say() { echo "rsi_round.sh: $*"; }
run() {  # run <block dir> <"A=B C=D" or empty> <command...>: there, with those variables set
    local dir="$1" vars="${2:-}" assignments=()
    shift 2
    [[ -z "$vars" ]] || read -ra assignments <<<"$vars"
    if [[ "$DRY" == "1" ]]; then
        echo "DRY-RUN: (cd $dir) && ${vars:+$vars }$*"
    else
        (cd "$dir" && env ${assignments[@]+"${assignments[@]}"} "$@")
    fi
}

# Where the trainer wrote this round's receipt: train.sh STEP 3 records the path
# in its profile. The fallback is the run directory above the checkpoint —
# never the checkpoint's own directory, which is what makes a round 'unknown'.
trained() {  # trained <checkpoint|receipt>: echo one path of the trained round, or nothing
    local checkpoint receipt
    checkpoint="$(cfg "$sft_profile" "$trainer" runtime_info.output.checkpoint_path.value)"
    [[ -n "$checkpoint" ]] || return 1
    if [[ "$1" == "checkpoint" ]]; then echo "$checkpoint"; return 0; fi
    receipt="$(cfg "$sft_profile" "$trainer" runtime_info.output.round_receipt.value)"
    echo "${receipt:-$(dirname "$checkpoint")/round_receipt.json}"
}

# The checkpoint a closing evaluation scores, and its receipt: a child of a fork (RSI_EVAL_EXPECTED_CHECKPOINT
# and RSI_ROUND_RECEIPT, as the fork stage prints them), else the round's trained checkpoint.
evaluated() {  # sets checkpoint and receipt
    if [[ -n "${RSI_EVAL_EXPECTED_CHECKPOINT:-}" ]]; then
        checkpoint="$RSI_EVAL_EXPECTED_CHECKPOINT"
        [[ -n "${RSI_ROUND_RECEIPT:-}" ]] || die "set RSI_ROUND_RECEIPT to the round receipt of $checkpoint"
        receipt="$RSI_ROUND_RECEIPT"
        return
    fi
    sft_profile="$(profile SFT_CONFIG "${SFT_CONFIG:-}" trainer "$trainer")"
    checkpoint="$(trained checkpoint)" || die "the trainer has not written checkpoint_path back to $sft_profile (run the train stage)"
    receipt="$(trained receipt)"
    need "$receipt" "the round receipt of this training run"
}

# cfg <profile> <block> <dotted path>: the value of one leaf, empty when unset or null.
cfg() {
    python3 - "$1" "$2" "$3" <<'PY'
import sys
from pathlib import Path
import yaml

path = Path(sys.argv[1])
path = path if path.is_absolute() else Path(sys.argv[2]) / path
try:
    node = yaml.safe_load(path.read_text()) or {}
except (OSError, yaml.YAMLError) as exc:
    sys.exit(f"rsi_round.sh: cannot read profile {path}: {exc}")
for part in sys.argv[3].split("."):
    node = node.get(part) if isinstance(node, dict) else None
print("" if node is None else node)
PY
}

profile() {  # profile <block> <name>: absolute path of a block-relative profile
    [[ -n "${2:-}" ]] || die "set $1 (the $3's profile) or pass it in the environment"
    [[ "$2" = /* ]] && echo "$2" || echo "$4/$2"
}

jobs_of() {  # jobs_of <jobs-dir> <main job name>: the job and its repair passes, comma-separated
    local main
    main="$(basename "$2")"
    (cd "$1" && shopt -s nullglob && ls -d "$main" "$main"-rpr*) | paste -sd, -
}

# Harbor writes a job's result.json as soon as its first trial finishes; only a
# non-null finished_at means the job is over.
job_finished() {  # job_finished <job dir>
    [[ -f "$1/result.json" ]] && python3 -c 'import json, sys; sys.exit(0 if json.load(open(sys.argv[1])).get("finished_at") else 1)' "$1/result.json" 2>/dev/null
}

closing_jobs() {  # closing jobs that finished
    local prefix="$1" job
    [[ -n "$prefix" ]] || die "the closing profile sets no harbor_job.job_name_prefix; set RSI_EVAL_CLOSING_JOBS"
    for job in "$evaluator/artifacts/jobs/$prefix"-20*; do
        job_finished "$job" && echo "$job"
    done
    return 0            # "none yet" is a finding for the caller, not a failure here
}

case "$STAGE" in
  measure)
    eval_profile="$(profile EVAL_CONFIG "${EVAL_CONFIG:-}" evaluator "$evaluator")"
    [[ -f "$eval_profile" ]] || die "evaluator profile not found: $eval_profile"
    run "$evaluator" "EVAL_CONFIG=$eval_profile" bash scripts/start.sh
    ;;
  target)
    need "$weakness" "the weakness report (run the measure stage, or build_weakness_report.py)"
    [[ -e "$directives" ]] && die "round $ROUND already has directives at $directives (the ledger is append-only)"
    run "$curator" "" python3 scripts/apply_targeting.py --report "$weakness" --pool-root artifacts/swe_tasks ${RSI_GATE_FLAGS:-}
    ;;
  pool)
    need "$directives" "the round's directives (run the target stage)"
    need "$split" "the frozen eval split (evaluator scripts/freeze_eval_split.py)"
    # What Tracer's rollouts showed about each task steers the selection once its bands exist.
    bands_args=()
    if [[ -f "${RSI_FRONTIER_BANDS:-$tracer/artifacts/pool_feedback/frontier_bands.json}" ]]; then
        bands_args=(--bands "${RSI_FRONTIER_BANDS:-$tracer/artifacts/pool_feedback/frontier_bands.json}")
    else
        say "no task bands yet ($tracer/artifacts/pool_feedback/frontier_bands.json): every task is selected as if never rolled out"
    fi
    run "$curator" "" python3 scripts/select_stratified_tasks.py --plan "$directives" --exclude-ids "$split" \
        --exclude-level "${RSI_EXCLUDE_LEVEL:-repo}" --count "${RSI_POOL_COUNT:-40}" --out "$pool" ${bands_args[@]+"${bands_args[@]}"}
    ;;
  rollout)
    need "$pool/verifiable_tasks.txt" "the round's training pool (run the pool stage)"
    tracer_profile="$(profile TRAJGEN_CONFIG "${TRAJGEN_CONFIG:-}" tracer "$tracer")"
    [[ -f "$tracer_profile" ]] || die "tracer profile not found: $tracer_profile"
    pointed="$(cfg "$tracer_profile" "$tracer" runtime_info.input.task_source.stratified_dataset_dir)"
    [[ -n "$pointed" ]] || die "the tracer profile does not set task_source.stratified_dataset_dir"
    [[ "$(cd "$tracer" && cd "$pointed" 2>/dev/null && pwd)" == "$(cd "$pool" && pwd)" ]] \
        || die "the tracer profile rolls out on $pointed, not on this round's pool $pool"
    run "$tracer" "TRAJGEN_CONFIG=$tracer_profile" bash scripts/start.sh
    ;;
  sft)
    tracer_profile="$(profile TRAJGEN_CONFIG "${TRAJGEN_CONFIG:-}" tracer "$tracer")"
    if [[ -n "${RSI_TRACER_JOBS:-}" ]]; then
        mains="${RSI_TRACER_JOBS//,/ }"
    else
        prefix="$(cfg "$tracer_profile" "$tracer" runtime_info.input.harbor_job.job_name_prefix)"
        [[ -n "$prefix" ]] || die "the tracer profile sets no harbor_job.job_name_prefix; set RSI_TRACER_JOBS"
        mains="$(cd "$tracer/artifacts/jobs" && ls -d "$prefix"-20* | grep -v -- '-rpr' || true)"
    fi
    [[ -n "$mains" ]] || die "no tracer job of this round under $tracer/artifacts/jobs"
    jobs=""
    for main in $mains; do
        [[ -f "$tracer/artifacts/sft_data/$main/lf.json" ]] || die "tracer job $main has no converted lf.json yet"
        # Harbor retries a failed trial, so a job can still be running long after its last
        # solved trial. Merging then leaves every later trial out of the round: that is a
        # cut-off, and has to be asked for.
        if ! job_finished "$tracer/artifacts/jobs/$main"; then
            [[ -n "${RSI_ROLLOUT_CUTOFF:-}" ]] \
                || die "tracer job $main is still running (no finished_at in its result.json); wait for it, or set RSI_ROLLOUT_CUTOFF='<why now>' to freeze this round's dataset without its remaining trials"
            say "rollout cut off while $main is still running: $RSI_ROLLOUT_CUTOFF"
        fi
        jobs="${jobs:+$jobs,}$(jobs_of "$tracer/artifacts/jobs" "$main")"
    done
    # A solved trajectory is not yet training data: the Trainer may cut its repair off, it may
    # have solved nothing, or its fix may not be its own. The Trainer's template and cutoff are
    # read from its profile, the values its training YAML is generated from.
    admission="${RSI_RECORD_ADMISSION:-shadow}"
    [[ "$admission" =~ ^(off|shadow|apply)$ ]] || die "RSI_RECORD_ADMISSION must be off, shadow or apply (got '$admission')"
    # What the rollouts showed about each task, for the next round's pool: this round's Tracer jobs and every
    # earlier one. Without a trial to read there is nothing to band.
    band_args=(--tasks-dir "${RSI_TASKS_DIR:-$curator/artifacts/merged_swe_tasks}")
    [[ -d "$curator/artifacts/merged_swe_tasks" || -n "${RSI_TASKS_DIR:-}" ]] || band_args=()
    bands="${RSI_FRONTIER_BANDS:-artifacts/pool_feedback/frontier_bands.json}"   # the file the pool stage reads
    [[ "$bands" == /* ]] || bands="$tracer/$bands"
    run "$tracer" "" python3 scripts/build_pool_feedback.py --add-jobs ${jobs//,/ } ${band_args[@]+"${band_args[@]}"} \
        --out "$bands" || say "no task bands written (nothing to band yet)"
    admitted=()
    if [[ "$admission" != off ]]; then
        template="qwen3_5" cutoff="131072"
        if [[ -n "${SFT_CONFIG:-}" ]]; then
            sft_profile="$(profile SFT_CONFIG "${SFT_CONFIG}" trainer "$trainer")"
            template="$(cfg "$sft_profile" "$trainer" runtime_info.input.training.template)"
            cutoff="$(cfg "$sft_profile" "$trainer" runtime_info.input.training.cutoff_len)"
            template="${template:-qwen3_5}" cutoff="${cutoff:-131072}"
            tokenizer="$(cfg "$sft_profile" "$trainer" runtime_info.input.model.model_name_or_path)"   # the student's own
            for knob in mask_history train_on_prompt; do      # what the admission does not model, it must not judge
                setting="$(cfg "$sft_profile" "$trainer" "runtime_info.input.training.$knob")"
                [[ "$setting" != true && "$setting" != True ]] || die "the Trainer profile sets training.$knob; the record admission models it only switched off"
            done
        else
            say "no SFT_CONFIG: records are judged against the default Trainer contract ($template, cutoff $cutoff)"
        fi
        task_args=()
        [[ -d "${RSI_TASKS_DIR:-$curator/artifacts/merged_swe_tasks}" ]] && task_args=(--tasks-dir "${RSI_TASKS_DIR:-$curator/artifacts/merged_swe_tasks}")
        run "$tracer" "" python3 scripts/admit_sft_records.py --jobs "$jobs" --mode "$admission" --cutoff-len "$cutoff" --template "$template" \
            ${tokenizer:+--tokenizer "$tokenizer"} ${task_args[@]+"${task_args[@]}"}
        [[ "$admission" != apply ]] || admitted=(--admitted)
    fi
    run "$tracer" "" python3 scripts/merge_sft_data.py --jobs "$jobs" --per-task-cap "${RSI_SFT_PER_TASK_CAP:-2}" ${admitted[@]+"${admitted[@]}"} --out-dir "$merged"
    ;;
  train)
    need "$merged/lf.json" "the round's merged SFT dataset (run the sft stage)"
    sft_profile="$(profile SFT_CONFIG "${SFT_CONFIG:-}" trainer "$trainer")"
    [[ -f "$sft_profile" ]] || die "trainer profile not found: $sft_profile"
    [[ "$(cfg "$sft_profile" "$trainer" runtime_info.input.source.type)" == "local_lf" ]] \
        || die "the trainer profile must take source.type local_lf for a loop round"
    # The profile names the LF file (what train.sh registers), or the directory holding it.
    lf_path="$(python3 -c 'import os, sys; print(os.path.realpath(os.path.join(sys.argv[1], sys.argv[2])))' "$trainer" "$(cfg "$sft_profile" "$trainer" runtime_info.input.source.lf_path)")"
    merged_real="$(python3 -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$merged")"
    [[ "$lf_path" == "$merged_real" || "$lf_path" == "$merged_real/lf.json" ]] \
        || die "the trainer profile does not train on this round's dataset $merged"
    if [[ "$(cfg "$sft_profile" "$trainer" runtime_info.input.training.fake_train)" == "true" ]]; then
        say "training.fake_train is true: the checkpoint will be the base model, unchanged"
    fi
    run "$trainer" "SFT_CONFIG=$sft_profile LEGOFLOW_RSI_ROUND=$ROUND" bash scripts/start.sh
    ;;
  fork)
    # One fork: the three children of this round's trained checkpoint (Active, Frozen, Teacher-only), each
    # with its lessons, its request and its training YAML beside the others, or the same plan continued after
    # an interrupt. The same command does both: what finished is reused, a child trained from another parent
    # is refused, and nothing is bought or trained a second time (scripts/round_fork.py). Only the children
    # whose receipts hold get a closing evaluation queued, each bound to its own receipt; the child that is
    # propagated is Active.
    #   RSI_SEAL_DIR            the sealed audit (blocks/evaluator/scripts/seal_subsets.py)   [required]
    #   RSI_LESSONS             lessons.jsonl, one lesson a line (scripts/compact_lesson.py)   [required]
    #   RSI_ROLLOUT_LEDGER      the rollouts ledger (blocks/tracer/scripts/allocate_rollouts.py) [required]
    #   RSI_STUDENT_COLLECTORS  the student collectors' names in the ledger, comma-separated (default: student)
    #   RSI_TOKENIZER           the student's tokenizer (default: the parent's base)
    #   RSI_SERVING_REQUEST     the request that served the parent; each trained child gets its own from it
    #   RSI_SERVING_ROOT        where the repository stands on the machine that serves the models, when that is
    #                           another machine: the child's adapter is named under it in the serving request
    #   RSI_GPU                 the card every child trains on, as the host numbers it (default: 0)
    # After the plan, each child whose receipt holds gets its closing profile (beside its request: inside the
    # checkpoint it would change what the receipt hashed), its own job prefix, and the printed variables that
    # `closing-eval` and `report` then take (scripts/round_fork.py closing).
    sft_profile="$(profile SFT_CONFIG "${SFT_CONFIG:-}" trainer "$trainer")"
    checkpoint="$(trained checkpoint)" || die "the trainer has not written checkpoint_path back to $sft_profile (run the train stage)"
    receipt="$(trained receipt)"
    need "$receipt" "the round receipt of the parent (the training run this fork continues)"
    base="$(cfg "$sft_profile" "$trainer" runtime_info.input.model.model_name_or_path)"
    [[ -n "$base" ]] || die "the trainer profile names no model.model_name_or_path (the children's base)"
    if [[ "$base" != /* && -e "$trainer/$base" ]]; then
      base="$trainer/$base"                  # a relative path is the block's; a Hub id at a revision is left as it is
    fi
    [[ -n "${RSI_SEAL_DIR:-}" ]] || die "set RSI_SEAL_DIR to the sealed audit's directory"
    [[ -n "${RSI_LESSONS:-}" ]] || die "set RSI_LESSONS to lessons.jsonl"
    [[ -n "${RSI_ROLLOUT_LEDGER:-}" ]] || die "set RSI_ROLLOUT_LEDGER to the rollouts ledger"
    fork_dir="$trainer/artifacts/model/forks/round_$pad"
    run "$ROOT" "" python3 scripts/round_fork.py fork --parent-receipt "$receipt" --base "$base" \
        --seal "$RSI_SEAL_DIR" --lessons "$RSI_LESSONS" --ledger "$RSI_ROLLOUT_LEDGER" --out "$fork_dir" \
        --round "$ROUND" --tokenizer "${RSI_TOKENIZER:-$base}" --students "${RSI_STUDENT_COLLECTORS:-student}" --gpu "${RSI_GPU:-0}"
    [[ -f "$fork_dir/plan.json" ]] || { say "no plan yet: the fork was only shown"; exit 0; }
    [[ -f "$fork_dir/plan.json" ]] || { say "no plan yet: the fork was only shown"; exit 0; }
    closing="$(profile RSI_EVAL_CLOSING_PROFILE "${RSI_EVAL_CLOSING_PROFILE:-}" evaluator "$evaluator")"
    serving="${RSI_SERVING_REQUEST:-}"
    [[ -z "$serving" || "$serving" = /* ]] || serving="$ROOT/$serving"
    run "$ROOT" "" python3 scripts/round_fork.py closing --plan "$fork_dir/plan.json" --closing "$closing" \
        ${serving:+--serving "$serving"} ${RSI_SERVING_ROOT:+--serving-root "$RSI_SERVING_ROOT"}
    ;;
  closing-eval)
    evaluated
    closing="$(profile RSI_EVAL_CLOSING_PROFILE "${RSI_EVAL_CLOSING_PROFILE:-}" evaluator "$evaluator")"
    [[ -f "$closing" ]] || die "closing-eval profile not found: $closing"
    [[ "$(cfg "$closing" "$evaluator" runtime_info.input.local_model_serving.from_trainer_checkpoint)" == "$checkpoint" ]] \
        || die "set local_model_serving.from_trainer_checkpoint to $checkpoint in $closing"
    run "$evaluator" "EVAL_CONFIG=$closing" bash scripts/start.sh
    ;;
  report)
    evaluated
    closing="$(profile RSI_EVAL_CLOSING_PROFILE "${RSI_EVAL_CLOSING_PROFILE:-}" evaluator "$evaluator")"
    prefix="$(cfg "$closing" "$evaluator" runtime_info.input.harbor_job.job_name_prefix)"
    if [[ -z "${RSI_EVAL_CLOSING_JOBS:-}" ]]; then
        # A report is written once per (checkpoint, jobs, dataset). One written while a
        # repair pass still runs would be followed by a second after it, and the curator
        # would read the difference between the two as progress of the model.
        for running in "$evaluator/artifacts/jobs/$prefix"-20*-rpr*; do
            [[ -e "$running" ]] && ! job_finished "$running" || continue
            die "repair pass $(basename "$running") of the closing eval is still running; report after it has finished (a report is written once per checkpoint and set of jobs), or name the jobs by hand with RSI_EVAL_CLOSING_JOBS"
        done
    fi
    jobs="$(closing_jobs "$prefix" | paste -sd' ' -)"
    [[ -z "${RSI_EVAL_CLOSING_JOBS:-}" ]] || jobs="$RSI_EVAL_CLOSING_JOBS"
    [[ -n "$jobs" ]] || die "no finished closing-eval job under $evaluator/artifacts/jobs"
    say "closing jobs: $jobs"
    # Job names given by hand resolve under the jobs directory.
    paths=()
    for job in $jobs; do
        [[ -f "$job/result.json" ]] || job="$evaluator/artifacts/jobs/$(basename "$job")"
        job_finished "$job" || die "closing-eval job has not finished (no finished_at in $job/result.json)"
        paths+=("$job")
    done
    jobs="${paths[*]}"
    dataset="$(cfg "${paths[0]}/config.yaml" "$evaluator" runtime_info.input.task_source.dataset_name)"
    [[ -n "$dataset" ]] || die "could not read the closing eval's dataset name from $snapshot"
    audit="$evaluator/artifacts/reserve/audit_slice.txt"
    [[ -f "$audit" ]] || say "no audit slice at $audit; the report will cover every task"
    run "$evaluator" "" python3 scripts/build_weakness_report.py --jobs $jobs --dataset "$dataset" \
        --dataset-dir "${RSI_DATASET_DIR:-$evaluator/artifacts/datasets/legoflow-pool-antihack}" --audit-slice "$audit" \
        --out "$weakness" --history-dir "$evaluator/artifacts/weakness/history" \
        --response-matrix "$evaluator/artifacts/response_matrix.jsonl" --ledger "$evaluator/artifacts/loop/ledger.yaml" \
        --receipt "$receipt" ${directives:+--prev-directives "$directives"}
    ;;
  close)
    need "$ledger" "the hypothesis ledger (run the target stage)"
    need "$weakness" "the closing weakness report (run the report stage)"
    if [[ -n "${RSI_AUDIT_NOTE:-}" ]]; then
        run "$curator" "" python3 scripts/apply_targeting.py --record-audit --round "$ROUND" --audit-outcome applied \
            --audit-note "$RSI_AUDIT_NOTE"
    fi
    run "$curator" "" python3 scripts/apply_targeting.py --close-round --round "$ROUND" --new-report "$weakness"
    ;;
  status)
    sft_profile=""
    if [[ -n "${SFT_CONFIG:-}" ]]; then
        sft_profile="$(cd "$trainer" && cd "$(dirname "$SFT_CONFIG")" 2>/dev/null && pwd)/$(basename "$SFT_CONFIG")"
        [[ -f "$sft_profile" ]] || sft_profile=""
    fi
    verdict="$(python3 - "$ledger" "$ROUND" <<'PY'
import sys
from pathlib import Path
try:
    import yaml
    rows = yaml.safe_load(Path(sys.argv[1]).read_text()) or []
    row = next((r for r in rows if r.get("round") == int(sys.argv[2])), None)
    print("closed" if row and row.get("verdict") else "open" if row else "")
except (OSError, ImportError, ValueError, yaml.YAMLError):
    print("")
PY
)"
    state() { [[ -e "$1" ]] && echo "done" || echo "-"; }
    printf '%-14s %s\n' "round:" "$ROUND"
    printf '%-14s %s\n' "measure:" "$(python3 - "$evaluator/artifacts/weakness/history" <<'PY'
import sys
from pathlib import Path
history = sorted(Path(sys.argv[1]).glob("weakness_report_*.json")) if Path(sys.argv[1]).is_dir() else []
print(f"{len(history)} report(s)" if history else "-")
PY
)"
    printf '%-14s %s\n' "target:" "$([[ -e "$directives" ]] && echo "done, ledger $verdict" || echo "-")"
    printf '%-14s %s\n' "pool:" "$([[ -f "$pool/verifiable_tasks.txt" ]] && echo "$(wc -l < "$pool/verifiable_tasks.txt" | tr -d ' ') tasks" || echo "-")"
    printf '%-14s %s\n' "sft:" "$([[ -f "$merged/lf.json" ]] && echo "$(python3 -c "import json,sys;print(len(json.load(open(sys.argv[1]))))" "$merged/lf.json") records" || echo "-")"
    trained_note="-"
    if [[ -n "$sft_profile" ]] && checkpoint="$(trained checkpoint)" && [[ -f "$(trained receipt)" ]]; then
        trained_note="receipt for $checkpoint"
    fi
    printf '%-14s %s\n' "train:" "$trained_note"
    ;;
  *)
    die "unknown stage '$STAGE' (measure|target|pool|rollout|sft|train|closing-eval|report|close|status)"
    ;;
esac
