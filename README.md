# Descope Flow CI/CD Template

A clean, ready-to-use template for managing a Descope project with GitHub Actions.
It provides two capabilities:

1. **Flow promotion (PR-gated):** promote flows Dev → Staging → Production **without
   overwriting the target project's connectors or other settings**. Every promotion
   goes through a reviewable pull request before anything is imported.
2. **Standard snapshot CI/CD:** the original Descope template workflows for exporting
   a full project snapshot to a PR and importing it into production on merge.

> This repo ships **empty of project data** on purpose. There is no `ProjectSnapshot/`
> and no `flows/` directory yet — those are created the first time you run a workflow
> against your own Descope projects. Nothing here is tied to any specific project; the
> workflows read project IDs and keys from the repository variables/secrets below.

---

## Flow promotion (Dev → Staging → Production)

### Why this exists

Importing a single flow with the console or the older `/v2/mgmt/flow/import` API (used by
`descope flow import` and the SDKs) breaks its connector references and **drops its role
references**: the flow carries the *source* project's IDs, which don't exist in the target.

This pipeline deploys each flow with **`POST /v1/mgmt/flow` (SetFlow)**, the per-flow API
the Terraform provider uses. SetFlow reads the flow's `references` (connector/role
name → source ID) and rebinds every reference onto the target's entity **with the same
name**. Only the flows being promoted are written; connectors, roles, styles, widgets and
settings in the target are never exported, re-imported or touched.

### The two-step, PR-gated model

**Step 1 — Open PR** (`Flows 1 — Open PR: …`, run manually): `scripts/flowctl.py stage`
copies **only the chosen flows** into `flows/<target>/`, then opens a pull request. The PR
diff is exactly which flow definitions will change. Nothing is imported yet. Where the
flows come from depends on the hop:

- **Dev → Staging:** from a live export of the Dev project (`--no-assets`). Dev is where
  flows are built in the console, so this is the point where they first enter git.
- **Staging → Production:** from `flows/staging/` **in git**, not from the live Staging
  project. Production receives exactly the files that were reviewed and deployed to
  Staging. The PR warns if live Staging no longer matches git (someone edited a flow in the
  console after it was deployed), because that edit would not be carried forward.

Staging also:

- **handles subflows** the chosen flows call, recursively, per the `subflows` option:
  - `missing` (default): adds subflows not promoted to this environment yet;
  - `all`: also updates subflows already promoted to their source version. Use it when a
    parent flow depends on a subflow change. Other flows calling that subflow get the change too;
  - `none`: adds nothing and lists in the PR any subflow the deploy may not find.
    The deploy still refuses to import a flow whose subflow is missing in the target;
- **stages deletions** when `allow_delete` is ticked and a chosen flow no longer exists in
  the source (with `flows: all`, any managed flow gone from the source);
- **warns in the PR** if the target has changes that aren't in git (see *Drift* below).

**Step 2 — Deploy** (`Flows 2 — Deploy: …`, runs automatically on merge):
`scripts/flowctl.py apply` takes every flow the merge added, changed or removed, plans and
checks the whole deploy, and only if everything passes:

1. imports each flow with **SetFlow** — subflows before the flows that call them;
2. reads each flow back and confirms every connector ID belongs to the target;
3. deletes removed flows last (only when deletes are allowed for that environment).

Flows already identical to git in the target are skipped, so re-runs are no-ops.

```
Dev ──[Flows 1: Open PR]──▶ PR (flows/staging/ diff) ──merge──▶ [Flows 2: Deploy] ──▶ Staging
flows/staging/ (git) ─[Flows 1: Open PR]─▶ PR (flows/production/ diff) ──merge──▶ [Flows 2: Deploy] ──▶ Production
                         ▲                                                   │
                         └──── [Flows 0: Sync from target] ◀── console hotfix ┘
```

### What the deploy checks (nothing is written if any fails)

