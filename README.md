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

**Step 1 — Open PR** (`Flows 1 — Open PR: …`, run manually): exports the chosen flows
from the source project and commits **only those flow files** into `flows/<target>/`,
then opens a pull request. The PR diff is exactly which flow definitions will change.
Nothing is imported yet.

**Step 2 — Deploy** (`Flows 2 — Deploy: …`, runs automatically on merge): for every flow
the merge changed under `flows/<target>/`, `scripts/deploy-flows.sh`:

1. converts the snapshot folder to a single flow JSON (`descope flow convert`, which puts
   `references` at the top level where SetFlow reads them);
2. runs a **pre-flight** against the target: every referenced connector and role must exist
   by name, every subflow must exist in the target or be part of the same deploy, every
   connector task must be listed in `references`, and each flow must be under 4 MiB. If
   anything fails, **nothing is imported**;
3. imports each flow with SetFlow, then reads it back and checks every connector ID now
   belongs to the target.

Run **Flows 2** manually with `dry_run: true` to only run the pre-flight, or with
`flows: all` / a list to redeploy specific flows.

```
Dev ──[Flows 1: Open PR]──▶ PR (flows/staging/ diff) ──merge──▶ [Flows 2: Deploy] ──▶ Staging
Staging ──[Flows 1: Open PR]──▶ PR (flows/production/ diff) ──merge──▶ [Flows 2: Deploy] ──▶ Production
```

The deploy only **adds/updates** flows; it never deletes flows (a flow removed from git is
reported as a warning) and never touches connectors.

### Why the pre-flight matters

SetFlow does **not** fail on a reference it can't resolve (tested Nov 30, 2026):

| Reference in the flow | Exists in target by name | Missing in target |
| --- | --- | --- |
| Connector | rebound to target ID | **kept as the source ID** (dangling, fails at runtime) |
| Role | rebound to target ID | **silently removed** from the step |
| Subflow | — | accepted as-is |

So connector and role **names** must match across environments, and the pre-flight is what
turns a silent mismatch into a failed job.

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
  rather than as `asset:` references.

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
4. To go to production, repeat with **Flows 1 — Open PR: Staging → Production**, review the
   `flows/production/` diff, merge, and **Flows 2 — Deploy: Production** imports into prod.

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
| `flows-pr-staging-to-prod.yml` | Step 1: open a PR promoting flows staging → production |
| `flows-deploy-staging.yml` | Step 2: import merged flows into staging |
| `flows-deploy-prod.yml` | Step 2: import merged flows into production |
| `flows-open-pr.yml` | Reusable engine for Step 1 |
| `flows-deploy.yml` | Reusable engine for Step 2 (calls `scripts/deploy-flows.sh`) |
| `update-staging.yml` | Full-snapshot export of staging → PR |
| `deploy-production.yml` | Full-snapshot import into production on merge |
| `create-pullreq.yml` | Reusable full-snapshot export → PR |
| `manual-pullreq.yml` | Example: manual full-snapshot export |

The flow workflows use the Descope CLI directly (via `descope/descopecli`'s `install`
action) because the swap step needs to modify the `flows/` directory between export and
import. The snapshot workflows use Descope's published `export` / `import` composite actions.
