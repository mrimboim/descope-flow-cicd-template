# Moving from snapshot-overlay deploys to per-flow deploys

For repos already running this template's earlier flow promotion (export the target
snapshot → overlay `flows/<env>/` → validate → import the whole project), such as a
Dev → UAT → Prod setup. The repo layout, the `flows/<env>/<flow-id>/` folders, the PR flow,
variables and management-key secrets all stay the same. Only the engine behind the deploy
changes, plus a check on each promotion PR.

## What changes for the people promoting flows

| Before | After |
| --- | --- |
| Deploy imports the whole target project (fails above ~4 MiB in total) | Deploy imports the flows in `flows/<env>/` one at a time (4 MiB limit per flow) |
| Connector secrets JSON sometimes needed | Never: connectors aren't touched |
| Problems found after merge, by the deploy | Problems shown on the PR as a red "Flows check" status before merge |
| `asset:` image references could import as text (the 10/20 incident) | Exports use `--no-assets`; any `asset:` reference fails the check |
| UAT → Prod copies from the live UAT project | UAT → Prod copies `flows/staging/` from git: Prod gets exactly what UAT got |
| Running Flows 1 twice replaced the open PR's contents | Flows 1 refuses while a promotion PR for that environment is open |
| Console edits in UAT/Prod overwritten on the next deploy | Same (unchanged). Make changes in Dev |

## Step 1 — read-only check (no pipeline change)

From a laptop with the Descope CLI and each environment's management key:

```bash
DESCOPE_MANAGEMENT_KEY=<uat key>  python3 scripts/flows.py check --project <UAT project id>  --dir flows/staging
DESCOPE_MANAGEMENT_KEY=<prod key> python3 scripts/flows.py check --project <Prod project id> --dir flows/production
```

Both should end with "All checks passed". Fix anything they report first. The usual cause is
a connector or role with a **different name** in UAT or Prod; rename it so the same connector
or role has the same name in every environment.

Before the first new deploy, confirm nobody has edited a managed flow directly in the UAT or
Prod console since its last promotion. That deploy re-imports every managed flow and would
overwrite such an edit, just as the old deploy would have. If someone has, make the same
change in Dev and promote it first.

## Step 2 — switch UAT

1. Add `scripts/flows.py` and `.github/workflows/flows-check.yml`, and replace
   `flows-deploy.yml`, `flows-open-pr.yml`, `flows-pr-dev-to-staging.yml` and
   `flows-deploy-staging.yml` with this version. Remove the `connector_secrets` lines.
   Leave the UAT → Prod PR workflow and the Prod deploy as they are for now.
2. Run **Flows 2 — Deploy: Staging** manually. It re-imports every managed flow; check a few
   in the UAT console (connector steps still selected, role steps intact).
3. Promote one real flow Dev → UAT and confirm the PR shows **Flows check: staging**.

## Step 3 — switch Production

After a few clean UAT promotions, replace `flows-pr-staging-to-prod.yml` and
`flows-deploy-prod.yml` too. Recommended: a `production` GitHub Environment with required
reviewers, and `environment_name: production` in the production deploy caller.

## Step 4 — make the checks required

In the branch protection rule for `main`, require **Flows check: staging** and **Flows
check: production**. Until then a red PR can still be merged; its deploy then fails without
writing anything, and every later deploy to that environment fails until it's fixed.

## Rolling back

Revert the workflow-file commits. The repo layout never changed, so the old engine works
immediately (and the 4 MiB whole-project limit comes back).