| Check | Why |
| --- | --- |
| Every connector and role the flow references exists in the target **by name** | SetFlow keeps an unmatched connector's source ID (broken at runtime) and silently drops an unmatched role |
| Every connector step is listed in the flow's `references` | otherwise it can't be remapped at all |
| Every subflow exists in the target or is part of this deploy, and no remaining flow calls a flow being deleted | SetFlow accepts missing subflows |
| No `asset:` references | SetFlow stores them as literal text, so images/scriptlets break |
| Each flow is under 4 MiB | the API request limit, now per flow instead of per project |
| **Drift**: the target's current version of the flow came from git | otherwise someone changed it in the console and the import would silently overwrite it |

### Drift (changes made directly in Staging/Production)

A flow is "drifted" when its live version in the target doesn't match **any version of
that flow in git history** (normalized: connector/role IDs compared by name; positions,
`componentsVersion` and keys Descope drops on import are ignored). Matching an *older*
committed version is fine, so rollbacks and re-runs after a failed deploy work.

- **Flows 1** adds a warning to the PR when a flow being promoted has drifted.
- **Flows 2** refuses to overwrite or delete a drifted flow. Either:
  - run **Flows 0 — Sync from target** to pull the live flows into git as a PR (review it,
    merge it, then port the change to the lower environment), or
  - re-run **Flows 2** manually with `force` to overwrite the console change on purpose.
- **Flows — Drift check** runs on a schedule and fails if any managed flow drifted.
- A promoted flow whose ID already exists in the target but was **never deployed from git**
  is also treated as drift (someone created it in the console). The first time you adopt
  existing flows, run Flows 2 manually with `force`.

### Deletes, renames, rollback

