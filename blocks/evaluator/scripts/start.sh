#!/usr/bin/env bash
# Run the configured Harbor evaluation command.
#
# Mirrors tracer/scripts/start.sh, but the evaluator block invokes Harbor with
# `--dataset <name>@<version> --registry-path …` so the benchmark is resolved from
# Harbor's registry (no local task copy). When task_source.no_hack is true,
# start.sh prepares the local swebench-verified-nohack registry and passes
# --agent-extra-allowed-host for the LiteLLM host.
set -euo pipefail

BLOCK_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CONFIG="${EVAL_CONFIG:-$BLOCK_DIR/config.yaml}"
[[ "$CONFIG" = /* ]] || CONFIG="$BLOCK_DIR/$CONFIG"
export EVAL_CONFIG="$CONFIG"
LOG_DIR="$BLOCK_DIR/artifacts/logs"
PRINT_COMMAND_ONLY=0

# Captured early so the EXIT trap (defined later, combined with cleanup_litellm)
# can record the true start time even if the script fails mid-setup.
RUN_STARTED_AT="$(date -u +%Y-%m-%dT%H:%M:%SZ)"

usage() {
  cat <<'EOF'
Usage:
  bash scripts/start.sh
  bash scripts/start.sh --update-repos
  bash scripts/start.sh --dry-run-command

Builds the default Harbor command from config.yaml and runs it inside
repos/harbor. Set EVAL_UPDATE_REPOS=1 or pass --update-repos to refresh Harbor
first. Add command_override in config.yaml only for special cases. Use
--dry-run-command to print the generated command without launching.
Before a real launch, a WARN (exit 77) from probe_llm_completion.sh blocks by
default; set EVAL_ALLOW_PROBE_WARN=1 only after explicitly accepting that warning.
EOF
}

UPDATE_REPOS="${EVAL_UPDATE_REPOS:-0}"
while [[ $# -gt 0 ]]; do
  case "$1" in
    --update-repos)
      UPDATE_REPOS=1
      shift
      ;;
    --dry-run-command)
      PRINT_COMMAND_ONLY=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "ERROR: unknown argument: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

cfg() {
  python3 - "$CONFIG" "$1" <<'PY'
import sys

try:
    import yaml
except ImportError:
    print("ERROR: PyYAML is required", file=sys.stderr)
    sys.exit(2)

config_path, dotted_key = sys.argv[1], sys.argv[2]
with open(config_path, encoding="utf-8") as fh:
    data = yaml.safe_load(fh) or {}

value = data
for part in dotted_key.split("."):
    if not isinstance(value, dict):
        value = None
        break
    value = value.get(part)

if value is None:
    print("")
elif isinstance(value, bool):
    print("true" if value else "false")
else:
    print(value)
PY
}

abspath() {
  local p="$1"
  if [[ "$p" = /* ]]; then
    echo "$p"
  else
    echo "$BLOCK_DIR/$p"
  fi
}

write_litellm_config() {
  local output="$1"
  local template="$2"
  python3 - "$CONFIG" "$output" "$template" <<'PY'
import os
from pathlib import Path
import sys

try:
    import yaml
except ImportError:
    print("ERROR: PyYAML is required", file=sys.stderr)
    sys.exit(2)

config_path, output_path, template_path = sys.argv[1:4]
def read_yaml(path):
    try:
        with open(path, encoding="utf-8") as stream:
            return yaml.safe_load(stream) or {}
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        location = f" at line {mark.line + 1}, column {mark.column + 1}" if mark else ""
        print(f"ERROR: invalid YAML in {path}{location}", file=sys.stderr)
        raise SystemExit(2)

config = read_yaml(config_path)

model_api = dict((config.get("runtime_info") or {}).get("input", {}).get("llm_api") or {})
proxy = (config.get("runtime_info") or {}).get("input", {}).get("litellm_proxy") or {}

env_base = os.getenv("OPENAI_API_BASE_URL") or os.getenv("OPENAI_BASE_URL")
env_key = os.getenv("OPENAI_API_KEY") or os.getenv("ANTHROPIC_API_KEY") or os.getenv("ANTHROPIC_AUTH_TOKEN")
env_model = os.getenv("OPENAI_MODEL") or os.getenv("ANTHROPIC_MODEL")
if env_base:
    model_api["api_base_url"] = env_base
    model_api["api_base"] = env_base
if env_key:
    model_api["api_key"] = env_key
if env_model:
    normalized_model = env_model if "/" in env_model else f"openai/{env_model}"
    model_api["model"] = normalized_model
    model_api["upstream_model"] = normalized_model

if "api_base_url" in model_api and "api_base" not in model_api:
    model_api["api_base"] = model_api["api_base_url"]
if "model" in model_api and "upstream_model" not in model_api:
    model_api["upstream_model"] = model_api["model"]

data = {}
if template_path:
    template_file = Path(template_path)
    if not template_file.is_file():
        print(f"ERROR: LiteLLM config template not found: {template_path}", file=sys.stderr)
        sys.exit(2)
    loaded = read_yaml(template_file)
    if not isinstance(loaded, dict):
        print(f"ERROR: LiteLLM config template must be a mapping: {template_path}", file=sys.stderr)
        sys.exit(2)
    data.update(loaded)

model_name = (model_api.get("upstream_model") or "").split("/")[-1]
data["model_list"] = [
    {
        "model_name": model_name,
        "litellm_params": {
            "model": model_api.get("upstream_model"),
            "api_base": model_api.get("api_base"),
            "api_key": model_api.get("api_key"),
            "input_cost_per_token": model_api.get("input_cost_per_token"),
            "output_cost_per_token": model_api.get("output_cost_per_token"),
        },
    }
]
if proxy.get("request_timeout"):
    # A silence limit on one upstream call (the proxy build's own default is
    # 6,000 s). A stream the gateway stops answering otherwise holds the agent
    # for 100 minutes; a call that keeps flowing is never cut.
    data["model_list"][0]["litellm_params"]["request_timeout"] = int(proxy["request_timeout"])
router_settings = data.get("router_settings") or {}
router_settings["optional_pre_call_checks"] = [
    "prompt_caching",
    "responses_api_deployment_check",
]
data["router_settings"] = router_settings
general_settings = data.get("general_settings") or {}
general_settings.update({
    "master_key": proxy.get("master_key"),
    "disable_spend_logs": True,
})
data["general_settings"] = general_settings
litellm_settings = data.get("litellm_settings") or {}
callbacks = ["trajectory_logger.trajectory_logger"]
if (proxy.get("guard") or {}).get("enabled", True):
    # Never hand the agent a cut upstream stream as a finished answer.
    callbacks.append("legoflow_proxy_guard.proxy_guard")
litellm_settings.update({
    "drop_params": True,
    "callbacks": callbacks,
    "use_chat_completions_url_for_anthropic_messages": True,
})
data["litellm_settings"] = litellm_settings

fd = os.open(output_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
os.chmod(output_path, 0o600)
with os.fdopen(fd, "w", encoding="utf-8") as fh:
    yaml.safe_dump(data, fh, sort_keys=False)
PY
}

# Print KEY=VALUE lines for one config mapping (default: env_extra).
export_run_environment() {
  python3 - "$CONFIG" "${1:-runtime_info.input.env_extra}" <<'PY'
import re
import sys

try:
    import yaml
except ImportError:
    print("ERROR: PyYAML is required", file=sys.stderr)
    sys.exit(2)

with open(sys.argv[1], encoding="utf-8") as fh:
    data = yaml.safe_load(fh) or {}

env = data
for part in sys.argv[2].split("."):
    env = env.get(part) if isinstance(env, dict) else None
env = env or {}
if not isinstance(env, dict):
    print(f"ERROR: runtime_info.input.{sys.argv[2].split('.', 1)[-1]} must be a mapping", file=sys.stderr)
    sys.exit(2)

for key, value in env.items():
    if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", str(key)):
        print(f"ERROR: invalid environment variable name: {key}", file=sys.stderr)
        sys.exit(2)
    if value is None:
        value = ""
    value = str(value).replace("\n", "\\n")
    print(f"{key}={value}")
PY
}

if [[ "$UPDATE_REPOS" == "1" ]]; then
  bash "$BLOCK_DIR/scripts/update_repos.sh"
fi

echo "=== evaluator preflight ==="
bash "$BLOCK_DIR/scripts/dryrun.sh"
echo ""

if [[ "$PRINT_COMMAND_ONLY" != "1" ]]; then
  echo "=== upstream completion launch gate ==="
  # Transient upstream latency (measured 3s p50 with 70s outliers on flash
  # gateways) must not kill a launch: retry the gate a few times before
  # refusing, per the probe's own "re-probe after ~60s" guidance.
  PROBE_RC=1
  PROBE_ATTEMPTS="${EVAL_PROBE_ATTEMPTS:-3}"
  for _attempt in $(seq 1 "$PROBE_ATTEMPTS"); do
    PROBE_RC=0
    bash "$BLOCK_DIR/scripts/probe_llm_completion.sh" && break || PROBE_RC=$?
    [[ "$_attempt" -lt "$PROBE_ATTEMPTS" ]] || break
    echo "probe attempt $_attempt/$PROBE_ATTEMPTS failed (rc=$PROBE_RC); retrying in 20s…" >&2
    sleep 20
  done
  case "$PROBE_RC" in
    0)
      ;;
    77)
      if [[ "${EVAL_ALLOW_PROBE_WARN:-0}" != "1" ]]; then
        echo "ERROR: completion probe returned WARN; refusing to launch without explicit EVAL_ALLOW_PROBE_WARN=1" >&2
        exit 1
      fi
      echo "WARNING: continuing after an explicitly accepted completion-probe warning." >&2
      ;;
    *)
      echo "ERROR: completion probe failed; refusing to launch Harbor." >&2
      exit 1
      ;;
  esac
  echo ""
fi

HARBOR_PATH_RAW="$(cfg meta_info.repositories.harbor.path)"
COMMAND_OVERRIDE="$(cfg runtime_info.input.command_override)"
UV_PROJECT_ENVIRONMENT_RAW="$(cfg meta_info.environment.harbor_uv)"
LITELLM_UV_RAW="$(cfg meta_info.environment.litellm_uv)"
HARBOR_JOBS_DIR_RAW="$(cfg runtime_info.input.harbor_job.jobs_dir)"

DATASET_NAME="$(cfg runtime_info.input.task_source.dataset_name)"
DATASET_VERSION="$(cfg runtime_info.input.task_source.version)"
REGISTRY_RAW="$(cfg runtime_info.input.task_source.registry_path)"
if [[ -z "$REGISTRY_RAW" && -n "$HARBOR_PATH_RAW" ]]; then
  REGISTRY_RAW="$HARBOR_PATH_RAW/registry.json"
fi
NO_HACK="$(cfg runtime_info.input.task_source.no_hack)"
NO_HACK="${NO_HACK:-false}"

PRODUCER_BLOCK="$(cfg producer_block)"
if [[ -z "$PRODUCER_BLOCK" ]]; then
  PRODUCER_BLOCK="evaluator"
fi
OUTPUT_FORMAT="$(cfg output_format)"
if [[ -z "$OUTPUT_FORMAT" ]]; then
  OUTPUT_FORMAT="litellm_logger_v0.1"
fi
AGENT_NAME="$(cfg runtime_info.input.agent.name)"
AGENT_VERSION="$(cfg runtime_info.input.agent.version)"
AGENT_MODEL_NAME="$(cfg runtime_info.input.agent.model_name)"
RUNTIME_MODEL="${OPENAI_MODEL:-${ANTHROPIC_MODEL:-}}"
if [[ -n "$RUNTIME_MODEL" ]]; then
  AGENT_MODEL_NAME="${RUNTIME_MODEL##*/}"
elif [[ -z "$AGENT_MODEL_NAME" ]]; then
  AGENT_MODEL_NAME="$(cfg runtime_info.input.llm_api.model)"
  if [[ -z "$AGENT_MODEL_NAME" ]]; then
    AGENT_MODEL_NAME="$(cfg runtime_info.input.llm_api.upstream_model)"
  fi
  AGENT_MODEL_NAME="${AGENT_MODEL_NAME##*/}"
fi
N_CONCURRENT="$(cfg runtime_info.input.harbor_job.n_concurrent)"
N_TASKS="$(cfg runtime_info.input.harbor_job.n_tasks)"
MAX_RETRIES="$(cfg runtime_info.input.harbor_job.max_retries)"
TIMEOUT_MULTIPLIER="$(cfg runtime_info.input.harbor_job.timeout_multiplier)"
REPEATS_RAW="$(cfg runtime_info.input.harbor_job.repeats)"
MAX_TURNS="$(cfg runtime_info.input.agent.max_turns)"
TEMPERATURE="$(cfg runtime_info.input.agent.temperature)"
# Optional: stretch only the agent's execution timeout (a slow gateway needs
# hours per trial, but build/verifier waits should not grow with it).
AGENT_TIMEOUT_MULTIPLIER="$(cfg runtime_info.input.harbor_job.agent_timeout_multiplier)"
MAX_CONCURRENT="$(cfg runtime_info.input.harbor_job.max_concurrent)"
# Optional image platform for every environment of this job (e.g. linux/amd64
# on an arm64 host, under emulation). Some task images only build for amd64;
# the agent runtime must then be amd64 too (an image mount, not a host path).
JOB_PLATFORM="${EVAL_REPAIR_PLATFORM:-$(cfg runtime_info.input.harbor_job.platform)}"
if [[ -n "$JOB_PLATFORM" ]]; then
  export DOCKER_DEFAULT_PLATFORM="$JOB_PLATFORM"
fi
# Optional operator cap: a host can only run so many task containers at once.
CAPACITY_ARGS=()
[[ "$PRINT_COMMAND_ONLY" == "1" ]] || CAPACITY_ARGS=(--prune)
DOCKER_CAPACITY="$(bash "$BLOCK_DIR/../../scripts/docker_capacity.sh" ${CAPACITY_ARGS[@]+"${CAPACITY_ARGS[@]}"} 2>/dev/null || true)"
if [[ "$DOCKER_CAPACITY" =~ ^[0-9]+$ ]]; then
  [[ "$DOCKER_CAPACITY" -ge 1 ]] || { echo "ERROR: Docker has no free network pool for a new trial environment (leaked networks? see docker network ls)" >&2; exit 1; }
  if [[ "$DOCKER_CAPACITY" -lt "$N_CONCURRENT" ]]; then
    echo "WARNING: n_concurrent lowered from $N_CONCURRENT to $DOCKER_CAPACITY: that is how many Docker network pools are free" >&2
    N_CONCURRENT="$DOCKER_CAPACITY"
  fi
fi
if [[ "$MAX_CONCURRENT" =~ ^[1-9][0-9]*$ && "$N_CONCURRENT" -gt "$MAX_CONCURRENT" ]]; then
  N_CONCURRENT="$MAX_CONCURRENT"
fi

[[ -n "$HARBOR_PATH_RAW" ]] || { echo "ERROR: meta_info.repositories.harbor.path is empty" >&2; exit 1; }
[[ -n "$DATASET_NAME" ]] || { echo "ERROR: runtime_info.input.task_source.dataset_name is empty" >&2; exit 1; }
[[ -n "$REGISTRY_RAW" ]] || { echo "ERROR: registry path not configured (set task_source.registry_path)" >&2; exit 1; }
[[ -n "$AGENT_NAME" ]] || { echo "ERROR: runtime_info.input.agent.name is empty" >&2; exit 1; }
[[ -n "$AGENT_VERSION" ]] || { echo "ERROR: runtime_info.input.agent.version is empty" >&2; exit 1; }
[[ -n "$AGENT_MODEL_NAME" ]] || { echo "ERROR: could not derive agent model_name from runtime_info.input.llm_api.model" >&2; exit 1; }
[[ -n "$HARBOR_JOBS_DIR_RAW" ]] || { echo "ERROR: runtime_info.input.harbor_job.jobs_dir is empty" >&2; exit 1; }
[[ -n "$N_CONCURRENT" ]] || { echo "ERROR: runtime_info.input.harbor_job.n_concurrent is empty" >&2; exit 1; }
[[ -n "$MAX_RETRIES" ]] || { echo "ERROR: runtime_info.input.harbor_job.max_retries is empty" >&2; exit 1; }
[[ -n "$TIMEOUT_MULTIPLIER" ]] || { echo "ERROR: runtime_info.input.harbor_job.timeout_multiplier is empty" >&2; exit 1; }

# RSI loop: harbor_job.repeats = k variance-gated repeats.
# k=1 keeps the pre-loop single-pass behavior exactly (job naming, artifacts,
# exit codes); k>1 reruns the Harbor + analysis section once per repeat with a
# fresh per-job LiteLLM proxy and -rN-suffixed job dirs, then joins the k job
# dirs into a weakness report. REPEAT_JOB_DIRS collects the completed repeat
# job dirs (run + analysis finished) that the report may be built from.
REPEATS="${REPEATS_RAW:-1}"
if ! [[ "$REPEATS" =~ ^[1-9][0-9]*$ ]]; then
  echo "ERROR: runtime_info.input.harbor_job.repeats must be a positive integer (got '${REPEATS_RAW}')" >&2
  exit 1
fi
REPEAT_JOB_DIRS=()
LITELLM_PID=""
if [[ "$REPEATS" -gt 1 && -n "$(cfg job_dir)" ]]; then
  echo "NOTE: repeats=$REPEATS with an explicit job_dir — each repeat's job dir gets its -rN suffix appended." >&2
fi

HARBOR_DIR="$(abspath "$HARBOR_PATH_RAW")"
[[ -e "$HARBOR_DIR/.git" ]] || { echo "ERROR: $HARBOR_PATH_RAW missing; run bash scripts/update_repos.sh" >&2; exit 1; }

# no_hack: remap to the local hardened swebench-verified-nohack dataset + registry.
# Keeps config.yaml's dataset_name as the source benchmark (swebench-verified).
SOURCE_DATASET_NAME="$DATASET_NAME"
if [[ "$NO_HACK" == "true" ]]; then
  if [[ "$DATASET_NAME" != "swebench-verified" ]]; then
    echo "ERROR: task_source.no_hack requires dataset_name=swebench-verified (got $DATASET_NAME)." >&2
    echo "       -100 subsets are not supported with no_hack (the remap would silently run the full 500-task set);" >&2
    echo "       cap a smoke run with harbor_job.n_tasks instead." >&2
    exit 1
  fi
  PREPARE_ARGS=()
  if [[ -n "$N_TASKS" ]]; then
    PREPARE_ARGS+=(--limit "$N_TASKS")
  fi
  NOHACK_REGISTRY_ABS="$(bash "$BLOCK_DIR/scripts/prepare_nohack.sh" "${PREPARE_ARGS[@]}")"
  DATASET_NAME="swebench-verified-nohack"
  DATASET_VERSION="1.0"
  REGISTRY_RAW="$NOHACK_REGISTRY_ABS"
  echo "no_hack=true: using dataset=$DATASET_NAME registry=$NOHACK_REGISTRY_ABS (source=$SOURCE_DATASET_NAME)"
fi

HARBOR_DATASET_SPEC="$DATASET_NAME"
if [[ -n "$DATASET_VERSION" ]]; then
  HARBOR_DATASET_SPEC="${DATASET_NAME}@${DATASET_VERSION}"
fi
REGISTRY_ABS="$(abspath "$REGISTRY_RAW")"
[[ -f "$REGISTRY_ABS" ]] || { echo "ERROR: registry.json not found at $REGISTRY_RAW" >&2; exit 1; }
if [[ "$DATASET_NAME" == terminal-curator ]]; then
  # Freeze the producer's publication pointer before proxy warmup. Registry
  # entries already name immutable task paths; the registry itself must refer
  # to that same batch if another producer publishes while this job starts.
  REGISTRY_ABS="$(python3 - "$REGISTRY_ABS" <<'PY'
from pathlib import Path
import sys
print(Path(sys.argv[1]).resolve(strict=True))
PY
)"
  python3 "$BLOCK_DIR/../terminal-curator/scripts/publication.py" --registry "$REGISTRY_ABS"
