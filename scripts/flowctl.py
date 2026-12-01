#!/usr/bin/env python3
"""Per-flow promotion engine for Descope flows managed in git.

Deploys flows one at a time with POST /v1/mgmt/flow (SetFlow), which rebinds
connector and role references onto the target project's entities BY NAME.

SetFlow never fails on a reference it can't resolve (an unmatched connector keeps
the source ID, an unmatched role is silently removed, a missing subflow is
accepted), and it happily overwrites edits someone made in the target console.
So every deploy is planned and checked first; if any check fails nothing is
written.

Commands
  plan   compute and check what a deploy would do, write nothing
  apply  plan, then import (subflows first) and delete
  drift  compare flows in git with what is live in the target

Selecting flows (plan/apply)
  --before REF --after REF   flows whose folder changed/was deleted between two commits
  --flows a,b,c              explicit flow ids (upserts only)
  --all                      every flow folder under --dir (upserts only)

Env: DESCOPE_MANAGEMENT_KEY (required), DESCOPE_BASE_URL, GITHUB_STEP_SUMMARY
Requires the `descope` CLI on PATH (only `descope flow convert` is used).
"""
import argparse
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import io
import urllib.error
import urllib.parse
import urllib.request

MAX_BYTES = 4 * 1024 * 1024
STRIPPED_ON_IMPORT = {"htmlTemplate", "inputsMetadata"}  # never stored by Descope
VOLATILE_METADATA = {"fingerprint", "componentsVersion", "references", "screens"}


