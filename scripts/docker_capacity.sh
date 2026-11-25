#!/usr/bin/env bash
# Print how many Harbor trials may start right now on this Docker daemon.
# Prints nothing when the limit cannot be determined (caller keeps its own).
#
# Every trial brings up one compose network, and a daemon can only allocate as
# many networks as it has address pools. Once they run out, every later
# environment fails at start with "all predefined address pools have been
# fully subnetted" — which reads as a broken task pool rather than a host limit.
#
#   bash scripts/docker_capacity.sh           # capacity only
#   bash scripts/docker_capacity.sh --prune   # first drop leaked trial networks
#
# A leaked network is a trial network (Harbor names them <task>__<hash>_default)
# with no containers attached that is at least 10 minutes old — older than any
# gap Harbor leaves between creating a network and starting its containers.
set -euo pipefail

command -v docker >/dev/null 2>&1 || exit 0
docker info >/dev/null 2>&1 || exit 0

if [[ "${1:-}" == "--prune" ]]; then
  now="$(date +%s)"
  while IFS= read -r network; do
    [[ -n "$network" ]] || continue
    attached="$(docker network inspect "$network" --format '{{len .Containers}}' 2>/dev/null || echo 1)"
    created="$(docker network inspect "$network" --format '{{.Created}}' 2>/dev/null || true)"
    # .Created is RFC3339 on Docker Engine and local time with a numeric
    # offset on OrbStack; an unparseable stamp is never treated as old.
    stale="$(python3 - "$created" "$now" <<'PY'
import calendar, re, sys

match = re.match(r"(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2}):(\d{2})(?:\.\d+)?(?:\s*(?:Z|([+-])(\d{2}):?(\d{2})))?", sys.argv[1])
if not match:
    print("no")
else:
    year, month, day, hour, minute, second, sign, off_h, off_m = match.groups()
    epoch = calendar.timegm((int(year), int(month), int(day), int(hour), int(minute), int(second), 0, 0, 0))
    if off_h is not None:
        offset = int(off_h) * 3600 + int(off_m) * 60
        epoch += -offset if sign == "-" else offset
    print("yes" if int(sys.argv[2]) - epoch >= 600 else "no")
PY
)"
    if [[ "$attached" == "0" && "$stale" == "yes" ]]; then
      docker network rm "$network" >/dev/null 2>&1 || true
    fi
  done < <(docker network ls --format '{{.Name}}' 2>/dev/null | grep -E '__[a-z0-9]{7}_default$' || true)
fi

pools="$(docker info --format '{{len .DefaultAddressPools}}' 2>/dev/null || true)"
[[ "$pools" =~ ^[1-9][0-9]*$ ]] || exit 0
used="$(docker network ls -q 2>/dev/null | wc -l | tr -d ' ')"
# Two pools stay free for sidecars started while the job is running.
echo $((pools - used - 2))