fi

JOB_NAME_PREFIX="$(cfg runtime_info.input.harbor_job.job_name_prefix)"
if [[ -z "$JOB_NAME_PREFIX" ]]; then
  JOB_NAME_PREFIX="${DATASET_NAME}-${AGENT_NAME}-${AGENT_VERSION}-${AGENT_MODEL_NAME}"
fi
JOB_NAME="${JOB_NAME_PREFIX}-$(date +%Y%m%d%H%M%S)"
JOB_DIR_RAW="$(cfg job_dir)"
if [[ -z "$JOB_DIR_RAW" ]]; then
  JOB_DIR_RAW="${HARBOR_JOBS_DIR_RAW%/}/$JOB_NAME"
fi
[[ -n "$JOB_DIR_RAW" ]] || { echo "ERROR: job_dir is empty" >&2; exit 1; }

# Suffix for one repeat's job name/dir: empty for a single pass (k=1 keeps the
# historical job naming byte-for-byte), "-r<i>" (1-based) for each repeat of a
# k>1 loop so the k job dirs stay distinct.
repeat_job_suffix() {
  local repeats="$1"
  local index="$2"
  if [[ "$repeats" -le 1 ]]; then
    printf ''
  else
    printf -- '-r%d' "$index"
  fi
}
if [[ -n "$UV_PROJECT_ENVIRONMENT_RAW" ]]; then
  export UV_PROJECT_ENVIRONMENT="$(abspath "$UV_PROJECT_ENVIRONMENT_RAW")"
