#!/usr/bin/env bash
# End-to-end scenarios for the per-flow pipeline, run against two REAL throwaway
# Descope projects (never point this at a customer environment).
#
# It simulates the GitHub flow locally: Flows 1 (export source, `flowctl stage`,
# commit on a PR branch) -> merge -> Flows 2 (`flowctl apply --before/--after`),
# then asserts what landed in the target.
#
# Requirements: descope CLI, jq, python3, git, and in BOTH projects a connector
# named "Risk API" (http) and a role named "cicd-test-role" (IDs must differ).
#
#   DESCOPE_MANAGEMENT_KEY=... SRC_PROJECT_ID=P... DST_PROJECT_ID=P... tests/e2e-scenarios.sh
set -uo pipefail
: "${DESCOPE_MANAGEMENT_KEY:?}" "${SRC_PROJECT_ID:?}" "${DST_PROJECT_ID:?}"
A="${DESCOPE_BASE_URL:-https://api.descope.com}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
TMP="$(mktemp -d)"; W="$TMP/repo"; trap 'rm -rf "$TMP"' EXIT
DEV=$SRC_PROJECT_ID; UAT=$DST_PROJECT_ID
PASS=0; FAIL=0
ok(){ echo "  PASS  $*"; PASS=$((PASS+1)); }
bad(){ echo "  FAIL  $*"; FAIL=$((FAIL+1)); }
check(){ local d=$1; shift; if "$@" >/dev/null 2>&1; then ok "$d"; else bad "$d"; fi; }

api(){ local p=$1 m=$2 path=$3; shift 3; curl -sS -X "$m" -H "Authorization: Bearer $p:$DESCOPE_MANAGEMENT_KEY" -H 'Content-Type: application/json' "$A$path" "$@"; }
getflow(){ api "$1" GET "/v1/mgmt/flow?id=$2"; }
setflow(){ api "$1" POST /v1/mgmt/flow --data-binary @"$2" >/dev/null; }
delflow(){ api "$1" DELETE "/v1/mgmt/flow?id=$2" >/dev/null; }
exists(){ [ "$(getflow "$1" "$2" | jq -r '.flowId // empty')" = "$2" ]; }
conn_id(){ api "$1" GET /v1/mgmt/connector/all | jq -r '.connectors[]|select(.name=="Risk API").id'; }
role_id(){ api "$1" GET /v1/mgmt/role/all | jq -r '.roles[]|select(.name=="cicd-test-role").id'; }
DEV_CONN=$(conn_id $DEV); DEV_ROLE=$(role_id $DEV); UAT_CONN=$(conn_id $UAT); UAT_ROLE=$(role_id $UAT)
[ -n "$DEV_CONN" ] && [ -n "$UAT_CONN" ] && [ -n "$DEV_ROLE" ] && [ -n "$UAT_ROLE" ] || { echo "missing Risk API / cicd-test-role"; exit 1; }
step_name(){ getflow "$1" "$2" | jq -r ".contents.tasks[\"$3\"].name // empty"; }
task_val(){ getflow "$1" "$2" | jq -r ".contents.tasks[\"$3\"].arguments.$4.value | if type==\"array\" then .[0] else . end"; }

