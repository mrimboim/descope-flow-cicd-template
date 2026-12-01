# Moving an existing snapshot-overlay pipeline to per-flow deploys

For repos already running this template's earlier flow promotion (export the target
snapshot → overlay `flows/<target>/` → validate → import), e.g. First American
(Dev → UAT → Prod). Nothing about the repo layout changes: the same `flows/<target>/<flow-id>/`
folders, branch names, PR flow, variables and management-key secrets are reused. Only the
engine behind *Flows 1* and *Flows 2* changes, and it can be rolled back by reverting
the workflow files.

## Phase 0 — read-only checks (no pipeline change)

Run from a laptop or a throwaway workflow, with each environment's management key. All
three commands only read.

```bash
# 1. Is git in sync with each target? Expect every managed flow "in sync".
python3 scripts/flowctl.py drift --project "$UAT_PROJECT_ID"  --dir flows/staging    --show-unmanaged
python3 scripts/flowctl.py drift --project "$PROD_PROJECT_ID" --dir flows/production --show-unmanaged

# 2. Would a full redeploy pass every check? (references by name, subflows,
#    asset: refs, size, drift). Expect "Plan OK" with every flow "already matches git".
python3 scripts/flowctl.py plan --project "$UAT_PROJECT_ID"  --dir flows/staging    --all
python3 scripts/flowctl.py plan --project "$PROD_PROJECT_ID" --dir flows/production --all
```

Fix anything reported before moving on:

| Finding | Fix |
| --- | --- |
| a flow **differs** (drift) | someone edited it in the console. Decide which version is right; sync it into git (Flows 0) or re-promote |
| connector / role "does not exist in the target" | names differ between environments. Rename so the same connector/role has the **same name** everywhere |
| "connector step … not in the flow's references" | the committed export is stale; re-export that flow from its source and re-promote |
| `asset:` references | that flow was committed before the switch to `--no-assets`; re-promote it |
| subflow missing | promote the subflow (Flows 1 now adds unmanaged subflows automatically) |

Also confirm SetFlow is live in the region: `GET /v1/mgmt/flow?id=<any flow>` must return
the flow, and run `tests/e2e-scenarios.sh` once against two throwaway projects **in the
same region** (e.g. star5).

The cut-over is safe because flows deployed by the old snapshot import compare as
"in sync" under the new drift check (tested), so the first per-flow deploy doesn't
re-import or block anything it didn't change.

## Phase 1 — run alongside (old engine still deploys)

1. Add `scripts/flowctl.py` and `flows-drift-check.yml`.
2. Add a dry-run job to the existing deploy workflows **before** the old import step:
   `python3 scripts/flowctl.py plan --project … --dir flows/<target> --before "${{ github.event.before }}" --after "${{ github.sha }}"`
   with `continue-on-error: true`. The old engine keeps doing the real import.
3. Do a few normal promotions and read the plan output: it should list exactly the flows
   the PR changed, with no problems.

## Phase 2 — switch UAT

1. Rename the old `flows-deploy.yml` to `flows-deploy-snapshot.yml` (keep it, manual
   `workflow_dispatch` only, as the fallback).
2. Add the new `flows-deploy.yml`, `flows-deploy-staging.yml` (or your UAT caller),
   `flows-open-pr.yml`, `flows-sync-from-target.yml`.
   Leave the UAT → Prod PR caller as it is until Phase 3.
3. Leave `ALLOW_FLOW_DELETES_STAGING` unset (deletes refused) for now.
4. Run **Flows 2 — Deploy: UAT** manually with `flows: all`, `dry_run: true`. Expect every
   flow "already matches git".
5. Promote one real flow Dev → UAT and verify it in the console (connector steps still
   selected, role steps intact).

## Phase 3 — switch Production

After a few clean UAT promotions, do the same for Production, and switch the UAT → Prod
PR caller to `source_dir: flows/staging` so Prod is promoted from git. Before that, run
`flowctl drift` against UAT once: anything that differs there would not be carried to Prod. Recommended: create a
`production` GitHub Environment with required reviewers and set
`environment_name: production` in the production deploy caller.

## Phase 4 — turn on the extras

- Set `ALLOW_FLOW_DELETES_STAGING=true` (and later `_PRODUCTION`) once the team is
  comfortable that deletions go through a reviewed PR.
- Agree a rule for console hotfixes in UAT/Prod: allowed only in an emergency, followed by
  **Flows 0 — Sync from target** the same day and a backport to Dev.

## Rolling back the migration

Revert the workflow-file commit. The repo layout never changed, so the old engine
(`flows-deploy-snapshot.yml`) works immediately. Note it brings back the 4 MiB
whole-project limit.

## What changes for the people promoting flows

| Before | After |
| --- | --- |
| Deploy re-imports the whole target snapshot | Only the flows the PR changed are imported |
| Fails at ~4 MiB total project size | Limit is per flow (FAM's 16 managed flows total ~2.7 MB, so each is far below 4 MiB) |
| Connector secrets JSON sometimes needed | Never: connectors aren't touched |
| A flow deleted in Dev stays in UAT/Prod forever | Deletions can be promoted (opt-in, reviewed, blocked if still used as a subflow) |
| A promoted flow calling a new subflow could break | Subflows are added to the PR automatically and imported first |
| Prod promotion exports the live UAT project | Prod promotion copies `flows/staging/` from git: Prod gets exactly what was reviewed and deployed to UAT; the PR warns if UAT was edited since |
| Console hotfix in Prod is silently overwritten by the next promotion | Deploy refuses; PR warns; Flows 0 syncs it into git |
| `asset:` refs could import as literal text (Oct 20 incident) | Exports use `--no-assets`; deploy refuses any `asset:` ref |