fi
if [[ -n "${UV_PROJECT_ENVIRONMENT:-}" ]]; then
  HARBOR_PYTHON="$UV_PROJECT_ENVIRONMENT/bin/python"
else
  HARBOR_PYTHON="python3"
fi
[[ -x "$HARBOR_PYTHON" ]] || { echo "ERROR: Harbor Python not found or not executable: $HARBOR_PYTHON" >&2; exit 1; }
AGENT_NAME="$(cfg runtime_info.input.agent.name)"
export EVAL_AGENT_IMPORT_PATH="$(cfg runtime_info.input.agent.import_path)"
if [[ "$AGENT_NAME" == "host-python" && -z "$EVAL_AGENT_IMPORT_PATH" ]]; then
  echo "ERROR: runtime_info.input.agent.import_path is required when agent.name=host-python" >&2
  exit 1
fi
if [[ -z "$EVAL_AGENT_IMPORT_PATH" ]]; then
  case "$AGENT_NAME" in
    custom-claude-code)
      export EVAL_AGENT_IMPORT_PATH="harbor.agents.custom.claude_code:CustomClaudeCode"
      ;;
    custom-openhands-sdk)
      export EVAL_AGENT_IMPORT_PATH="harbor.agents.custom.openhands_sdk:CustomOpenHandsSDK"
      ;;
    custom-opencode)
      export EVAL_AGENT_IMPORT_PATH="harbor.agents.custom.opencode:CustomOpenCode"
      ;;
  esac
fi
export EVAL_AGENT_API_PROTOCOL="$(cfg runtime_info.input.agent.api_protocol)"
if [[ -z "$EVAL_AGENT_API_PROTOCOL" ]]; then
  case "$AGENT_NAME" in
    custom-claude-code)    export EVAL_AGENT_API_PROTOCOL="anthropic" ;;
    custom-openhands-sdk)  export EVAL_AGENT_API_PROTOCOL="openai" ;;
    custom-opencode)       export EVAL_AGENT_API_PROTOCOL="openai" ;;
    host-python)           export EVAL_AGENT_API_PROTOCOL="openai" ;;
  esac
fi
if [[ -n "$EVAL_AGENT_IMPORT_PATH" && "$EVAL_AGENT_IMPORT_PATH" != harbor.agents.custom.* ]]; then
  REPO_SCRIPTS_DIR="$(cd "$BLOCK_DIR/../.." && pwd)/scripts"
  export PYTHONPATH="${REPO_SCRIPTS_DIR}${PYTHONPATH:+:$PYTHONPATH}"
fi
export EVAL_AGENT_MODEL_NAME="$AGENT_MODEL_NAME"

mkdir -p "$LOG_DIR"
LOG_FILE="$LOG_DIR/evaluator_$(date +%Y-%m-%d_%H-%M-%S).log"

HARBOR_JOBS_DIR="$(abspath "$HARBOR_JOBS_DIR_RAW")"

export PYTHONDONTWRITEBYTECODE="${PYTHONDONTWRITEBYTECODE:-1}"
export EVAL_ARTIFACTS_DIR="$BLOCK_DIR/artifacts"
export EVAL_HARBOR_DATASET_NAME="$DATASET_NAME"
export EVAL_HARBOR_DATASET_VERSION="$DATASET_VERSION"
export EVAL_HARBOR_REGISTRY_PATH="$REGISTRY_ABS"
export EVAL_HARBOR_JOBS_DIR="$HARBOR_JOBS_DIR"
# The proxy's trajectory_logger routes "<job>/<trial>/agent/litellm-trajectory.jsonl"
# relative to TRAJECTORY_JOB_ROOT; without this export it falls back to the
# Harbor checkout's own jobs/ dir — a parents[2] coincidence that only matches
# the default --jobs-dir. Exported before any proxy start so every repeat's
# proxy inherits it.
export TRAJECTORY_JOB_ROOT="$HARBOR_JOBS_DIR"
export EVAL_JOB_NAME_PREFIX="$JOB_NAME_PREFIX"
if [[ "$AGENT_NAME" == "host-python" ]]; then
  export EVAL_RUNTIME_ROOT=""
  export EVAL_RUNTIME_SOURCE_IMAGE=""
  export EVAL_RUNTIME_HOST_PATH=""
  export EVAL_RUNTIME_IMAGE_SUBPATH=""
  export EVAL_CUSTOM_AGENT_RUNTIME_ROOT=""
  export EVAL_CUSTOM_AGENT_RUNTIME_ENV_SCRIPT=""
