#!/usr/bin/env bash
# Per-flow deploy using POST /v1/mgmt/flow (SetFlow).
#
# SetFlow imports ONE flow and rebinds its connector and role references onto the
# target project's entities BY NAME (old ID -> name via the flow's `references`
# -> the target's ID for that name), the same mapping a snapshot import does.
# Nothing else in the target is touched, and each request carries only one flow,
# so the 4 MiB snapshot request limit no longer applies to the whole project.
#
# SetFlow does NOT fail on a broken reference: an unmatched connector keeps the
# source ID (dangling), an unmatched role is silently removed, and a missing
# subflow is accepted. So this script runs its own pre-flight check against the
# target and refuses to import anything if a reference can't be resolved.
#
# Usage:
#   scripts/deploy-flows.sh <target_project_id> <flows_dir> [flow_id ...]
#   (no flow ids = every flow folder under <flows_dir>)
#
# Env:
#   DESCOPE_MANAGEMENT_KEY  required
#   DESCOPE_BASE_URL        default https://api.descope.com
#   DRY_RUN=true            run the pre-flight only, import nothing
#   GITHUB_STEP_SUMMARY     if set, a markdown report is appended to it
set -euo pipefail

PROJECT_ID="${1:?target project id required}"
FLOWS_DIR="${2:?flows dir required}"
shift 2
BASE_URL="${DESCOPE_BASE_URL:-https://api.descope.com}"
: "${DESCOPE_MANAGEMENT_KEY:?DESCOPE_MANAGEMENT_KEY required}"
DRY_RUN="${DRY_RUN:-false}"
MAX_BYTES=4194304
SUMMARY="${GITHUB_STEP_SUMMARY:-/dev/null}"

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

api() { # api METHOD PATH [BODY_FILE]
  local method="$1" path="$2" body="${3:-}"
  local args=(-sS -X "$method" -w '\n%{http_code}'
    -H "Authorization: Bearer ${PROJECT_ID}:${DESCOPE_MANAGEMENT_KEY}"
    -H 'Content-Type: application/json')
  [ -n "$body" ] && args+=(--data-binary "@$body")
  curl "${args[@]}" "${BASE_URL}${path}"
}
ok_or_die() { # reads "body\ncode" from stdin, prints body, dies on non-2xx
  local out code
  out="$(cat)"; code="${out##*$'\n'}"; out="${out%$'\n'*}"
  if [[ "$code" != 2* ]]; then echo "::error::HTTP $code: $out" >&2; return 1; fi
  printf '%s' "$out"
}

# --- which flows ---------------------------------------------------------------
if [ "$#" -gt 0 ]; then
  IDS=("$@")