mkflow(){ # id name [subflow] [with_conn] [label]
  jq -n --arg id "$1" --arg name "$2" --arg sub "${3:-}" --arg conn "${4:-}" --arg label "${5:-v1}" \
     --arg cid "$DEV_CONN" --arg rid "$DEV_ROLE" '
  {flowId:$id, metadata:{name:$name}, contents:{startTask:"1", tasks:(
    {"0":{id:"0",name:"End",type:"automated",action:"logged-in",next:{},view:{x:900,y:0}}}
    + {"1":{id:"1",name:("Step one " + $label),type:"automated",action:"scriptlet",
            arguments:{script:{type:"inline",value:("return {v:\"" + $label + "\"}")},resultPath:{type:"inline",value:"s1"}},
            next:{rules:[{interactionId:"success",taskId:(if $sub!="" then "2" elif $conn!="" then "3" else "0" end)}]},view:{x:100,y:0}}}
    + (if $sub!="" then {"2":{id:"2",name:"Call subflow",type:"flow",arguments:{flowId:{type:"inline",value:$sub}},
            next:{rules:[{interactionId:"success",taskId:(if $conn!="" then "3" else "0" end)}]},view:{x:300,y:0}}} else {} end)
    + (if $conn!="" then {"3":{id:"3",name:"Risk check",type:"automated",action:"connector",
            arguments:{connectorId:{type:"inline",value:$cid},templateId:{type:"inline",value:"http"},command:{type:"inline",value:"get"},
              args:{type:"inline",value:[{key:"endpoint",type:"string",value:"/get"},{key:"timeout",type:"number",value:3},{key:"payload",type:"string",value:"{}"}]},
              async:{type:"inline",value:false},resultPath:{type:"inline",value:"risk"}},
            next:{rules:[{interactionId:"success",taskId:"4"}]},view:{x:500,y:0}},
          "4":{id:"4",name:"Add role",type:"automated",action:"user-add-roles",arguments:{roles:{type:"inline",value:[$rid]}},
            next:{rules:[{interactionId:"success",taskId:"0"}]},view:{x:700,y:0}}} else {} end)
  )}, screens:[]}'
}
dev_put(){ local f; f=$(mktemp); mkflow "$@" > "$f"; setflow $DEV "$f"; rm -f "$f"; }
open_pr(){ # FLOWS [allow_delete] -> exit code of stage
  ( cd "$W" && git checkout -q main && git checkout -q -B pr
    export_snap $DEV "$TMP/_src" --no-assets || exit 3
    local sel=(--flows "$1"); [ "$1" = all ] && sel=(--all)
    python3 scripts/flowctl.py stage --source-snapshot "$TMP/_src" --dir flows/uat "${sel[@]}" ${2:+--allow-delete} >/dev/null; rc=$?
    git add -A flows && git commit -q -m "Promote $1" >/dev/null 2>&1; exit $rc )
}
sync_back(){
  ( cd "$W" && git checkout -q main && git checkout -q -B pr
    export_snap $UAT "$TMP/_tgt" --no-assets || exit 3
    python3 scripts/flowctl.py stage --source-snapshot "$TMP/_tgt" --dir flows/uat --flows "$1" >/dev/null
    git add -A flows && git commit -q -m "Sync $1" >/dev/null 2>&1 )
}
merge(){ ( cd "$W" && git checkout -q main && git merge -q --no-ff pr -m "Merge PR" && git branch -q -D pr ); }
deploy(){ ( cd "$W" && python3 scripts/flowctl.py apply --project $UAT --dir flows/uat --before HEAD^1 --after HEAD "$@" > "$TMP/out" 2>&1 ); }
undo_merge(){ ( cd "$W" && git reset -q --hard HEAD~1 ); }
out_has(){ grep -qF -- "$1" "$TMP/out"; }
export_snap(){ # project path [--no-assets]; fail loudly instead of staging from a partial export
  rm -rf "$2"; descope project snapshot export "$1" --path "$2" ${3:-} > "$TMP/export.log" 2>&1 \
    || { echo "snapshot export of $1 failed:"; tail -5 "$TMP/export.log"; return 1; }; }

FLOWS="e2e-parent e2e-child e2e-child-v2 e2e-standalone e2e-promo e2e-img"
for f in $FLOWS; do delflow $DEV $f; delflow $UAT $f; done
mkdir -p "$W/flows/uat" "$W/scripts"; cp "$ROOT/scripts/flowctl.py" "$W/scripts/"
( cd "$W" && git init -q -b main && touch flows/uat/.keep && git add -A && git commit -q -m init )
dev_put e2e-child "Child" "" yes v1
dev_put e2e-parent "Parent" e2e-child "" v1
dev_put e2e-standalone "Standalone" "" "" v1