# ----------------------------------------------------------------------------- api
class Api:
    def __init__(self, project, base_url, key):
        self.project, self.base, self.key = project, base_url.rstrip("/"), key

    def call(self, method, path, body=None, query=None):
        url = self.base + path + ("?" + urllib.parse.urlencode(query) if query else "")
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers={
            "Authorization": f"Bearer {self.project}:{self.key}",
            "Content-Type": "application/json",
            # the API edge rejects urllib's default User-Agent (Cloudflare 1010)
            "User-Agent": "descope-flow-cicd/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                raw = r.read()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            msg = e.read().decode(errors="replace")
            if e.code == 404 or "E111841" in msg:  # flow not found
                return None
            raise SystemExit(f"{method} {path} failed: HTTP {e.code}: {msg}")

    def get_flow(self, fid):
        return self.call("GET", "/v1/mgmt/flow", query={"id": fid})

    def set_flow(self, flow):
        return self.call("POST", "/v1/mgmt/flow", body=flow)

    def delete_flow(self, fid):
        return self.call("DELETE", "/v1/mgmt/flow", query={"id": fid})

    def inventory(self):
        conns = self.call("GET", "/v1/mgmt/connector/all").get("connectors", [])
        roles = self.call("GET", "/v1/mgmt/role/all").get("roles", [])
        flows = self.call("POST", "/v1/mgmt/flow/list", body={}).get("flows", [])
        return {
            "connector_names": {c["name"] for c in conns},
            "connector_ids": {c["id"] for c in conns},
            "role_names": {r["name"] for r in roles if not r.get("tenantId")},
            "flow_ids": {f["id"] for f in flows},
        }


# ----------------------------------------------------------------------------- git / files
def git(*args):
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout


def convert(folder):
    """Snapshot flow folder -> single ExportedFlow (references at top level)."""
    with tempfile.TemporaryDirectory() as t:
        out = os.path.join(t, "flow.json")
        subprocess.run(["descope", "flow", "convert", folder, out], check=True, capture_output=True)
        with open(out) as f:
            return json.load(f)


def load_flow(flows_dir, fid, ref=None):
    """Flow `fid` as it is in the working tree (ref=None) or at a git ref. None if absent."""
    path = os.path.join(flows_dir, fid)
    if ref is None:
        if os.path.isdir(path):
            flow = convert(path)
        elif os.path.isfile(path + ".json"):
            with open(path + ".json") as f:
                flow = json.load(f)
        else:
            return None
    else:
        try:
            blob = subprocess.run(["git", "archive", ref, "--", path], check=True, capture_output=True).stdout
        except subprocess.CalledProcessError:
            return None  # not present at that ref
        with tempfile.TemporaryDirectory() as t:
            tarfile.open(fileobj=io.BytesIO(blob)).extractall(t)
            flow = convert(os.path.join(t, path))
    flow["flowId"] = fid
    return flow


def history(flows_dir, fid, ref, limit=25):
    """Normalized versions of a flow committed at or before `ref`, newest first.

    The target counts as "not drifted" if it equals ANY of these: it may legitimately
    sit on an older committed version (a deploy failed, or was rolled back), and
    that's different from content that never came from git (a console edit).
    """
    path = os.path.join(flows_dir, fid)
    try:
        commits = git("log", f"-{limit}", "--format=%H", ref, "--", path, path + ".json").split()
    except subprocess.CalledProcessError:
        return
    for c in commits:
        f = load_flow(flows_dir, fid, c)
        if f is not None:
            yield normalize(f)


def flow_ids_in(flows_dir, ref=None):
    if ref is None:
        if not os.path.isdir(flows_dir):
            return set()
        return {d if not d.endswith(".json") else d[:-5] for d in os.listdir(flows_dir)
                if os.path.isdir(os.path.join(flows_dir, d)) or d.endswith(".json")}
    out = git("ls-tree", "--name-only", f"{ref}:{flows_dir}") if _exists_at(ref, flows_dir) else ""
    return {l[:-5] if l.endswith(".json") else l for l in out.split()}


def _exists_at(ref, path):
    return subprocess.run(["git", "cat-file", "-e", f"{ref}:{path}"], capture_output=True).returncode == 0


def changed_ids(flows_dir, before, after):
    # --no-renames: a flow-ID rename with identical content shows up as a git rename,
    # and --name-only would then list only the NEW path, hiding the old ID's deletion
    out = git("diff", "--name-only", "--no-renames", before, after, "--", flows_dir)
    prefix = flows_dir.rstrip("/") + "/"
    ids = set()
    for line in out.splitlines():
        rest = line[len(prefix):] if line.startswith(prefix) else None
        if rest:
            first = rest.split("/")[0]
            ids.add(first[:-5] if first.endswith(".json") and "/" not in rest else first)
    return ids


# ----------------------------------------------------------------------------- flow analysis
def subflows(flow):
    out = set()
    for t in (flow.get("contents", {}).get("tasks") or {}).values():
        if t.get("type") == "flow":
            v = (t.get("arguments", {}).get("flowId") or {}).get("value")
            if v:
                out.add(v)
    return out


def connector_task_ids(flow):
    out = set()
    for t in (flow.get("contents", {}).get("tasks") or {}).values():
        if t.get("action") == "connector":
            v = (t.get("arguments", {}).get("connectorId") or {}).get("value")
            if v:
                out.add(v)
    return out


def _strings(x):
    if isinstance(x, dict):
        for v in x.values():
            yield from _strings(v)
    elif isinstance(x, list):
        for v in x:
            yield from _strings(v)
    elif isinstance(x, str):
        yield x


def refs(flow, kind):
    return (flow.get("references") or {}).get(kind) or {}


def _prune(x):
    """Drop empty/false/null values so null == false == [] == {} == ''."""
    if isinstance(x, dict):
        d = {k: _prune(v) for k, v in x.items() if k not in STRIPPED_ON_IMPORT}
        return {k: v for k, v in d.items() if v not in (None, False, "", [], {})}
    if isinstance(x, list):
        return [_prune(v) for v in x]
    return x


def _swap_ids(x, idmap):
    if isinstance(x, dict):
        return {k: _swap_ids(v, idmap) for k, v in x.items()}
    if isinstance(x, list):
        return [_swap_ids(v, idmap) for v in x]
    if isinstance(x, str) and x in idmap:
        return idmap[x]
    return x


def normalize(flow):
    """Project-independent view of a flow: IDs -> names, cosmetic/volatile fields dropped."""
    idmap = {v: f"<connector:{k}>" for k, v in refs(flow, "connectors").items()}
    idmap.update({v: f"<role:{k}>" for k, v in refs(flow, "roles").items()})
    tasks = {}
    for tid, t in (flow.get("contents", {}).get("tasks") or {}).items():
        t = {k: v for k, v in t.items() if k != "view"}
        tasks[tid] = t
    contents = dict(flow.get("contents") or {})
    contents["tasks"] = tasks
    meta = {k: v for k, v in (flow.get("metadata") or {}).items() if k not in VOLATILE_METADATA}
    screens = sorted(({"id": s.get("screenId"), "contents": s.get("contents"),
                       "interactions": s.get("interactions")} for s in flow.get("screens") or []),
                     key=lambda s: s["id"] or "")
    return _prune(_swap_ids({"metadata": meta, "contents": contents, "screens": screens}, idmap))


def diff_summary(a, b, limit=6):
    """Short human list of top-level differences between two normalized flows."""
    out = []
    if a.get("metadata") != b.get("metadata"):
        out.append("metadata (name/description/settings)")
    ta, tb = a.get("contents", {}).get("tasks", {}), b.get("contents", {}).get("tasks", {})
    for tid in sorted(set(ta) | set(tb), key=lambda s: (len(s), s)):
        if ta.get(tid) != tb.get(tid):
            name = (tb.get(tid) or ta.get(tid) or {}).get("name", tid)
            state = "added" if tid not in ta else "removed" if tid not in tb else "changed"
            out.append(f"step {tid} \"{name}\" {state}")
    sa = {s["id"]: s for s in a.get("screens", [])}
    sb = {s["id"]: s for s in b.get("screens", [])}
    for sid in sorted(set(sa) | set(sb), key=str):
        if sa.get(sid) != sb.get(sid):
            out.append(f"screen {sid} {'added' if sid not in sa else 'removed' if sid not in sb else 'changed'}")
    if len(out) > limit:
        out = out[:limit] + [f"... and {len(out) - limit} more"]
    return out or ["(start step or other contents)"]


def topo_order(ids, flows):
    """Subflows before the flows that call them (within this deploy)."""
    ordered, seen, visiting = [], set(), set()

    def visit(i):
        if i in seen or i in visiting:
            return
        visiting.add(i)
        for s in sorted(subflows(flows[i])):
            if s in flows:
                visit(s)
        visiting.discard(i)
        seen.add(i)
        ordered.append(i)

    for i in sorted(ids):
        visit(i)
    return ordered


# ----------------------------------------------------------------------------- planning
def plan(args, api):
    d = args.dir.rstrip("/")
    upserts, deletes = set(), set()
    if args.before:
        after = args.after or "HEAD"
        for fid in changed_ids(d, args.before, after):
            (upserts if fid in flow_ids_in(d, after) else deletes).add(fid)
        baseline_ref = args.before
    else:
        upserts = flow_ids_in(d) if args.all else {x.strip() for x in args.flows.split(",") if x.strip()}
        baseline_ref = "HEAD"
    if args.delete:
        deletes |= {x.strip() for x in args.delete.split(",") if x.strip()}

    inv = api.inventory()
    problems, warnings, notes = [], [], []
    new = {}
    for fid in sorted(upserts):
        f = load_flow(d, fid)
        if f is None:
            problems.append(f"`{fid}`: not found under {d}")
            continue
        new[fid] = f

    current = {}  # live target versions we need
    def live(fid):
        if fid not in current:
            current[fid] = api.get_flow(fid) if fid in inv["flow_ids"] else None
        return current[fid]

    skip = set()
    for fid, f in new.items():
        size = len(json.dumps(f).encode())
        if size >= MAX_BYTES:
            problems.append(f"`{fid}`: {size:,} bytes, over the 4 MiB request limit")
        for name in sorted(refs(f, "connectors")):
            if name not in inv["connector_names"]:
                problems.append(f"`{fid}`: connector \"{name}\" does not exist in the target")
        for name in sorted(refs(f, "roles")):
            if name not in inv["role_names"]:
                problems.append(f"`{fid}`: role \"{name}\" does not exist in the target")
        assets = sorted({s for s in _strings(f) if s.startswith("asset:")})
        if assets:
            problems.append(f"`{fid}`: contains {len(assets)} `asset:` reference(s) (e.g. `{assets[0][:60]}`). "
                            "SetFlow stores these as literal text, so images/scripts would break. "
                            "Export the source with `--no-assets`")
        listed = set(refs(f, "connectors").values())
        for cid in sorted(connector_task_ids(f) - listed):
            problems.append(f"`{fid}`: a connector step uses `{cid}`, which is not in the flow's "
                            "references, so it can't be remapped (re-export the flow from its source)")
        for s in sorted(subflows(f)):
            if s in deletes:
                problems.append(f"`{fid}`: calls subflow `{s}`, which this deploy deletes")
            elif s not in inv["flow_ids"] and s not in new:
                problems.append(f"`{fid}`: calls subflow `{s}`, which is not in the target "
                                "and not part of this deploy (promote it too)")

        # drift: is the target still what git last deployed?
        tgt = live(fid)
        if tgt is not None:
            n_tgt, n_new = normalize(tgt), normalize(f)
            if n_tgt == n_new:
                skip.add(fid)
                notes.append(f"`{fid}`: target already matches git, skipped")
                continue
            versions = list(history(d, fid, baseline_ref))
            if not versions:
                msg = (f"`{fid}`: already exists in the target but was never deployed from git "
                       "(created in the console?). Importing would overwrite it")
            elif n_tgt not in versions:
                msg = (f"`{fid}`: changed in the target outside git (console edit?): "
                       + "; ".join(diff_summary(versions[0], n_tgt))
                       + ". Importing would overwrite those changes")
            else:
                msg = None
            if msg:
                (warnings if args.force_drift else problems).append(msg + (" (forced)" if args.force_drift else ""))

    # deletes
    for fid in sorted(deletes):
        if fid not in inv["flow_ids"]:
            notes.append(f"`{fid}`: removed from git and already absent from the target")
            continue
        if not args.allow_delete:
            problems.append(f"`{fid}`: removed from git; deleting it from the target needs allow_delete")
        tgt = live(fid)
        if tgt is not None and not args.force_drift and normalize(tgt) not in list(history(d, fid, baseline_ref)):
            problems.append(f"`{fid}`: marked for delete but changed in the target outside git "
                            "(console edit?); use force to delete anyway")
    # nothing left in the target may still call a deleted flow
    if deletes:
        for fid in sorted(inv["flow_ids"] - deletes):
            f = new.get(fid) or live(fid)
            for s in sorted(subflows(f or {}) & deletes):
                problems.append(f"`{s}` can't be deleted: target flow `{fid}` still calls it as a subflow")

    to_import = [i for i in topo_order(set(new) - skip, new)]
    to_delete = sorted(x for x in deletes if x in inv["flow_ids"])
    return {"import": to_import, "delete": to_delete, "flows": new, "inv": inv,
            "problems": problems, "warnings": warnings, "notes": notes}


def report(p, title, outcome=None):
    lines = [f"## {title}", ""]
    lines.append("**Import (in order):** " + (", ".join(f"`{i}`" for i in p["import"]) or "none"))
    lines.append("")
    lines.append("**Delete:** " + (", ".join(f"`{i}`" for i in p["delete"]) or "none"))
    for head, key in (("❌ Problems — nothing was written", "problems"), ("⚠️ Warnings", "warnings"), ("Notes", "notes")):
        if p[key]:
            lines += ["", f"### {head}"] + [f"- {m}" for m in p[key]]
    if outcome:
        lines += ["", outcome]
    text = "\n".join(lines) + "\n"
    print(text)
    s = os.environ.get("GITHUB_STEP_SUMMARY")
    if s:
        with open(s, "a") as f:
            f.write(text)


def apply(p, api):
    done = []
    for fid in p["import"]:
        api.set_flow(p["flows"][fid])
        stored = api.get_flow(fid) or {}
        bad = connector_task_ids(stored) - p["inv"]["connector_ids"]
        if bad:
            return done, f"❌ `{fid}` imported but still points at unknown connector(s) {sorted(bad)}"
        done.append(fid)
    for fid in p["delete"]:
        api.delete_flow(fid)
        done.append(f"-{fid}")
    return done, None


# ----------------------------------------------------------------------------- stage command
def stage(args):
    """Step 1 (open PR): copy flows into the managed dir, either from a source
    snapshot export (--source-snapshot, e.g. Dev -> UAT) or from another managed dir
    in git (--source-dir, e.g. flows/staging -> flows/production, so Prod gets exactly
    what was reviewed and deployed to UAT).

    - a selected flow that no longer exists in the source is staged as a DELETE
      (its folder is removed) when --allow-delete is set, otherwise it's an error
    - --all mirrors the source; with --allow-delete, managed flows that are gone
      from the source are removed too
    - subflows (and their subflows, recursively) per --subflows:
        missing  add the ones not managed in --dir yet (default)
        all      also refresh managed ones to the source version
        none     never add; only warn about ones the deploy may not find
    """
    import shutil
    if bool(args.source_snapshot) == bool(args.source_dir):
        sys.exit("stage: pass exactly one of --source-snapshot or --source-dir")
    src = args.source_dir.rstrip("/") if args.source_dir else os.path.join(args.source_snapshot, "flows")
    d = args.dir.rstrip("/")
    if os.path.abspath(src) == os.path.abspath(d):
        sys.exit("stage: source and --dir are the same directory")
    os.makedirs(d, exist_ok=True)
    in_src = {x for x in os.listdir(src) if os.path.isdir(os.path.join(src, x))}
    managed = flow_ids_in(d)
    if args.all:
        wanted = set(in_src)
        gone = managed - in_src
    else:
        wanted = {x.strip() for x in args.flows.split(",") if x.strip()}
        gone = wanted - in_src
        wanted -= gone
    log, errors, warnings = [], [], []
    mode = getattr(args, "subflows", "missing") or "missing"
    for fid in sorted(gone):
        if fid not in managed:
            errors.append(f"`{fid}` is not in the source project and not managed here")
        elif not args.allow_delete:
            errors.append(f"`{fid}` was deleted in the source; re-run with allow_delete to stage its deletion")
        else:
            shutil.rmtree(os.path.join(d, fid))
            log.append(f"- `{fid}`: **deleted** (gone from source)")
    queue, staged = sorted(wanted), set()
    while queue:
        fid = queue.pop(0)
        if fid in staged:
            continue
        dst = os.path.join(d, fid)
        shutil.rmtree(dst, ignore_errors=True)
        shutil.copytree(os.path.join(src, fid), dst)
        staged.add(fid)
        log.append(f"- `{fid}`" + ("" if fid in wanted else " (added automatically: subflow of a staged flow)"))
        for s in sorted(subflows(convert(dst))):
            if s in staged or s in wanted:
                continue
            if mode == "none":
                if s not in managed:
                    warnings.append(f"`{fid}` calls subflow `{s}`, which isn't in this PR or in `{d}/`; "
                                    "the deploy fails unless it already exists in the target")
                continue
            if s in managed and mode == "missing":
                continue
            if s in in_src:
                queue.append(s)
            elif s not in managed:
                errors.append(f"`{fid}` calls subflow `{s}`, which doesn't exist in the source")
    text = "### Staged flows\n" + ("\n".join(log) or "- none") + "\n"
    if warnings:
        text += "\n### ⚠️ Warnings\n" + "\n".join(f"- {w}" for w in warnings) + "\n"
    if errors:
        text += "\n### ❌ Problems\n" + "\n".join(f"- {e}" for e in errors) + "\n"
    print(text)
    if args.out:
        with open(args.out, "w") as f:
            f.write(text)
    return 2 if errors else 0


# ----------------------------------------------------------------------------- drift command
def drift(args, api):
    d = args.dir.rstrip("/")
    ids = flow_ids_in(d) if not args.flows else {x.strip() for x in args.flows.split(",") if x.strip()}
    inv = api.inventory()
    rows, drifted = [], 0
    for fid in sorted(ids):
        g = load_flow(d, fid)
        t = api.get_flow(fid) if fid in inv["flow_ids"] else None
        if g is None:
            rows.append(f"- `{fid}`: not in git")
        elif t is None:
            rows.append(f"- `{fid}`: in git, missing from target")
            drifted += 1
        elif normalize(g) != normalize(t):
            rows.append(f"- `{fid}`: **differs** — " + "; ".join(diff_summary(normalize(g), normalize(t))))
            drifted += 1
        else:
            rows.append(f"- `{fid}`: in sync")
    unmanaged = sorted(inv["flow_ids"] - flow_ids_in(d))
    text = f"## Drift: `{d}` vs target\n\n" + "\n".join(rows) + "\n"
    if args.show_unmanaged and unmanaged:
        text += "\n**In target but not managed in git:** " + ", ".join(f"`{u}`" for u in unmanaged) + "\n"
    print(text)
    s = os.environ.get("GITHUB_STEP_SUMMARY")
    if s:
        with open(s, "a") as f:
            f.write(text)
    return drifted


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["plan", "apply", "drift", "stage"])
    ap.add_argument("--project")
    ap.add_argument("--source-snapshot", help="stage: path of a `descope project snapshot export`")
    ap.add_argument("--source-dir", help="stage: another managed flows dir in git, e.g. flows/staging")
    ap.add_argument("--subflows", choices=["missing", "all", "none"], default="missing",
                    help="stage: which called subflows to include (default: missing)")
    ap.add_argument("--out", help="stage: write the markdown log here")
    ap.add_argument("--dir", required=True, help="managed flows dir, e.g. flows/production")
    ap.add_argument("--before")
    ap.add_argument("--after")
    ap.add_argument("--flows", default="")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--delete", default="", help="extra flow ids to delete (needs --allow-delete)")
    ap.add_argument("--allow-delete", action="store_true")
    ap.add_argument("--force-drift", action="store_true", help="overwrite target-side changes")
    ap.add_argument("--show-unmanaged", action="store_true")
    ap.add_argument("--fail-on-drift", action="store_true", help="drift: exit 1 if anything differs")
    a = ap.parse_args()
    if a.command == "stage":
        sys.exit(stage(a))
    if not a.project:
        sys.exit("--project is required")
    key = os.environ.get("DESCOPE_MANAGEMENT_KEY") or sys.exit("DESCOPE_MANAGEMENT_KEY is required")
    api = Api(a.project, os.environ.get("DESCOPE_BASE_URL", "https://api.descope.com"), key)

    if a.command == "drift":
        sys.exit(1 if drift(a, api) and a.fail_on_drift else 0)
    if not (a.before or a.flows or a.all or a.delete):
        sys.exit("choose flows with --before/--after, --flows, --all or --delete")
    p = plan(a, api)
    if p["problems"]:
        report(p, f"Flow deploy plan → `{a.project}`", "Fix the problems above and re-run.")
        sys.exit(2)
    if a.command == "plan":
        report(p, f"Flow deploy plan → `{a.project}`", "✅ Plan OK (nothing written).")
        return
    done, err = apply(p, api)
    report(p, f"Flow deploy → `{a.project}`",
           err + f"\n\nAlready applied before the failure: {done or 'none'}" if err
           else f"✅ Applied: {', '.join(f'`{x}`' for x in done) or 'nothing to do'}")
    sys.exit(1 if err else 0)


if __name__ == "__main__":
    main()
