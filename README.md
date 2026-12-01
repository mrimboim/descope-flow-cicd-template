# Descope Flow CI/CD Template

A clean, ready-to-use template for managing a Descope project with GitHub Actions.
It provides two capabilities:

1. **Flow promotion (PR-gated):** promote flows Dev → Staging → Production one flow at a
   time, **without touching the target project's connectors, styles or other settings**.
   Every promotion goes through a reviewable, pre-checked pull request before anything is
   imported.
2. **Standard snapshot CI/CD:** the original Descope template workflows for exporting
   a full project snapshot to a PR and importing it into production on merge.

> This repo ships **empty of project data** on purpose. There is no `ProjectSnapshot/`
> and no `flows/` directory yet — those are created the first time you run a workflow
> against your own Descope projects. Nothing here is tied to any specific project; the
> workflows read project IDs and keys from the repository variables/secrets below.

---

## Flow promotion (Dev → Staging → Production)

### How it works

Flows are imported **one at a time** with Descope's flow endpoint (`POST /v1/mgmt/flow`).
It maps each flow's connectors and roles onto the target project's own connectors and roles
**by name**, and it touches nothing else: connectors, their secrets, styles, settings and
flows outside `flows/<env>/` stay as they are. There is no whole-project import, so there is
no 4 MiB project-size limit (only a per-flow one) and no connector secrets to supply.

The endpoint doesn't fail when it can't map something. A connector missing from the target
keeps the source's ID, a missing role is silently dropped, and a call to a missing subflow is
accepted. So every flow is **checked before anything is written** (`scripts/flows.py`):

| Check | If it fails |
| --- | --- |
| every connector the flow uses exists in the target, **by name** | create it there with the same name |
| every role the flow assigns exists in the target, by name | create it there with the same name |
| every subflow it calls is in the target or in `flows/<env>/` | promote the subflow too |
| no `asset:` references (they would import as plain text) | re-export the source with `--no-assets` (Flows 1 does this) |
| the flow is under 4 MiB | split the flow |
| every connector / role step is listed in the flow's references | re-export the flow from its source |

### The two-step, PR-gated model

**Step 1 — Open PR** (`Flows 1 — Open PR: …`, run manually) copies **only the chosen flows**
into `flows/<env>/` and opens a pull request. The PR diff is exactly which flow definitions
will change. Nothing is imported yet.

- **Dev → Staging** copies from a live export of the Dev project. Dev is where flows are
  built in the console, so this is where they first enter git.
- **Staging → Production** copies from `flows/staging/` **in git**, not from the live Staging
  project, so Production gets exactly what was reviewed and deployed to Staging. A flow that
  was never promoted to Staging can't be promoted to Production.
- Right after opening the PR, the checks above run against the target and post a
  **"Flows check: staging"** / **"Flows check: production"** status on the PR. If a check
  fails, the status is red and says why. Make these statuses required (setup step 4) so a PR
  that would fail to deploy can't be merged. PRs people edit by hand get the same status.
- Only one promotion PR per environment can be open at a time. Running Flows 1 again while one
  is open fails with a link to it, instead of silently replacing its contents.

**Step 2 — Deploy** (`Flows 2 — Deploy: …`, runs automatically on merge) checks and then
imports **every flow in `flows/<env>/`**, subflows first. If any check fails, nothing is
imported and the run says what to fix; once it's fixed, re-run the deploy. Because the whole
folder is imported each time, the environment always ends up matching git, and a flow whose
earlier deploy failed is picked up by the next one. Deploys to the same environment run one at
a time.

```
Dev ──[Flows 1: Open PR]──▶ PR (flows/staging/ diff, checked) ──merge──▶ [Flows 2: Deploy] ──▶ Staging
flows/staging/ ──[Flows 1: Open PR]──▶ PR (flows/production/ diff, checked) ──merge──▶ [Flows 2: Deploy] ──▶ Production
```

### Things to know

- **Console edits in Staging or Production are overwritten** on the **next deploy to that
  environment**, whichever flows that deploy's PR changed, because every deploy re-imports the
  whole folder. Make changes in Dev and promote them. If a hotfix has to go straight into
  Production, make the same change in Dev right after and promote it, or it will be undone.
- **Renaming:** change the flow's display name and keep its ID. Apps load flows by ID
  (`flowId="sign-up-or-in"`), so a new ID breaks every app that uses the old one.
- **Deleting:** removing a flow's folder only stops managing it; the flow stays in the
  environment. Delete it in the console as well. A flow other flows still call as a subflow
  must stay.
- **Rolling back:** revert the promotion commit in a PR and merge it. The deploy re-imports
  the previous version.
- **`flows: all`** from Dev promotes **every** flow in Dev, including experiments. Prefer a
  list of flow IDs.
- If one flow can't be imported (say a connector is missing in Production), every deploy to
  that environment fails until it's fixed: create the missing item and re-run, or revert that
  flow's promotion.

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

### 4. Require review and the flow checks before merge (this is the approval gate)

`Settings → Branches` (ruleset or branch protection) on `main`:

- require a pull request and at least one approving review before merging;
- require the status checks **`Flows check: staging`** and **`Flows check: production`**
  (they appear in the list after the first promotion PR has run).

Without this, a PR with a red check can still be merged; its deploy then fails without
writing anything, and every later deploy to that environment fails until it's fixed.

> Optional extra gate: create a `production` Environment with required reviewers and set
> `environment_name: production` in `flows-deploy-prod.yml` to also gate the import step.

---

## How to run a flow promotion

1. **Actions → Flows 1 — Open PR: Dev → Staging → Run workflow.**
   - **flows** — a single flow ID, a comma-separated list (e.g. `sign-up-or-in,reset-password`), or `all`.
2. A PR is opened against `main` with the flow diff under `flows/staging/` and a
   **Flows check: staging** status. Review it; if the check is red, fix what it says first.
3. Approve & merge. **Flows 2 — Deploy: Staging** runs automatically and imports into staging.
4. To go to production, run **Flows 1 — Open PR: Staging → Production** with the same flow
   IDs. It copies them from `flows/staging/` in git; review, merge, and **Flows 2 — Deploy:
   Production** imports into prod.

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
| `flows-pr-staging-to-prod.yml` | Step 1: open a PR promoting flows staging → production (from git) |
| `flows-deploy-staging.yml` | Step 2: import merged flows into staging |
| `flows-deploy-prod.yml` | Step 2: import merged flows into production |
| `flows-check.yml` | Checks a PR's flows against the target and posts the "Flows check" status |
| `flows-open-pr.yml` | Reusable engine for Step 1 |
| `flows-deploy.yml` | Reusable engine for Step 2 |
| `update-staging.yml` | Full-snapshot export of staging → PR |
| `deploy-production.yml` | Full-snapshot import into production on merge |
| `create-pullreq.yml` | Reusable full-snapshot export → PR |
| `manual-pullreq.yml` | Example: manual full-snapshot export |

The flow workflows install the Descope CLI (via `descope/descopecli`'s `install` action) for
exports and `descope flow convert`; imports go through `scripts/flows.py`, which needs only
Python 3. The snapshot workflows use Descope's published `export` / `import` composite actions.