echo "== 5. New flow"
open_pr e2e-standalone; merge
check "deploy succeeds" deploy
check "flow exists in target" exists $UAT e2e-standalone
check "re-deploy is a no-op" bash -c "cd '$W' && python3 scripts/flowctl.py apply --project $UAT --dir flows/uat --before HEAD^1 --after HEAD | grep -q 'already matches git'"

echo "== 2. Subflows"
open_pr e2e-parent; merge
check "subflow auto-staged with parent" test -d "$W/flows/uat/e2e-child"
check "deploy succeeds" deploy
check "subflow imported before parent" out_has '`e2e-child`, `e2e-parent`'
check "connector remapped to target ID" test "$(task_val $UAT e2e-child 3 connectorId)" = "$UAT_CONN"
check "role remapped to target ID" test "$(task_val $UAT e2e-child 4 roles)" = "$UAT_ROLE"
dev_put e2e-child "Child" "" yes v2; open_pr e2e-child; merge; deploy
check "subflow-only change deploys alone" test "$(step_name $UAT e2e-child 1)" = "Step one v2"
dev_put e2e-parent "Parent" ghost-sub "" v1
if open_pr e2e-parent; then bad "missing subflow blocked at PR"; else ok "missing subflow blocked at PR"; fi
( cd "$W" && git checkout -q main && git branch -q -D pr ); dev_put e2e-parent "Parent" e2e-child "" v1

echo "== 4. Change a flow"
dev_put e2e-standalone "Standalone" "" yes v2; open_pr e2e-standalone; merge
check "deploy succeeds" deploy
check "only the changed flow imported" grep -qxF -- '**Import (in order):** `e2e-standalone`' "$TMP/out"
check "change landed" test "$(step_name $UAT e2e-standalone 1)" = "Step one v2"
check "new connector step remapped" test "$(task_val $UAT e2e-standalone 3 connectorId)" = "$UAT_CONN"

echo "== 3. Rename"
dev_put e2e-standalone "Standalone (renamed)" "" yes v2; open_pr e2e-standalone; merge; deploy
check "display-name rename deployed" test "$(getflow $UAT e2e-standalone | jq -r .metadata.name)" = "Standalone (renamed)"
f=$(mktemp); getflow $DEV e2e-child | jq '.flowId="e2e-child-v2"' > "$f"; setflow $DEV "$f"
dev_put e2e-parent "Parent" e2e-child-v2 "" v1; delflow $DEV e2e-child
open_pr e2e-child allow_delete; merge
if deploy --allow-delete; then bad "deleting old id while parent still calls it is blocked"; else ok "deleting old id while parent still calls it is blocked"; fi
check "old id still in target" exists $UAT e2e-child
undo_merge
open_pr e2e-parent,e2e-child allow_delete; merge
check "deploy succeeds" deploy --allow-delete
check "new subflow id auto-staged and imported" exists $UAT e2e-child-v2
check "parent repointed" test "$(task_val $UAT e2e-parent 2 flowId)" = "e2e-child-v2"
if exists $UAT e2e-child; then bad "old id deleted"; else ok "old id deleted"; fi

echo "== 1. Delete a flow"
delflow $DEV e2e-standalone
if open_pr e2e-standalone; then bad "delete needs allow_delete at PR"; else ok "delete needs allow_delete at PR"; fi
( cd "$W" && git checkout -q main && git branch -q -D pr )
open_pr e2e-standalone allow_delete; merge
check "folder removed in PR" test ! -d "$W/flows/uat/e2e-standalone"
if deploy; then bad "deploy without allow_delete refuses"; else ok "deploy without allow_delete refuses"; fi
check "flow still in target" exists $UAT e2e-standalone
check "re-run with allow_delete succeeds" deploy --allow-delete
if exists $UAT e2e-standalone; then bad "flow deleted from target"; else ok "flow deleted from target"; fi