else
  export EVAL_RUNTIME_ROOT="$(cfg runtime_info.input.runtime_mount.container_runtime_root)"
  if [[ -z "$EVAL_RUNTIME_ROOT" ]]; then
    case "$AGENT_NAME" in
      custom-claude-code)    export EVAL_RUNTIME_ROOT="/opt/custom-agent-runtime/claude-code" ;;
      custom-openhands-sdk)  export EVAL_RUNTIME_ROOT="/opt/custom-agent-runtime/oh-sdk" ;;
      custom-opencode)       export EVAL_RUNTIME_ROOT="/opt/custom-agent-runtime/opencode" ;;
    esac
  fi
  export EVAL_RUNTIME_SOURCE_IMAGE="$(cfg runtime_info.input.agent.runtime_image)"
  RUNTIME_HOST_PATH_RAW="$(cfg runtime_info.input.agent.runtime_host_path)"
  # A repair under another platform cannot mount a runtime extracted for this host's architecture; the image carries its own.
  [[ -z "${EVAL_REPAIR_PLATFORM:-}" ]] || RUNTIME_HOST_PATH_RAW=""
  if [[ -n "$RUNTIME_HOST_PATH_RAW" ]]; then
    export EVAL_RUNTIME_HOST_PATH="$(abspath "$RUNTIME_HOST_PATH_RAW")"
  else
    export EVAL_RUNTIME_HOST_PATH=""
  fi
  export EVAL_RUNTIME_IMAGE_SUBPATH="$(cfg runtime_info.input.runtime_mount.image_subpath)"
  if [[ -z "$EVAL_RUNTIME_IMAGE_SUBPATH" ]]; then
    EVAL_RUNTIME_IMAGE_SUBPATH="${EVAL_RUNTIME_ROOT#/}"
    export EVAL_RUNTIME_IMAGE_SUBPATH
  fi
  export EVAL_CUSTOM_AGENT_RUNTIME_ROOT="$EVAL_RUNTIME_ROOT"
  export EVAL_CUSTOM_AGENT_RUNTIME_ENV_SCRIPT="$EVAL_RUNTIME_ROOT/runtime-env.sh"
  case "$AGENT_NAME" in
    custom-claude-code)    export EVAL_CUSTOM_AGENT_CLAUDE="$EVAL_RUNTIME_ROOT/bin/claude" ;;
    custom-openhands-sdk)  export EVAL_CUSTOM_AGENT_PYTHON="$EVAL_RUNTIME_ROOT/bin/python" ;;
    custom-opencode)       export EVAL_CUSTOM_AGENT_OPENCODE="$EVAL_RUNTIME_ROOT/bin/opencode" ;;
  esac
fi
# Portable host IP: hostname -I is Linux-only; macOS uses ipconfig; fall back
# to host.docker.internal (OrbStack / Docker Desktop both route it to the host).
if [[ -z "${LITELLM_HOST_IP:-}" ]]; then
  if hostname -I >/dev/null 2>&1; then
    LITELLM_HOST_IP="$(hostname -I | awk '{print $1}')"
  elif command -v ipconfig >/dev/null 2>&1; then
    LITELLM_HOST_IP="$(ipconfig getifaddr en0 2>/dev/null || ipconfig getifaddr en1 2>/dev/null || true)"
  fi
fi
LITELLM_HOST_IP="${LITELLM_HOST_IP:-host.docker.internal}"
[[ -n "$LITELLM_HOST_IP" ]] || { echo "ERROR: could not determine LiteLLM host IP; set LITELLM_HOST_IP explicitly" >&2; exit 1; }
LITELLM_PORT_RESOLVED="${LITELLM_PORT:-$(cfg runtime_info.input.litellm_proxy.port)}"
export EVAL_LITELLM_ANTHROPIC_BASE_URL="http://$LITELLM_HOST_IP:$LITELLM_PORT_RESOLVED"
export EVAL_LITELLM_OPENAI_BASE_URL="http://$LITELLM_HOST_IP:$LITELLM_PORT_RESOLVED/v1"
export EVAL_LITELLM_MASTER_KEY="$(cfg runtime_info.input.litellm_proxy.master_key)"
if [[ -n "$LITELLM_UV_RAW" ]]; then
  LITELLM_UV="$(abspath "$LITELLM_UV_RAW")"
  export EVAL_LITELLM_PYTHON="$LITELLM_UV/bin/python"
  export EVAL_LITELLM_BIN="$LITELLM_UV/bin/litellm"
else
  export EVAL_LITELLM_PYTHON="python"
  export EVAL_LITELLM_BIN="litellm"
fi
while IFS= read -r env_line; do
  [[ -n "$env_line" ]] && export "$env_line"
done < <(export_run_environment)

# Build RUN_COMMAND (the default Harbor command) for one repeat's job name.
# command_override, when configured, is used verbatim and wins over the default.
build_run_command() {
  local job_name="$1"
  # Reset from the configured override on every call: with no override the
  # default below is rebuilt per repeat so each Harbor run embeds its own
  # --job-name (a command frozen at repeat 1 would rerun the -r1 job for
  # repeats 2..k and leave their job dirs empty).
  RUN_COMMAND="$COMMAND_OVERRIDE"
  if [[ -n "$RUN_COMMAND" ]]; then
    return 0
  fi
  [[ -n "$EVAL_AGENT_IMPORT_PATH" ]] || { echo "ERROR: runtime_info.input.agent.import_path is empty and no default is defined for agent.name=$AGENT_NAME" >&2; exit 1; }
  EXTRA_ARGS=""
  if [[ -n "$N_TASKS" ]]; then
    EXTRA_ARGS=" --n-tasks $(printf '%q' "$N_TASKS")"
  fi
  # Never retry timed-out tasks — they'll just time out again and waste budget
  EXTRA_ARGS="$EXTRA_ARGS --retry-exclude AgentTimeoutError"
  # Add any extra exclude-task-name flags from HARBOR_EXCLUDE_TASKS (space-separated list)
  if [[ -n "${HARBOR_EXCLUDE_TASKS:-}" ]]; then
    for _excl_task in $HARBOR_EXCLUDE_TASKS; do
      EXTRA_ARGS="$EXTRA_ARGS --exclude-task-name $(printf '%q' "$_excl_task")"
    done
  fi
  EXTRA_ARGS="$EXTRA_ARGS${REPAIR_EXCLUDE_ARGS:+ $REPAIR_EXCLUDE_ARGS}"
  # no_hack: allow agent egress only to the LiteLLM host (task.toml allowlist is empty by default).
  if [[ "$NO_HACK" == "true" ]]; then
    AGENT_ALLOWED_LLM_HOST="${AGENT_ALLOWED_LLM_HOST:-$LITELLM_HOST_IP}"
    EXTRA_ARGS="$EXTRA_ARGS --agent-extra-allowed-host $(printf '%q' "$AGENT_ALLOWED_LLM_HOST")"
  fi
  AGENT_TIMEOUT_ARG=""
  if [[ -n "$AGENT_TIMEOUT_MULTIPLIER" ]]; then
    AGENT_TIMEOUT_ARG=" --agent-timeout-multiplier $(printf '%q' "$AGENT_TIMEOUT_MULTIPLIER")"
  fi
  # Optional scaffold knobs passed as agent environment (for Claude Code e.g.
  # CLAUDE_CODE_MAX_RETRIES, API_TIMEOUT_MS, CLAUDE_CODE_EFFORT_LEVEL).
  EXTRA_AGENT_ENV_ARGS=""
  while IFS= read -r agent_env_kv; do
    [[ -n "$agent_env_kv" ]] && EXTRA_AGENT_ENV_ARGS+=" --ae $(printf '%q' "$agent_env_kv")"
  done < <(export_run_environment runtime_info.input.agent.env)
  # Per-agent kwargs/env flags. MAX_TURNS is reused as max_iterations for openhands-sdk (same semantics).
  # openhands-sdk uses litellm internally and needs a provider-prefixed model name.
  case "$AGENT_NAME" in
    custom-openhands-sdk)
      HARBOR_MODEL_NAME="openai/$EVAL_AGENT_MODEL_NAME"
      ;;
    custom-opencode)
      HARBOR_MODEL_NAME="hosted_vllm/$EVAL_AGENT_MODEL_NAME"
      ;;
    *)
      HARBOR_MODEL_NAME="$EVAL_AGENT_MODEL_NAME"
      ;;
  esac
  case "$AGENT_NAME" in
    custom-claude-code)
      AGENT_FLAGS=" --ak max_turns=$(printf '%q' "$MAX_TURNS") --ak temperature=$(printf '%q' "$TEMPERATURE")"
      AGENT_FLAGS+=" --ae ANTHROPIC_BASE_URL=\$EVAL_LITELLM_ANTHROPIC_BASE_URL"
      AGENT_FLAGS+=" --ae ANTHROPIC_API_KEY=\$EVAL_LITELLM_MASTER_KEY"
      AGENT_FLAGS+=" --ae ANTHROPIC_MODEL=\$EVAL_AGENT_MODEL_NAME"
      AGENT_FLAGS+=" --ae CUSTOM_AGENT_RUNTIME_ROOT=\$EVAL_CUSTOM_AGENT_RUNTIME_ROOT"
      AGENT_FLAGS+=" --ae CUSTOM_AGENT_CLAUDE=\$EVAL_CUSTOM_AGENT_CLAUDE"
      AGENT_FLAGS+=" --ae CUSTOM_AGENT_RUNTIME_ENV_SCRIPT=\$EVAL_CUSTOM_AGENT_RUNTIME_ENV_SCRIPT"
      AGENT_FLAGS+=" --ae CLAUDE_CODE_ATTRIBUTION_HEADER=0"
      ;;
    custom-openhands-sdk)
      AGENT_FLAGS=" --ak max_iterations=$(printf '%q' "$MAX_TURNS") --ak temperature=$(printf '%q' "$TEMPERATURE")"
      AGENT_FLAGS+=" --ae LLM_BASE_URL=\$EVAL_LITELLM_OPENAI_BASE_URL"
      AGENT_FLAGS+=" --ae LLM_API_KEY=\$EVAL_LITELLM_MASTER_KEY"
      AGENT_FLAGS+=" --ae CUSTOM_AGENT_RUNTIME_ROOT=\$EVAL_CUSTOM_AGENT_RUNTIME_ROOT"
      AGENT_FLAGS+=" --ae CUSTOM_AGENT_PYTHON=\$EVAL_CUSTOM_AGENT_PYTHON"
      ;;
    custom-opencode)
      OPENCODE_DISABLE_STREAMING="${OPENCODE_DISABLE_STREAMING:-true}"
      OPENCODE_CONFIG_CONTENT="$($HARBOR_PYTHON -c 'import json, os
