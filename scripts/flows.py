#!/usr/bin/env python3
"""Check and deploy the flows in flows/<env>/ into a Descope project, one flow at a time.

Each flow is imported with POST /v1/mgmt/flow, which maps the flow's connectors
and roles onto the target project's own connectors and roles BY NAME. Nothing
else in the target (connectors, styles, settings, other flows) is touched.

That endpoint does not fail when something can't be mapped: a connector missing
from the target keeps the source's ID, a missing role is dropped, a missing
subflow is accepted. So every flow is checked first, and if any check fails
nothing is written.

  check   run the checks against the target, write nothing (used on PRs)
  deploy  run the checks, then import every flow (subflows first)

Usage: flows.py {check,deploy} --project <target project id> --dir flows/<env>
Env:   DESCOPE_MANAGEMENT_KEY (required), DESCOPE_BASE_URL, GITHUB_STEP_SUMMARY
Needs the `descope` CLI on PATH (for `descope flow convert`).
"""
import argparse
import json
import os
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request

MAX_BYTES = 4 * 1024 * 1024


class Api:
    def __init__(self, project, base_url, key):
        self.project, self.base, self.key = project, base_url.rstrip("/"), key

    def call(self, method, path, body=None):
        req = urllib.request.Request(
            self.base + path, method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Authorization": f"Bearer {self.project}:{self.key}",
                     "Content-Type": "application/json",
                     # the API edge rejects urllib's default User-Agent
                     "User-Agent": "descope-flow-cicd/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                raw = r.read()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            sys.exit(f"{method} {path} failed: HTTP {e.code}: {e.read().decode(errors='replace')}")

    def inventory(self):
        conns = self.call("GET", "/v1/mgmt/connector/all").get("connectors", [])
        roles = self.call("GET", "/v1/mgmt/role/all").get("roles", [])
        flows = self.call("POST", "/v1/mgmt/flow/list", {}).get("flows", [])
        return ({c["name"] for c in conns},
                {r["name"] for r in roles if not r.get("tenantId")},
                {f["id"] for f in flows})

    def set_flow(self, flow):
        self.call("POST", "/v1/mgmt/flow", flow)


def load(folder):
    """A snapshot flow folder -> the SetFlow body (`descope flow convert`)."""
    for name in sorted(os.listdir(folder)):
        if name.endswith(".json"):
            try:
                with open(os.path.join(folder, name)) as f:
                    json.load(f)
            except ValueError as e:
                sys.exit(f"{os.path.join(folder, name)} is not valid JSON: {e}")
    with tempfile.TemporaryDirectory() as t:
        out = os.path.join(t, "flow.json")
        r = subprocess.run(["descope", "flow", "convert", folder, out], capture_output=True, text=True)
        if r.returncode != 0:
            sys.exit(f"could not read {folder}: {r.stderr.strip() or r.stdout.strip()}")
        with open(out) as f:
            return json.load(f)


def task_values(flow, match, arg):
    """Values of `arg` in tasks for which match(task) is true."""
    out = set()
    for t in ((flow.get("contents") or {}).get("tasks") or {}).values():
        if match(t):
            v = ((t.get("arguments") or {}).get(arg) or {}).get("value")
            if isinstance(v, str) and v:
                out.add(v)
    return out


def strings(x):
    if isinstance(x, dict):
        for v in x.values():
            yield from strings(v)
    elif isinstance(x, list):
        for v in x:
            yield from strings(v)
    elif isinstance(x, str):
        yield x


def subflows(flow):
    return task_values(flow, lambda t: t.get("type") == "flow", "flowId")


def check(flows, conn_names, role_names, target_flows):
    problems = []
    for fid, f in sorted(flows.items()):
        refs = f.get("references") or {}
        size = len(json.dumps(f).encode())
        if size >= MAX_BYTES:
            problems.append(f"`{fid}`: {size:,} bytes, over the 4 MiB import limit")
        for name in sorted(refs.get("connectors") or {}):
            if name not in conn_names:
                problems.append(f"`{fid}`: connector \"{name}\" doesn't exist in the target "
                                "(create it there with the same name)")
        mapped = set((refs.get("connectors") or {}).values())
        for cid in sorted(task_values(f, lambda t: t.get("action") == "connector", "connectorId") - mapped):
            problems.append(f"`{fid}`: a connector step uses `{cid}`, which isn't in the flow's "
                            "references, so it can't be mapped (re-export the flow from its source)")
        for name in sorted(refs.get("roles") or {}):
            if name not in role_names:
                problems.append(f"`{fid}`: role \"{name}\" doesn't exist in the target "
                                "(create it there with the same name)")
        role_ids = {r for t in ((f.get("contents") or {}).get("tasks") or {}).values()
                    for r in (((t.get("arguments") or {}).get("roles") or {}).get("value") or [])
                    if isinstance(r, str) and r.startswith("ROL")}
        for rid in sorted(role_ids - set((refs.get("roles") or {}).values())):
            problems.append(f"`{fid}`: a step assigns role `{rid}`, which isn't in the flow's "
                            "references, so it would be dropped (re-export the flow from its source)")
        assets = sorted({s for s in strings(f) if s.startswith("asset:")})
        if assets:
            problems.append(f"`{fid}`: has `asset:` references (e.g. `{assets[0][:60]}`), which import "
                            "as plain text. Re-export the source with `--no-assets`")
        for s in sorted(subflows(f) - set(flows) - target_flows):
            problems.append(f"`{fid}`: calls subflow `{s}`, which isn't in the target or in this "
                            "folder (promote it too)")
    return problems


def import_order(flows):
    """Subflows before the flows that call them."""
    order, seen = [], set()

    def visit(fid, path=()):
        if fid in seen or fid in path:
            return
        for s in sorted(subflows(flows[fid]) & set(flows)):
            visit(s, path + (fid,))
        seen.add(fid)
        order.append(fid)

    for fid in sorted(flows):
        visit(fid)
    return order


def report(text):
    print(text)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
            f.write(text + "\n")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["check", "deploy"])
    ap.add_argument("--project", required=True, help="target Descope project id")
    ap.add_argument("--dir", required=True, help="managed flows folder, e.g. flows/staging")
    a = ap.parse_args()
    key = os.environ.get("DESCOPE_MANAGEMENT_KEY") or sys.exit("DESCOPE_MANAGEMENT_KEY is required")
    api = Api(a.project, os.environ.get("DESCOPE_BASE_URL", "https://api.descope.com"), key)

    d = a.dir.rstrip("/")
    ids = sorted(x for x in os.listdir(d) if os.path.isdir(os.path.join(d, x))) if os.path.isdir(d) else []
    flows = {fid: load(os.path.join(d, fid)) for fid in ids}
    problems = check(flows, *api.inventory())
    title = f"## Flows in `{d}/` → `{a.project}`\n\n{len(flows)} flow(s): " + \
            (", ".join(f"`{x}`" for x in ids) or "none")
    if problems:
        report(title + "\n\n### ❌ Problems (nothing was written)\n" + "\n".join(f"- {p}" for p in problems))
        sys.exit(2)
    if a.command == "check":
        report(title + "\n\n✅ All checks passed.")
        return
    done = []
    for fid in import_order(flows):
        try:
            api.set_flow(flows[fid])
        except SystemExit as e:
            report(title + f"\n\n❌ Import of `{fid}` failed: {e}\n\nImported before the failure: "
                   + (", ".join(f"`{x}`" for x in done) or "none") + ". Fix it and re-run the deploy.")
            sys.exit(1)
        done.append(fid)
    report(title + "\n\n✅ Imported: " + (", ".join(f"`{x}`" for x in done) or "nothing (folder is empty)"))


if __name__ == "__main__":
    main()