else
  IDS=()
  for d in "$FLOWS_DIR"/*/; do IDS+=("$(basename "$d")"); done
fi
[ "${#IDS[@]}" -gt 0 ] || { echo "No flows to deploy"; exit 0; }
printf '%s\n' "${IDS[@]}" > "$WORK/deploying.txt"

# --- convert snapshot folders -> single ExportedFlow JSON -----------------------
# `descope flow convert` puts `references` at the TOP LEVEL, which is where
# SetFlow reads it. (Left inside metadata, SetFlow does no remapping at all.)
for id in "${IDS[@]}"; do
  src="$FLOWS_DIR/$id"
  if [ -d "$src" ]; then
    descope flow convert "$src" "$WORK/$id.raw.json" >/dev/null
  elif [ -f "$src.json" ]; then
    cp "$src.json" "$WORK/$id.raw.json"
  else
    echo "::error::Flow '$id' not found under $FLOWS_DIR"; exit 1
  fi
  jq --arg id "$id" '.flowId = $id' "$WORK/$id.raw.json" > "$WORK/$id.json"
done

# --- target inventory ----------------------------------------------------------
api GET /v1/mgmt/connector/all | ok_or_die | jq -r '[.connectors[]?.name] | .[]' | sort -u > "$WORK/t_connectors.txt"
api GET /v1/mgmt/role/all      | ok_or_die | jq -r '[.roles[]? | select((.tenantId // "") == "") | .name] | .[]' | sort -u > "$WORK/t_roles.txt"
echo '{}' > "$WORK/empty.json"
api POST /v1/mgmt/flow/list "$WORK/empty.json" | ok_or_die | jq -r '[.flows[]?.id] | .[]' | sort -u > "$WORK/t_flows.txt"
sort -u "$WORK/t_flows.txt" "$WORK/deploying.txt" > "$WORK/known_flows.txt"

# --- pre-flight ----------------------------------------------------------------
PROBLEMS="$WORK/problems.txt"; : > "$PROBLEMS"
for id in "${IDS[@]}"; do
  f="$WORK/$id.json"
  size=$(wc -c < "$f" | tr -d ' ')
  [ "$size" -lt "$MAX_BYTES" ] || echo "$id: payload is $size bytes (limit $MAX_BYTES)" >> "$PROBLEMS"
  jq -r '(.references.connectors // {}) | keys[]' "$f" | while read -r n; do
    grep -qxF "$n" "$WORK/t_connectors.txt" || echo "$id: connector \"$n\" does not exist in target" >> "$PROBLEMS"
  done
  jq -r '(.references.roles // {}) | keys[]' "$f" | while read -r n; do
    grep -qxF "$n" "$WORK/t_roles.txt" || echo "$id: role \"$n\" does not exist in target" >> "$PROBLEMS"
  done
  jq -r '[.contents.tasks[]? | select(.type == "flow") | .arguments.flowId.value // empty] | unique[]' "$f" | while read -r sub; do
    grep -qxF "$sub" "$WORK/known_flows.txt" || echo "$id: subflow \"$sub\" is neither in target nor in this deploy" >> "$PROBLEMS"
  done
  # A connector task whose ID isn't listed in references can't be remapped at all.
  jq -r '(.references.connectors // {} | [.[]]) as $refd
         | [.contents.tasks[]? | select(.action == "connector") | .arguments.connectorId.value // empty
            | select(. as $c | $refd | index($c) | not)] | unique[]' "$f" | while read -r cid; do
    echo "$id: connector task uses $cid, which is missing from the flow's references (re-export the flow)" >> "$PROBLEMS"
  done
done

{
  echo "## Flow deploy → \`$PROJECT_ID\`"
  echo "Flows: $(printf '`%s` ' "${IDS[@]}")"
} >> "$SUMMARY"

if [ -s "$PROBLEMS" ]; then
  echo "Pre-flight failed; nothing was imported:"; sed 's/^/  - /' "$PROBLEMS"
  { echo "### ❌ Pre-flight failed — nothing was imported"; sed 's/^/- /' "$PROBLEMS"; } >> "$SUMMARY"
  exit 2
fi
echo "Pre-flight OK for ${#IDS[@]} flow(s)"
if [ "$DRY_RUN" = "true" ]; then
  echo "### ✅ Pre-flight OK (dry run, nothing imported)" >> "$SUMMARY"; exit 0
fi

# --- import, then verify the stored flow points only at target entities ---------
api GET /v1/mgmt/connector/all | ok_or_die | jq -r '.connectors[]?.id' | sort -u > "$WORK/t_connector_ids.txt"
DONE=()
for id in "${IDS[@]}"; do
  echo "Importing $id"
  if ! api POST /v1/mgmt/flow "$WORK/$id.json" | ok_or_die >/dev/null; then
    { echo "### ❌ Failed on \`$id\`"; echo "Already imported in this run: ${DONE[*]:-none}"; } >> "$SUMMARY"
    exit 1
  fi
  DONE+=("$id")
  api GET "/v1/mgmt/flow?id=$id" | ok_or_die \
    | jq -r '[.contents.tasks[]? | select(.action == "connector") | .arguments.connectorId.value // empty] | unique[]' \
    | while read -r cid; do
        grep -qxF "$cid" "$WORK/t_connector_ids.txt" || { echo "::error::$id still references unknown connector $cid"; exit 3; }
      done
done
echo "### ✅ Imported ${#DONE[@]} flow(s); connectors and roles rebound by name" >> "$SUMMARY"
echo "Done: ${DONE[*]}"