model_name = os.environ["EVAL_AGENT_MODEL_NAME"]
opencode_model = "hosted_vllm/" + model_name
disable_streaming = os.environ.get("OPENCODE_DISABLE_STREAMING", "true").lower() in {"1", "true", "yes", "on"}
options = {
    "baseURL": "{env:HOSTED_VLLM_BASE_URL}",
    "apiKey": "{env:HOSTED_VLLM_API_KEY}",
    "headers": {"x-harbor-temperature": "{env:OPENCODE_TEMPERATURE}"},
}
if disable_streaming:
    options["disableStreaming"] = True
print(json.dumps({
    "$schema": "https://opencode.ai/config.json",
    "model": opencode_model,
    "small_model": opencode_model,
    "enabled_providers": ["hosted_vllm"],
    "provider": {
        "hosted_vllm": {
            "npm": "@ai-sdk/openai-compatible",
            "name": "Hosted vLLM",
            "options": options,
            "models": {model_name: {"name": model_name}},
        },
    },
    "agent": {
        "title": {"model": opencode_model},
        "summary": {"model": opencode_model},
        "compaction": {"model": opencode_model},
    },
}, separators=(",", ":")))'
      )"
      AGENT_FLAGS=""
      AGENT_FLAGS+=" --ae HOSTED_VLLM_BASE_URL=\$EVAL_LITELLM_OPENAI_BASE_URL"
      AGENT_FLAGS+=" --ae HOSTED_VLLM_API_KEY=\$EVAL_LITELLM_MASTER_KEY"
      AGENT_FLAGS+=" --ae OPENCODE_TEMPERATURE=$TEMPERATURE"
      AGENT_FLAGS+=" --ae OPENCODE_CONFIG_CONTENT=$(printf '%q' "$OPENCODE_CONFIG_CONTENT")"
      AGENT_FLAGS+=" --ae CUSTOM_AGENT_RUNTIME_ROOT=\$EVAL_CUSTOM_AGENT_RUNTIME_ROOT"
      AGENT_FLAGS+=" --ae CUSTOM_AGENT_OPENCODE=\$EVAL_CUSTOM_AGENT_OPENCODE"
      AGENT_FLAGS+=" --ae CUSTOM_AGENT_RUNTIME_ENV_SCRIPT=\$EVAL_CUSTOM_AGENT_RUNTIME_ENV_SCRIPT"
      ;;
    host-python)
      AGENT_FLAGS=""
      ;;
    *)
      echo "ERROR: no default agent flags for agent.name=$AGENT_NAME (set command_override or extend start.sh)" >&2; exit 1 ;;
  esac
  # Keyword arguments for an agent brought in by its import path
  # (runtime_info.input.agent.kwargs), after the block's own flags for the agent.
  local agent_kwargs agent_kwarg
  if ! agent_kwargs="$(export_run_environment runtime_info.input.agent.kwargs)"; then
    echo "ERROR: runtime_info.input.agent.kwargs must be a mapping of argument names to values" >&2; exit 1
  fi
  while IFS= read -r agent_kwarg; do
    [[ -n "$agent_kwarg" ]] && AGENT_FLAGS+=" --ak $(printf '%q' "$agent_kwarg")"
  done <<< "$agent_kwargs"
  local mounts_arg=""
  if [[ "$AGENT_NAME" != "host-python" ]]; then
    mounts_arg=" --mounts-json \"\$($(printf '%q' "$HARBOR_PYTHON") - <<'PY'
import json
import os
host_path = os.environ.get('EVAL_RUNTIME_HOST_PATH', '')
if host_path:
    mounts = [{
        'type': 'bind',
        'source': host_path,
        'target': os.environ['EVAL_RUNTIME_ROOT'],
        'read_only': True,
    }]
else:
    mounts = [{
        'type': 'image',
        'source': os.environ['EVAL_RUNTIME_SOURCE_IMAGE'],
        'target': os.environ['EVAL_RUNTIME_ROOT'],
        'read_only': True,
        'image': {'subpath': os.environ['EVAL_RUNTIME_IMAGE_SUBPATH'].lstrip('/')},
    }]
print(json.dumps(mounts))
PY
)\""
  fi
  RUN_COMMAND="uv run harbor run --dataset $(printf '%q' "$HARBOR_DATASET_SPEC") --registry-path $(printf '%q' "$EVAL_HARBOR_REGISTRY_PATH") --jobs-dir $(printf '%q' "$HARBOR_JOBS_DIR") --agent-import-path $(printf '%q' "$EVAL_AGENT_IMPORT_PATH") --job-name $(printf '%q' "$job_name")${mounts_arg} --model $(printf '%q' "$HARBOR_MODEL_NAME") --n-concurrent $(printf '%q' "$N_CONCURRENT")${EXTRA_ARGS} --timeout-multiplier $(printf '%q' "$TIMEOUT_MULTIPLIER")${AGENT_TIMEOUT_ARG} --max-retries $(printf '%q' "$MAX_RETRIES") --ak version=$(printf '%q' "$AGENT_VERSION")${AGENT_FLAGS} ${EXTRA_AGENT_ENV_ARGS}"
}