echo "== 6. Change made directly in the target"
getflow $UAT e2e-parent | jq '.contents.tasks["1"].name="HOTFIX in UAT"' > "$f"; setflow $UAT "$f"
check "drift report flags it" bash -c "cd '$W' && ! python3 scripts/flowctl.py drift --project $UAT --dir flows/uat --fail-on-drift >/dev/null"
dev_put e2e-parent "Parent" e2e-child-v2 "" v3; open_pr e2e-parent; merge
if deploy; then bad "promotion over a target edit is blocked"; else ok "promotion over a target edit is blocked"; fi
check "hotfix preserved" test "$(step_name $UAT e2e-parent 1)" = "HOTFIX in UAT"
undo_merge
sync_back e2e-parent; merge
check "sync-back merge deploys as a no-op" deploy
check "git now matches target" bash -c "cd '$W' && python3 scripts/flowctl.py drift --project $UAT --dir flows/uat --fail-on-drift"
open_pr e2e-parent; merge
check "PR diff showed the hotfix being replaced" bash -c "cd '$W' && git show HEAD^2 -- flows/uat/e2e-parent | grep -q -- '-.*HOTFIX in UAT'"
check "promotion after sync succeeds" deploy
getflow $UAT e2e-parent | jq '.contents.tasks["1"].name="edit 2"' > "$f"; setflow $UAT "$f"
dev_put e2e-parent "Parent" e2e-child-v2 "" v4; open_pr e2e-parent; merge
check "force overwrites a target edit" deploy --force-drift
check "forced change landed" test "$(step_name $UAT e2e-parent 1)" = "Step one v4"
mkflow e2e-promo "made in UAT" > "$f"; setflow $UAT "$f"; dev_put e2e-promo "made in Dev"
open_pr e2e-promo; merge
if deploy; then bad "new flow colliding with a console-made flow is blocked"; else ok "new flow colliding with a console-made flow is blocked"; fi
undo_merge
( cd "$W" && git checkout -q -B pr && git revert --no-edit "$(git log --format=%H -1 --no-merges -- flows/uat/e2e-parent)" >/dev/null ); merge
check "rollback via git revert deploys" deploy
check "previous version restored" test "$(step_name $UAT e2e-parent 1)" = "Step one v3"

echo "== Assets"
SVG="data:image/svg+xml;base64,$(printf '<svg xmlns="http://www.w3.org/2000/svg" width="4" height="4"/>' | base64)"
getflow $DEV sign-up-or-in | jq --arg s "$SVG" '.flowId="e2e-img" | .screens |= map(.contents |= walk(if type=="object" and (.type?|tostring|test("Image")) then .props.src=$s else . end))' > "$f"
setflow $DEV "$f"
export_snap $DEV "$TMP/a" || true   # default mode: images become asset: refs
ls "$TMP/a/flows" | grep -qx e2e-img || { echo "  (default export has no e2e-img folder:)"; tail -5 "$TMP/export.log"; }
( cd "$W" && git checkout -q -B pr && rm -rf flows/uat/e2e-img && cp -R "$TMP/a/flows/e2e-img" flows/uat/ && git add -A && git commit -qm "img with asset refs" ); merge
if deploy; then bad "asset: references are rejected"; else ok "asset: references are rejected"; fi
undo_merge
open_pr e2e-img; merge
check "inline images deploy" deploy
check "images stored inline" bash -c "getflow(){ curl -sS -H 'Authorization: Bearer $UAT:$DESCOPE_MANAGEMENT_KEY' '$A/v1/mgmt/flow?id=e2e-img'; }; getflow | grep -q 'data:image/svg'"
check "screens+images round-trip (no-op re-run)" bash -c "cd '$W' && python3 scripts/flowctl.py apply --project $UAT --dir flows/uat --flows e2e-img | grep -q 'already matches git'"

for x in $FLOWS; do delflow $DEV $x; delflow $UAT $x; done
echo; echo "Result: $PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