- **Delete:** delete the flow in the source (for Production: once the delete has been
  promoted to Staging, so it's gone from `flows/staging/`), run Flows 1 with that flow ID and
  `allow_delete`; the PR removes its folder. The deploy deletes it only if the repository
  variable `ALLOW_FLOW_DELETES_STAGING` / `ALLOW_FLOW_DELETES_PRODUCTION` is `true`
  (otherwise it fails and writes nothing; set the variable and re-run the job).
- **Rename:** change the flow's **display name** and keep its ID. That's an ordinary
  change. Treat flow IDs as permanent: apps load flows by ID (`flowId="sign-up-or-in"`),
  so a new ID breaks every app that uses the old one.
- **If an ID does change anyway:** Descope has no ID rename; it is a new flow plus a delete. Promote
  the new ID, every flow that calls it, and the old ID (with `allow_delete`) **in one PR**.
  The deploy refuses to delete the old ID while any target flow still calls it.
- **Rollback:** revert the promotion commit in a PR and merge; the deploy re-imports the
  previous version.
- **Failed deploy after merge:** git is ahead of the target. Fix the cause (e.g. create the
  missing connector) and re-run the failed job, or revert the merge.

### Secrets

The deploy never writes connectors, so connector secrets are never needed and the old
`*_CONNECTOR_SECRETS` repository secrets are no longer used. Create a connector in the
target (same name) before promoting a flow that uses it.

### Behaviour to know about

- Every import upgrades the flow's screens to the current `componentsVersion` and drops
  keys Descope doesn't know (e.g. `inputsMetadata`). A re-export will therefore differ
  from git on those fields. This is the same for snapshot, Terraform and console imports.
- There is no transaction across flows. If flow 3 of 5 fails to import, flows 1–2 are
  already live; the job summary lists them.
- Source flows are exported with `--no-assets`, so images stay inline in the flow JSON
  rather than as `asset:` references (which SetFlow can't resolve).
- `tests/e2e-scenarios.sh` runs every scenario above against two throwaway projects.

---

## One-time setup

### 1. Repository variables

`Settings → Secrets and variables → Actions → Variables`:

| Variable | Value |
| --- | --- |
| `DEV_PROJECT_ID` | Project ID of your dev project |
| `STAGING_PROJECT_ID` | Project ID of your staging project |
| `PRODUCTION_PROJECT_ID` | Project ID of your production project |
| `DESCOPE_BASE_URL` | *(optional)* only if you are not on `api.descope.com` |

### 2. Repository secrets

`Settings → Secrets and variables → Actions → Secrets`:

| Secret | Required? | Purpose |
| --- | --- | --- |
| `MANAGEMENT_KEY` | fallback | Used for any project key not set explicitly below |
| `DEV_MANAGEMENT_KEY` | optional | Management key scoped to dev |
| `STAGING_MANAGEMENT_KEY` | optional | Management key scoped to staging |
| `PRODUCTION_MANAGEMENT_KEY` | optional | Management key scoped to production |

If one key reaches all projects, just set `MANAGEMENT_KEY`. You can find a project's ID in
[Project Settings](https://app.descope.com/settings/project) and create a management key in
[Company → Management Keys](https://app.descope.com/settings/company/managementkeys).

### 3. Let Actions open PRs

`Settings → Actions → General → Workflow permissions`: enable **Read and write permissions**
and check **Allow GitHub Actions to create and approve pull requests**.

### 4. Require review before merge (this is the approval gate)

`Settings → Branches` (ruleset or branch protection) on `main`: require a pull request and
at least one approving review before merging. This is what enforces "must be approved" — the
deploy only runs after the PR merges.

> Optional extra gate: create a `production` Environment with required reviewers and set
> `environment_name: production` in `flows-deploy-prod.yml` to also gate the import step.
> The deploy uses the management key for `GET/POST /v1/mgmt/flow`, `GET /v1/mgmt/connector/all`,
> `GET /v1/mgmt/role/all` and `POST /v1/mgmt/flow/list` on the target project.

---

## How to run a flow promotion

1. **Actions → Flows 1 — Open PR: Dev → Staging → Run workflow.**
   - **flows** — a single flow ID, a comma-separated list (e.g. `sign-up-or-in,reset-password`), or `all`.
2. A PR is opened against `main` with the flow diff under `flows/staging/`. Review it.
3. Approve & merge. **Flows 2 — Deploy: Staging** runs automatically and imports into staging.
4. To go to production, run **Flows 1 — Open PR: Staging → Production**. It copies the
   chosen flows from `flows/staging/` in git (no export), so review the `flows/production/`
   diff, merge, and **Flows 2 — Deploy: Production** imports into prod.

Tip: find flow IDs with `descope flow list -j` against the source project, or read them from
the `flows/<target>/` directory once it exists.

---

## Standard snapshot CI/CD (optional)

The original Descope template workflows are included for full-project snapshot promotion:

- **Create Pull Request from Staging Project** (`update-staging.yml`) — exports a full
  snapshot of staging into `ProjectSnapshot/` and opens a PR.
- **Deploy to Production Project** (`deploy-production.yml`) — on merge to `main`, validates
  and imports the `ProjectSnapshot/` into production.
- `create-pullreq.yml` (reusable) and `manual-pullreq.yml` (example) support the above.

Use these if you want to source-control and promote the **entire** project; use the flow
promotion workflows above when you only want to move flows and keep the target's connectors
in place.

---

## Workflows in this repo

| Workflow | Purpose |
| --- | --- |
| `flows-pr-dev-to-staging.yml` | Step 1: open a PR promoting flows dev → staging |
| `flows-pr-staging-to-prod.yml` | Step 1: open a PR promoting flows staging → production, copied from `flows/staging/` in git |
| `flows-deploy-staging.yml` | Step 2: import merged flows into staging |
| `flows-deploy-prod.yml` | Step 2: import merged flows into production |
| `flows-open-pr.yml` | Reusable engine for Step 1 |
| `flows-deploy.yml` | Reusable engine for Step 2 (calls `scripts/flowctl.py apply`) |
| `flows-sync-from-target.yml` | Flows 0: pull live flows from Staging/Production back into git as a PR |
| `flows-drift-check.yml` | Scheduled, read-only: fails if a managed flow was changed outside git |
| `update-staging.yml` | Full-snapshot export of staging → PR |
| `deploy-production.yml` | Full-snapshot import into production on merge |
| `create-pullreq.yml` | Reusable full-snapshot export → PR |
| `manual-pullreq.yml` | Example: manual full-snapshot export |

The flow workflows use the Descope CLI directly (via `descope/descopecli`'s `install`
action) because the swap step needs to modify the `flows/` directory between export and
import. The snapshot workflows use Descope's published `export` / `import` composite actions.