LITELLM_TEMPLATE_RAW="$(cfg runtime_info.input.litellm_proxy.config_template)"
[[ -n "$LITELLM_TEMPLATE_RAW" ]] || { echo "ERROR: runtime_info.input.litellm_proxy.config_template is empty" >&2; exit 1; }
if [[ "$LITELLM_TEMPLATE_RAW" = /* ]]; then
  LITELLM_TEMPLATE_PATH="$LITELLM_TEMPLATE_RAW"
else
  LITELLM_TEMPLATE_PATH="$HARBOR_DIR/$LITELLM_TEMPLATE_RAW"
fi
[[ -f "$LITELLM_TEMPLATE_PATH" ]] || { echo "ERROR: LiteLLM config template not found: $LITELLM_TEMPLATE_RAW" >&2; exit 1; }
LITELLM_CONFIG_NAME="$(basename "$LITELLM_TEMPLATE_RAW")"
LITELLM_CONFIG_NAME="${LITELLM_CONFIG_NAME%.example.yaml}"
LITELLM_CONFIG_NAME="${LITELLM_CONFIG_NAME}_evaluator"
TRAJECTORY_LOGGER_SOURCE="$HARBOR_DIR/scripts/serve_llm/trajectory_logger.py"
[[ -f "$TRAJECTORY_LOGGER_SOURCE" ]] || { echo "ERROR: trajectory_logger.py not found in Harbor checkout" >&2; exit 1; }

# Set up one repeat's job dir, LiteLLM config, and exported job identity.
# Every repeat gets its own artifacts/litellm/<job>/ dir because the proxy's
# trajectory output root is fixed when the proxy process forks.
prepare_repeat() {
  local repeat_index="$1"
  local suffix
  suffix="$(repeat_job_suffix "$REPEATS" "$repeat_index")"
  REPEAT_JOB_NAME="${JOB_NAME}${suffix}"
  REPEAT_JOB_DIR_RAW="${JOB_DIR_RAW}${suffix}"
  REPEAT_JOB_DIR="$(abspath "$REPEAT_JOB_DIR_RAW")"
  # scripts/harbor_repair.sh sets EVAL_REPAIR_OF to re-run, as a job of their
  # own, the tasks a finished job could not measure.
  REPAIR_EXCLUDE_ARGS=""
  if [[ -n "${EVAL_REPAIR_OF:-}" ]]; then
    local main_dir main_name
    main_dir="$(abspath "$EVAL_REPAIR_OF")"
    main_name="$(basename "$main_dir")"
    main_name="${main_name%-rpr*}"
    [[ -d "$main_dir" && "$main_name" == "$JOB_NAME_PREFIX"-* ]] || {
      echo "ERROR: EVAL_REPAIR_OF=$EVAL_REPAIR_OF is not a job of this profile (prefix $JOB_NAME_PREFIX)" >&2; return 1; }
    local repair_pass
    repair_pass=$(( $(find "$HARBOR_JOBS_DIR" -maxdepth 1 -name "${main_name}-rpr*" | wc -l | tr -d ' ') + 1 ))
    REPEAT_JOB_NAME="${main_name}-rpr${repair_pass}"
    REPEAT_JOB_DIR_RAW="${HARBOR_JOBS_DIR_RAW%/}/${REPEAT_JOB_NAME}"
    REPEAT_JOB_DIR="$(abspath "$REPEAT_JOB_DIR_RAW")"
    REPAIR_EXCLUDE_ARGS="$(python3 "$BLOCK_DIR/../../scripts/harbor_trial_status.py" --job-dir "$main_dir" ${EVAL_REPAIR_PLATFORM:+--build-failures-only} | sed -n 's/^EXCLUDE_ARGS=//p')" || return 1
    echo "repair job for $main_name: re-running what it could not measure; excluding $(wc -w <<<"$REPAIR_EXCLUDE_ARGS" | tr -d ' ') task argument(s)" >&2
  fi
  export EVAL_JOB_NAME="$REPEAT_JOB_NAME"
  export EVAL_JOB_DIR="$REPEAT_JOB_DIR"
  export EVAL_TRAJECTORY_FILE_PATTERN="$REPEAT_JOB_DIR/<task-id>/agent/litellm-trajectory.jsonl"

  mkdir -p "$HARBOR_JOBS_DIR" "$REPEAT_JOB_DIR" || { echo "ERROR: cannot create job dir $REPEAT_JOB_DIR_RAW" >&2; return 1; }
  python3 "$BLOCK_DIR/../../scripts/redact_archive_config.py" "$CONFIG" "$REPEAT_JOB_DIR/config.yaml" || return 1

  # RSI loop contract 8: pin the trainer round receipt (train.sh writes it
  # next to the checkpoint) into this job dir so build_weakness_report.py's
  # load_checkpoint_ref can key the measurement row to checkpoint_sha.
  local trainer_ckpt receipt_src
  trainer_ckpt="$(cfg runtime_info.input.local_model_serving.from_trainer_checkpoint)"
  if [[ -n "$trainer_ckpt" ]]; then
    receipt_src="$(dirname "$(abspath "$trainer_ckpt")")/round_receipt.json"
    if [[ -f "$receipt_src" ]]; then
      cp "$receipt_src" "$REPEAT_JOB_DIR/round_receipt.json" || return 1
    else
      echo "WARNING: no round_receipt.json next to from_trainer_checkpoint ($trainer_ckpt); checkpoint identity will degrade to 'unknown' in the weakness report." >&2
    fi
  fi

  LITELLM_ARTIFACT_DIR="$BLOCK_DIR/artifacts/litellm/$REPEAT_JOB_NAME"
  LITELLM_CONFIG_PATH="$LITELLM_ARTIFACT_DIR/${LITELLM_CONFIG_NAME}.yaml"
  mkdir -p "$LITELLM_ARTIFACT_DIR" || return 1
  cp "$TRAJECTORY_LOGGER_SOURCE" "$LITELLM_ARTIFACT_DIR/trajectory_logger.py" || return 1
  PROXY_GUARD_ENABLED="$(cfg runtime_info.input.litellm_proxy.guard.enabled)"
  if [[ "$PROXY_GUARD_ENABLED" != "false" ]]; then
    # LiteLLM imports config callbacks from the config file's directory.
    cp "$BLOCK_DIR/../../scripts/legoflow_proxy_guard.py" "$LITELLM_ARTIFACT_DIR/legoflow_proxy_guard.py" || return 1
  fi
  write_litellm_config "$LITELLM_CONFIG_PATH" "$LITELLM_TEMPLATE_PATH" || return 1
  export EVAL_LITELLM_CONFIG="$LITELLM_CONFIG_PATH"

  build_run_command "$REPEAT_JOB_NAME"
}

cleanup_litellm() {
  if [[ -n "${LITELLM_PID:-}" ]] && kill -0 "$LITELLM_PID" >/dev/null 2>&1; then
    kill -- "-$LITELLM_PID" >/dev/null 2>&1 || kill "$LITELLM_PID" >/dev/null 2>&1 || true
    wait "$LITELLM_PID" >/dev/null 2>&1 || true
  fi
}

# Is anything already listening on the proxy port? Uses the plain python3 from
# PATH on purpose: $EVAL_LITELLM_PYTHON is the stubbed proxy-readiness probe in
# test harnesses, and the pre-start check must never be stubbed away.
proxy_port_held() {
  python3 - "$LITELLM_PORT_RESOLVED" <<'PY' >/dev/null 2>&1
import socket
import sys

with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
    s.settimeout(1.0)
    sys.exit(0 if s.connect_ex(("127.0.0.1", int(sys.argv[1]))) == 0 else 1)
PY
}

# A stale listener on the proxy port is never a usable proxy: wait_for_proxy
# probes TCP first, so it would false-positive on the old listener while the
# fresh proxy dies on bind — and Harbor would route (and trajectory-log, via
# the fork-time-fixed root) through the WRONG repeat's proxy. After cleanup,
# sweep only our own leaked litellm listeners and refuse anything else.
ensure_proxy_port_free() {
  proxy_port_held || return 0
  local pids=() pid cmd _
  if command -v lsof >/dev/null 2>&1; then
    pids=($(lsof -t -iTCP:"$LITELLM_PORT_RESOLVED" -sTCP:LISTEN 2>/dev/null || true))
  fi
  if [[ ${#pids[@]} -eq 0 ]]; then
    echo "ERROR: proxy port $LITELLM_PORT_RESOLVED is already held and lsof cannot identify the holder; free the port and retry." | tee -a "$LOG_FILE" >&2
    return 1
  fi
  for pid in "${pids[@]}"; do
    cmd="$(ps -p "$pid" -o command= 2>/dev/null || true)"
    if [[ "$cmd" != *litellm* && "$cmd" != *serve_litellm* ]]; then
      echo "ERROR: proxy port $LITELLM_PORT_RESOLVED is held by a non-litellm process (pid $pid: ${cmd:0:80}); refusing to start." | tee -a "$LOG_FILE" >&2
      return 1
    fi
  done
  echo "WARNING: sweeping stale litellm listener(s) ${pids[*]} off port $LITELLM_PORT_RESOLVED" | tee -a "$LOG_FILE" >&2
  kill "${pids[@]}" 2>/dev/null || true
  for _ in {1..10}; do proxy_port_held || return 0; sleep 1; done
  kill -9 "${pids[@]}" 2>/dev/null || true
  for _ in {1..5}; do proxy_port_held || return 0; sleep 1; done
  echo "ERROR: proxy port $LITELLM_PORT_RESOLVED is still held after sweeping." | tee -a "$LOG_FILE" >&2
  return 1
}

start_litellm_proxy() {
  echo "=== starting LiteLLM proxy ===" | tee -a "$LOG_FILE"
  # Default to a single proxy worker. The eval proxy is pure async I/O in front of
  # one upstream backend, so 1 worker comfortably serves n_concurrent tasks. More
  # importantly, multi-worker boot crash-loops on slow/network filesystems: each
  # worker re-imports LiteLLM slowly on a cold networked filesystem, which exceeds uvicorn's
  # multiprocess boot tolerance and every child dies ("Child process [...] died"),
  # so the port never serves. Override with LITELLM_NUM_WORKERS=N if needed.
  export LITELLM_NUM_WORKERS="${LITELLM_NUM_WORKERS:-1}"
  # Detach the proxy into its own session so cleanup's negative-PID kill
  # reaches the whole tree. Linux eval nodes have setsid; macOS ships none, so
  # emulate it with python's os.setsid() (tracer's start.sh does the same). A
  # plain background child would share the script's process group: the group
  # kill would miss it, the wrapper-only SIGTERM would orphan the litellm tree,
  # and it would leak past the run holding the port.
  DETACH=(setsid)
  if ! command -v setsid >/dev/null 2>&1; then
    DETACH=(python3 -c 'import os,sys;os.setsid();os.execvp(sys.argv[1],sys.argv[1:])')
  fi
  ${DETACH[@]+"${DETACH[@]}"} bash -c '
    cd "$1"
    PATH="$(dirname "$EVAL_LITELLM_BIN"):$PATH" \
      LITELLM_CONFIG="$2" \
      LITELLM_LOG_FOLDER="$3/logs" \
      LEGOFLOW_PROXY_GUARD_LOG="$3/logs/proxy_guard.jsonl" \
      LEGOFLOW_PROXY_GUARD_THINKING="$7" \
      LITELLM_PORT="$4" \
      API_KEY="$5" \
      LITELLM_NUM_WORKERS="$6" \
      bash scripts/serve_llm/serve_litellm.sh
  ' bash "$HARBOR_DIR" "$LITELLM_CONFIG_PATH" "$LITELLM_ARTIFACT_DIR" "$LITELLM_PORT_RESOLVED" "$EVAL_LITELLM_MASTER_KEY" "$LITELLM_NUM_WORKERS" "$(cfg runtime_info.input.litellm_proxy.guard.repair_thinking)" >>"$LOG_FILE" 2>&1 &
  LITELLM_PID="$!"
}

# The LiteLLM proxy must be listening before Harbor launches, otherwise the
# first task's LLM call hits a dead port. Importing litellm can take ~30-60s on
# cold/network filesystems, so wait generously (and fail loudly if the proxy
# never binds — never fall through to Harbor against a dead proxy).
wait_for_proxy() {
  local PROXY_READY=0
  local _
  for _ in {1..120}; do
    if "$EVAL_LITELLM_PYTHON" - "$EVAL_LITELLM_ANTHROPIC_BASE_URL" <<'PY' >/dev/null 2>&1
import socket
import sys
from urllib.parse import urlparse

u = urlparse(sys.argv[1])
host = u.hostname or "127.0.0.1"
port = u.port or (443 if u.scheme == "https" else 80)
with socket.create_connection((host, port), timeout=2):
    pass
PY
    then
      PROXY_READY=1
      break
    fi
    if ! kill -0 "$LITELLM_PID" >/dev/null 2>&1; then
      echo "ERROR: LiteLLM proxy exited before Harbor job started" | tee -a "$LOG_FILE"
      echo "       See proxy log under: $LITELLM_ARTIFACT_DIR/logs" | tee -a "$LOG_FILE"
      exit 1
    fi
    sleep 1
  done
  if [[ "$PROXY_READY" != "1" ]]; then
    echo "ERROR: LiteLLM proxy did not start listening on $EVAL_LITELLM_ANTHROPIC_BASE_URL in time" | tee -a "$LOG_FILE"
    echo "       See proxy log under: $LITELLM_ARTIFACT_DIR/logs" | tee -a "$LOG_FILE"
    exit 1
  fi
  echo "LiteLLM proxy is listening on $EVAL_LITELLM_ANTHROPIC_BASE_URL" | tee -a "$LOG_FILE"
}

# Join the repeat job dirs into the RSI-loop weakness report
# (legoflow.weakness.v1). Best-effort by design — a
# failed build must never fail the eval run (same policy as analyze_job.sh).
build_weakness_report() {
  WEAKNESS_REPORT_ATTEMPTED=1
  local builder="$BLOCK_DIR/scripts/build_weakness_report.py"
  local out_dir="$EVAL_ARTIFACTS_DIR/weakness"
  local audit_slice="$EVAL_ARTIFACTS_DIR/reserve/audit_slice.txt"
  if [[ ! -f "$builder" ]]; then
    echo "WARNING: $builder not found; skipping weakness report. Eval results are unaffected." | tee -a "$LOG_FILE"
    return 0
  fi
  if [[ $# -lt 1 ]]; then
    echo "WARNING: no completed repeat job dirs; skipping weakness report." | tee -a "$LOG_FILE"
    return 0
  fi
  if [[ ! -f "$audit_slice" ]]; then
    echo "WARNING: audit slice absent at $audit_slice — report built without audit exclusions." | tee -a "$LOG_FILE"
  fi
  mkdir -p "$out_dir" "$out_dir/history" "$EVAL_ARTIFACTS_DIR/loop" || {
    echo "WARNING: cannot create $out_dir / $EVAL_ARTIFACTS_DIR/loop; skipping weakness report." | tee -a "$LOG_FILE"
    return 0
  }
  # Contract 8: prepare_repeat pins the trainer round receipt into each job
  # dir; hand the copy to the builder so the row is keyed to checkpoint_sha
  # even when only some job dirs carry it. Absent receipt keeps the builder's
  # own per-job fallback probes (and its 'unknown' warning).
  local receipt_flag=()
  if [[ -f "$1/round_receipt.json" ]]; then
    receipt_flag=(--receipt "$1/round_receipt.json")
  fi
  # Provenance for which directives the measured checkpoint acted under: the
  # skill/runbook exports PREV_DIRECTIVES pointing at the curator's newest
  # directives yaml (hypothesis_ledger.directives_file). Unset -> the ledger
  # row records directives_sha256: null.
  local prev_directives_flag=()
  if [[ -n "${PREV_DIRECTIVES:-}" ]]; then
    if [[ -f "$PREV_DIRECTIVES" ]]; then
      prev_directives_flag=(--prev-directives "$PREV_DIRECTIVES")
    else
      echo "WARNING: PREV_DIRECTIVES=$PREV_DIRECTIVES not found; ledger row will record directives_sha256: null." | tee -a "$LOG_FILE"
    fi
  fi
  echo "=== building weakness report from $# repeat job dir(s) ===" | tee -a "$LOG_FILE"
  local build_rc=0
  if ! python3 "$builder" \
      --jobs "$@" \
      --dataset "$SOURCE_DATASET_NAME" \
      --audit-slice "$audit_slice" \
      --out "$out_dir/weakness_report.json" \
      --history-dir "$out_dir/history" \
      --response-matrix "$EVAL_ARTIFACTS_DIR/response_matrix.jsonl" \
      --ledger "$EVAL_ARTIFACTS_DIR/loop/ledger.yaml" \
      ${receipt_flag[@]+"${receipt_flag[@]}"} \
      ${prev_directives_flag[@]+"${prev_directives_flag[@]}"} 2>&1 | tee -a "$LOG_FILE"; then
    build_rc="${PIPESTATUS[0]}"
  fi
  if [[ "$build_rc" -eq 0 ]]; then
    echo "weakness report: $out_dir/weakness_report.json" | tee -a "$LOG_FILE"
  elif [[ "$build_rc" -eq 3 ]]; then
    # Exit 3 is exclusively the signal-firewall refusal (guard_payloads aborts
    # BEFORE any write), so the live --out copy still holds the PREVIOUS round
    # and would keep feeding curator's directives_path as if current. Quarantine
    # the stale copy and stamp a marker: the next apply_targeting then dies
    # 'weakness report not found' (fail-closed) instead of silently consuming
    # round N-1's data. The run itself stays non-fatal by policy — the salvage
    # path calls this function under `|| true`.
    echo "ERROR: signal firewall refused the weakness-report payloads (builder exit 3)." | tee -a "$LOG_FILE" >&2
    if [[ -f "$out_dir/weakness_report.json" ]]; then
      mv -f "$out_dir/weakness_report.json" "$out_dir/weakness_report.refused.json"
      echo "ERROR: stale live report quarantined to $out_dir/weakness_report.refused.json — no live report is served until the payload/policy conflict is fixed and the builder re-run." | tee -a "$LOG_FILE" >&2
    fi
    printf '{"refused_at": "%s", "builder_exit": 3, "reason": "signal_firewall"}\n' \
      "$(date -u +%Y-%m-%dT%H:%M:%SZ)" > "$out_dir/weakness_refused.json"
  else
    echo "WARNING: weakness report build failed (builder exit $build_rc); eval results are unaffected. See log above." | tee -a "$LOG_FILE"
  fi
  return 0
}

# EXIT-trap salvage: when the script dies
# mid-round, still try to report from whatever complete repeat job dirs exist.
# Guarded end-to-end so it can never mask the original exit code.
weakness_report_salvage() {
  if [[ "${WEAKNESS_REPORT_ATTEMPTED:-0}" == "1" ]]; then
    return 0
  fi
  if [[ "${REPEATS:-1}" -le 1 ]]; then
    return 0
  fi
  local completed="${#REPEAT_JOB_DIRS[@]}"
  if [[ "$completed" -lt 1 ]]; then
    echo "WARNING: exit before any repeat completed; no weakness report salvaged." >&2
    return 0
  fi
  echo "WARNING: exit mid-round — building weakness report best-effort from $completed completed repeat job dir(s)." >&2
  build_weakness_report ${REPEAT_JOB_DIRS[@]+"${REPEAT_JOB_DIRS[@]}"} || true
  return 0
}

# One full Harbor pass: fresh LiteLLM proxy lifecycle (stop any previous proxy,
# start a new one on the same port), the Harbor run, and the post-eval job
# analysis. Returns the run's exit code; a repeat whose run+analysis section
# finished is recorded in REPEAT_JOB_DIRS even if Harbor itself failed (its
# partial per-trial results are still report input).
run_single_repeat() {
  local repeat_index="$1"
  prepare_repeat "$repeat_index" || return 1

  if [[ "$REPEATS" -gt 1 ]]; then
    echo "=== repeat ${repeat_index}/${REPEATS}: job ${REPEAT_JOB_NAME} ===" | tee -a "$LOG_FILE"
  fi

  # Fresh proxy lifecycle per repeat: stop any previous proxy, make sure the
  # port is actually free, then start a new one on the same port (the proxy's
  # trajectory root is fixed at fork time, so a proxy from an earlier repeat
  # must never be reused).
  cleanup_litellm || true
  ensure_proxy_port_free || return 1
  start_litellm_proxy
  wait_for_proxy

  echo "=== evaluator start ===" | tee -a "$LOG_FILE"
  echo "Harbor dir: $HARBOR_PATH_RAW" | tee -a "$LOG_FILE"
  echo "Producer:   $PRODUCER_BLOCK" | tee -a "$LOG_FILE"
  echo "Format:     $OUTPUT_FORMAT" | tee -a "$LOG_FILE"
  echo "Dataset:    $HARBOR_DATASET_SPEC" | tee -a "$LOG_FILE"
  echo "Registry:   $REGISTRY_RAW" | tee -a "$LOG_FILE"
  echo "Jobs dir:   $HARBOR_JOBS_DIR_RAW" | tee -a "$LOG_FILE"
  echo "Job prefix: $JOB_NAME_PREFIX" | tee -a "$LOG_FILE"
  echo "Job dir:    $REPEAT_JOB_DIR_RAW" | tee -a "$LOG_FILE"
  echo "Traj files: $EVAL_TRAJECTORY_FILE_PATTERN" | tee -a "$LOG_FILE"
  echo "Config:     $REPEAT_JOB_DIR_RAW/config.yaml" | tee -a "$LOG_FILE"
  echo "Command:    $RUN_COMMAND" | tee -a "$LOG_FILE"
  echo "" | tee -a "$LOG_FILE"

  if [[ "$DATASET_NAME" == terminal-curator ]]; then
    # run_single_repeat is invoked as `... || REPEAT_RC=$?`, which suspends
    # errexit for the whole function body — guard explicitly (master aborted
    # here under set -e) so a failed publication freeze still stops the run
    # with publication.py's own exit code.
    python3 "$BLOCK_DIR/../terminal-curator/scripts/publication.py" --registry "$REGISTRY_ABS" || return $?
  fi

  # Stall watchdog (harbor_job.stall_timeout_minutes): an agent with no LLM call
  # and no command running for that long is waiting on a connection that will
  # never answer; ending it lets Harbor's own retry rerun the trial.
  # (Plain assignments, not `local`: this launch section is also executed on its
  # own by tests/test_evaluator_terminal_registry.py.)
  stall_watchdog_pid=""
  stall_minutes="$(cfg runtime_info.input.harbor_job.stall_timeout_minutes 2>/dev/null || true)"
  if [[ "$stall_minutes" =~ ^[1-9][0-9]*$ ]]; then
    bash "$BLOCK_DIR/../../scripts/harbor_stall_watchdog.sh" "$BLOCK_DIR" --job "$REPEAT_JOB_DIR" --idle-minutes "$stall_minutes" &
    stall_watchdog_pid=$!
  fi
  set +e
  (cd "$HARBOR_DIR" && bash -c "$RUN_COMMAND") 2>&1 | tee -a "$LOG_FILE"
  PIPE_STATUS=("${PIPESTATUS[@]}")
  set -e
  HARBOR_RC="${PIPE_STATUS[0]:-1}"
  TEE_RC="${PIPE_STATUS[1]:-1}"
  RUN_RC="$HARBOR_RC"
  [[ "$RUN_RC" == "0" && "$TEE_RC" != "0" ]] && RUN_RC="$TEE_RC"

  echo "" | tee -a "$LOG_FILE"
  if [[ "$RUN_RC" == "0" ]]; then
    echo "evaluator complete. Expected job dir: $REPEAT_JOB_DIR_RAW" | tee -a "$LOG_FILE"
  else
    echo "WARNING: Harbor command exited with rc=$HARBOR_RC (tee rc=$TEE_RC); analyzing any partial results before exit." | tee -a "$LOG_FILE"
  fi
  echo "Expected trajectory files: $EVAL_TRAJECTORY_FILE_PATTERN" | tee -a "$LOG_FILE"
  [[ -z "$stall_watchdog_pid" ]] || kill "$stall_watchdog_pid" 2>/dev/null || true

  # Post-hoc job analysis: write attribution/scoring into <job_dir>/analysis/ so the
  # dashboard can render it. Opt-out via runtime_info.input.job_analysis.enabled: false.
  # Non-fatal by design — a failed analysis must never fail a completed eval run.
  JOB_ANALYSIS_ENABLED="$(cfg runtime_info.input.job_analysis.enabled)" || return $?
  if [[ "$JOB_ANALYSIS_ENABLED" == "false" ]]; then
    echo "" | tee -a "$LOG_FILE"
    echo "job analysis disabled (runtime_info.input.job_analysis.enabled: false); skipping" | tee -a "$LOG_FILE"
  elif [[ "$RUN_RC" != "0" ]] \
      && [[ -z "$(find "$REPEAT_JOB_DIR" -mindepth 2 -maxdepth 2 -type f -name result.json -print -quit 2>/dev/null)" ]]; then
    echo "" | tee -a "$LOG_FILE"
    echo "job analysis skipped: Harbor failed before any per-trial result was written" | tee -a "$LOG_FILE"
  else
    echo "" | tee -a "$LOG_FILE"
    echo "=== running post-eval job analysis ===" | tee -a "$LOG_FILE"
    # Partial-result analysis must not turn a failed Harbor run into an expensive
    # full dataset download/tagging job. It may reuse existing gold only.
    [[ "$RUN_RC" == "0" ]] || export JOB_ANALYSIS_PREPARE_DATASET=0
    bash "$BLOCK_DIR/scripts/analyze_job.sh" "$REPEAT_JOB_DIR" 2>&1 | tee -a "$LOG_FILE" || \
      echo "WARNING: job analysis failed; eval results are unaffected. See log above." | tee -a "$LOG_FILE"
  fi

  # A repeat that wrote no per-trial result.json contributes nothing usable to
  # the report and must not be joined (a fabricated 0.0 rate would poison the
  # noise floor — build_weakness_report.py excludes no-data repeats too).
  # k=1 keeps the pre-loop single-pass output exactly, so the repeat framing
  # and join bookkeeping are k>1-only; REPEAT_JOB_DIRS is never read at k=1.
  if [[ "$REPEATS" -gt 1 ]]; then
    if [[ -n "$(find "$REPEAT_JOB_DIR" -mindepth 2 -maxdepth 2 -type f -name result.json -print -quit 2>/dev/null)" ]]; then
      REPEAT_JOB_DIRS+=("$REPEAT_JOB_DIR")
    else
      echo "WARNING: repeat ${repeat_index}/${REPEATS} wrote no per-trial result.json; excluded from the weakness report" | tee -a "$LOG_FILE"
    fi
  fi
  # Repair pass (harbor_job.repair_passes): tasks whose every trial died of
  # infrastructure get one more run, in a job of their own. Never from inside a
  # repair job — the driver owns the passes.
  # With harbor_job.repair_platform the pass runs under that platform and re-runs only the tasks whose environment never came up.
  local repair_passes repair_platform
  repair_passes="$(cfg runtime_info.input.harbor_job.repair_passes)"
  repair_platform="$(cfg runtime_info.input.harbor_job.repair_platform)"
  if [[ "$repair_passes" =~ ^[1-9][0-9]*$ && -z "${EVAL_REPAIR_OF:-}" ]]; then
    if ! bash "$BLOCK_DIR/../../scripts/harbor_repair.sh" "$BLOCK_DIR" --job "$REPEAT_JOB_DIR" --passes "$repair_passes" ${repair_platform:+--platform "$repair_platform"} 2>&1 | tee -a "$LOG_FILE"; then
      echo "WARNING: repair pass failed; the main job's results are unaffected." | tee -a "$LOG_FILE"
    fi
    local _repair_dir
    for _repair_dir in "$REPEAT_JOB_DIR"-rpr*; do
      [[ -f "$_repair_dir/result.json" ]] && REPEAT_JOB_DIRS+=("$_repair_dir")
    done
  fi
  cleanup_litellm || true
  return "$RUN_RC"
}

if [[ "$PRINT_COMMAND_ONLY" == "1" ]]; then
  prepare_repeat 1
  echo "=== evaluator generated command ==="
  echo "LiteLLM config: $LITELLM_CONFIG_PATH"
  echo "$RUN_COMMAND"
  exit 0
fi

_archive_run_on_exit() {
    local rc=$?
    cleanup_litellm || true
    weakness_report_salvage || true
    bash "$BLOCK_DIR/scripts/archive_run.sh" "$rc" "$RUN_STARTED_AT" || true
    exit $rc
}
trap _archive_run_on_exit EXIT

REPEAT_INDEX=1
while [[ "$REPEAT_INDEX" -le "$REPEATS" ]]; do
  REPEAT_RC=0
  run_single_repeat "$REPEAT_INDEX" || REPEAT_RC=$?
  if [[ "$REPEAT_RC" -ne 0 ]]; then
    # For k=1 the Harbor-failure warning above already covers this; the extra
    # repeat framing is only meaningful (and only printed) for k>1.
    if [[ "$REPEATS" -gt 1 ]]; then
      echo "" | tee -a "$LOG_FILE"
      echo "WARNING: repeat ${REPEAT_INDEX}/${REPEATS} exited rc=${REPEAT_RC}; stopping after ${#REPEAT_JOB_DIRS[@]} completed repeat(s)." | tee -a "$LOG_FILE"
    fi
    exit "$REPEAT_RC"
  fi
  REPEAT_INDEX=$((REPEAT_INDEX + 1))
done

# All k repeats completed — join them into the weakness report. k=1 keeps the
# pre-loop single-pass behavior (no report, no extra artifacts).
if [[ "$REPEATS" -gt 1 ]]; then
  echo "" | tee -a "$LOG_FILE"
  build_weakness_report ${REPEAT_JOB_DIRS[@]+"${REPEAT_JOB_DIRS[@]}"}
fi
