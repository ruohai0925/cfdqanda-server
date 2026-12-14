#!/usr/bin/env python
"""Dry-run harness for step-by-step controlled mode (v2). No Supabase at all.

Drives the real state machine (step_pipeline.advance) end to end with an
in-memory "simulations" row and a local directory standing in for Storage,
using real OpenFOAM and pyvista. The API's confirm/revise calls and the
worker's checkpoint wake-up are mimicked here exactly as the contract (§4)
describes them: confirm sets pipeline_state.confirmed, revise sets
pipeline_state.pending_action; the bound worker clears `confirmed`, sets
status=running and calls advance().

Run it inside a worker-like container (OpenFOAM 10 + pyvista + xvfb-run), e.g.

  docker run --rm --network none -u $(id -u):$(id -g) -e HOME=/tmp \
    -v $PWD:/srv:ro -v /path/to/cases:/cases:ro -v /path/to/out:/out \
    --entrypoint "" cfdqanda-worker:stepdev bash -c \
    "source /opt/openfoam10/etc/bashrc; source /opt/conda/etc/profile.d/conda.sh; conda activate FoamAgent; \
     python /srv/scripts/step_mode_dryrun.py cylinder --case /cases/work870 --out /out/cyl"

Scenarios
  cylinder  start from an existing case without mesh/results: mesh -> mesh_review ->
            setup_review -> short solver run -> default images -> one plot request ->
            completed. --end-time shortens the run (default 0.0005 s).
  viz       start from a solved case: default images -> one plot request -> completed.

Model calls are off by default (plot requests are answered by --canned-spec).
  --llm-mesh-revise TEXT   one real apply_fixes on the mesh (Foam-Agent in-process)
  --llm-viz                translate --viz-request with a real model call (step_llm.py)
These need Foam-Agent importable (FOAM_AGENT_DIR) and provider credentials in
the environment (e.g. CODEX_HOME + FOAMAGENT_MODEL_PROVIDER=openai-codex), and network.
"""

import argparse
import copy
import json
import os
import shutil
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SERVER_DIR = os.path.dirname(HERE)
sys.path.insert(0, SERVER_DIR)

import step_pipeline  # noqa: E402
import step_views  # noqa: E402


# ---------------------------------------------------------------------------
# In-memory DB + local storage runtime
# ---------------------------------------------------------------------------

class MemoryDB:
    def __init__(self):
        self.rows = {}
        self.writes = []

    def insert(self, row):
        self.rows[row["id"]] = copy.deepcopy(row)

    def update(self, job_id, fields):
        self.writes.append((job_id, copy.deepcopy(fields)))
        self.rows[job_id].update(copy.deepcopy(fields))

    def get(self, job_id):
        row = self.rows.get(job_id)
        return copy.deepcopy(row) if row is not None else None


class LocalRuntime:
    """step_pipeline runtime backed by MemoryDB and a local 'storage' directory."""

    def __init__(self, db, work_root, storage_root, timeout=3600, mcp_impl=None, llm_impl=None,
                 verbose=True):
        self.db = db
        self.work_root = work_root
        self.storage_root = storage_root
        self.timeout = timeout
        self.mcp_impl = mcp_impl
        self.llm_impl = llm_impl
        self.verbose = verbose
        self.calls = []
        os.makedirs(work_root, exist_ok=True)
        os.makedirs(storage_root, exist_ok=True)

    def update(self, job_id, fields):
        self.db.update(job_id, fields)

    def read(self, job_id):
        return self.db.get(job_id)

    def job_dir(self, job):
        d = os.path.join(self.work_root, "jobs", str(job["id"]))
        os.makedirs(d, exist_ok=True)
        return d

    def prepare_case(self, job, case_dir):
        return case_dir

    def upload_file(self, local_path, storage_path, content_type):
        dst = os.path.join(self.storage_root, storage_path)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(local_path, dst)

    def upload_case(self, job, case_dir):
        base = f"public/{job['user_id']}/{job['id']}"
        n, total = 0, 0
        for root, dirs, files in os.walk(case_dir):
            for name in files:
                src = os.path.join(root, name)
                rel = os.path.relpath(src, case_dir)
                dst = os.path.join(self.storage_root, base, rel)
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                shutil.copy2(src, dst)
                n += 1
                total += os.path.getsize(src)
        return {"storage_base_path": base, "file_tree": None,
                "upload_stats": {"uploaded": n, "failed": 0, "total_bytes": total}}

    def mcp(self, tool, **kwargs):
        self.calls.append(("mcp", tool, kwargs))
        if not self.mcp_impl:
            raise RuntimeError(f"MCP tool '{tool}' is not available in this dry run")
        return self.mcp_impl(tool, **kwargs)

    def llm(self, system, user):
        self.calls.append(("llm", system, user))
        if not self.llm_impl:
            raise RuntimeError("no model in this dry run")
        return self.llm_impl(system, user)

    def run_script(self, command, cwd, log_path, job_id, timeout):
        self.calls.append(("run", command))
        t0 = time.time()
        with open(log_path, "w") as log:
            proc = subprocess.Popen(["bash", "-c", command], cwd=cwd, stdout=log, stderr=log,
                                    start_new_session=True)
            try:
                rc = proc.wait(timeout=timeout)
                timed_out = False
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, 9)
                rc, timed_out = None, True
        self.log(job_id, "run", f"{command.split('&&')[-1].strip()} -> rc={rc} ({time.time() - t0:.1f} s)")
        return rc, False, timed_out, False

    def render(self, command, case, out_dir, spec=None):
        t0 = time.time()
        payload = step_pipeline.render_subprocess(command, case, out_dir, spec)
        self.log(None, "render", f"{command} ok={payload.get('ok')} ({time.time() - t0:.1f} s)")
        return payload

    def cancel(self, job, case_dir):
        self.db.update(job["id"], {"status": "cancelled"})

    def complete(self, job, case_dir, final_state):
        result = self.upload_case(job, case_dir)
        self.db.update(job["id"], {"status": "completed", "pipeline_stage": "completed",
                                   "pipeline_state": copy.deepcopy(final_state), "result_data": result})

    def log(self, job_id, stage, message):
        if self.verbose:
            print(f"  [{stage}] {message}", flush=True)

    def job_timeout(self, job):
        return self.timeout

    def explain_error(self, exc):
        return str(exc)[:500]


# ---------------------------------------------------------------------------
# API + bound-worker mimicry (contract §4)
# ---------------------------------------------------------------------------

def api_confirm(db, job_id, comment=""):
    row = db.get(job_id)
    assert row["status"] == "checkpoint", row["status"]
    ps = row["pipeline_state"]
    ps.setdefault("stage_feedback", []).append(
        {"stage": row["pipeline_stage"], "action": "confirm", "comment": comment, "timestamp": step_pipeline.now_iso()})
    ps["confirmed"] = True
    db.update(job_id, {"pipeline_state": ps})


def api_revise(db, job_id, comment):
    row = db.get(job_id)
    assert row["status"] == "checkpoint" and row["pipeline_stage"] in step_pipeline.REVISABLE_STAGES
    ps = row["pipeline_state"]
    now = step_pipeline.now_iso()
    ps.setdefault("stage_feedback", []).append(
        {"stage": row["pipeline_stage"], "action": "revise", "comment": comment, "timestamp": now})
    ps["pending_action"] = {"type": "revise", "comment": comment, "at": now}
    db.update(job_id, {"pipeline_state": ps})


def worker_resume(db, rt, job_id):
    """What worker._poll_bound_pipeline_job + _handle_controlled_pipeline do for a v2 job."""
    row = db.get(job_id)
    ps = row["pipeline_state"]
    if row["status"] == "checkpoint" and (ps.get("confirmed") or ps.get("pending_action")):
        ps.pop("confirmed", None)
        ps.pop("confirmed_at", None)
        db.update(job_id, {"status": "running", "pipeline_state": ps})
        row = db.get(job_id)
    step_pipeline.advance(row, row["pipeline_state"], rt)
    return db.get(job_id)


# ---------------------------------------------------------------------------
# Optional real model plumbing
# ---------------------------------------------------------------------------

def foam_agent_inprocess(foam_agent_dir):
    """MCP tools called in-process (same Foam-Agent functions the MCP server wraps)."""
    sys.path[:0] = [os.path.join(foam_agent_dir, "src"), foam_agent_dir]
    from src.mcp import fastmcp_server as fms

    def notify(*a):
        print("    [foam-agent]", *[str(x)[:160] for x in a], flush=True)

    def call(tool, **kw):
        if tool == "apply_fixes":
            res = fms._apply_fixes(fms.ApplyFixesRequest(**kw), notify)
        elif tool == "plan":
            res = fms._plan(fms.PlanRequest(**kw), notify)
        elif tool == "input_writer":
            res = fms._input_writer(fms.GenerateFilesRequest(**kw), notify)
        else:
            raise RuntimeError(f"tool {tool} not wired in the dry run")
        return res.model_dump() if hasattr(res, "model_dump") else dict(res)
    return call


def canned_apply_fixes(tool, **kw):
    """No-model stand-in for apply_fixes at run_failed: the edit a student would ask for
    on the #870 case (OpenFOAM 10 renamed the sample set type 'uniform' to 'lineUniform')."""
    if tool != "apply_fixes":
        raise RuntimeError(f"tool {tool} is not available without a model")
    import re
    case = kw["case_dir"]
    updated = []
    for rel in ("system/sample", "system/controlDict"):
        path = os.path.join(case, rel)
        if not os.path.isfile(path):
            continue
        with open(path) as f:
            text = f.read()
        new = re.sub(r"(\btype\s+)uniform;", r"\1lineUniform;", text)
        if new != text:
            with open(path, "w") as f:
                f.write(new)
            updated.append(path)
    print(f"    [canned apply_fixes] error_logs={len(kw.get('error_logs') or [])} updated={updated}", flush=True)
    return {"updated_files": updated, "status": "ok" if updated else "no_changes"}


def step_llm_subprocess(foam_agent_dir):
    """Plot-spec translation through the production helper script (step_llm.py)."""
    import tempfile

    def call(system, user):
        with tempfile.TemporaryDirectory() as tmp:
            req, res = os.path.join(tmp, "req.json"), os.path.join(tmp, "res.json")
            with open(req, "w") as f:
                json.dump({"system": system, "user": user}, f)
            env = dict(os.environ, FOAM_AGENT_DIR=foam_agent_dir)
            subprocess.run([sys.executable, os.path.join(SERVER_DIR, "step_llm.py"), req, res],
                           cwd=foam_agent_dir, env=env, timeout=300, check=False)
            with open(res) as f:
                out = json.load(f)
        if not out.get("ok"):
            raise RuntimeError(out.get("error"))
        print(f"    [llm] {out['text'][:300]}", flush=True)
        return out["text"]
    return call


# ---------------------------------------------------------------------------
# Scenarios
# ---------------------------------------------------------------------------

def summarize(row):
    ps = row.get("pipeline_state") or {}
    out = {"status": row["status"], "pipeline_stage": row["pipeline_stage"], "steps": {}}
    for step, st in (ps.get("steps") or {}).items():
        s = {k: v for k, v in st.items() if k not in ("conditions", "schemes", "physical", "quality")}
        if "quality" in st:
            q = st["quality"]
            s["quality"] = {k: q.get(k) for k in ("cells", "verdict", "non_orthogonality_max",
                                                    "skewness_max", "aspect_ratio_max", "checks_failed")}
        if "conditions" in st:
            s["conditions"] = {f: {p: c.get("type") for p, c in v.get("patches", {}).items()}
                               for f, v in st["conditions"].items()}
            s["control"] = st.get("control")
        if s.get("error"):
            s["error"] = s["error"][:400]
        out["steps"][step] = s
    out["history"] = [{k: (v[:200] + "..." if isinstance(v, str) and len(v) > 200 else v)
                       for k, v in h.items() if k != "images"} for h in ps.get("history", [])]
    return out


def last_revision(row):
    revs = [h for h in row["pipeline_state"]["history"] if h.get("action") == "revise"]
    return revs[-1] if revs else {}


def show(label, row):
    print(f"\n=== {label}: status={row['status']} stage={row['pipeline_stage']}", flush=True)
    print(json.dumps(summarize(row), indent=1, ensure_ascii=False, default=str), flush=True)


def _copy_case(src, dst, keep_times=(), keep_mesh=False):
    if os.path.exists(dst):
        shutil.rmtree(dst)
    os.makedirs(dst)
    keep = {"0", "constant", "system", "Allmesh", "Allrun"} | set(keep_times)
    for name in os.listdir(src):
        if name in keep:
            s, d = os.path.join(src, name), os.path.join(dst, name)
            shutil.copytree(s, d) if os.path.isdir(s) else shutil.copy2(s, d)
    if not keep_mesh:
        poly = os.path.join(dst, "constant", "polyMesh")
        if os.path.isdir(poly):
            for n in os.listdir(poly):
                if n != "blockMeshDict":
                    os.remove(os.path.join(poly, n))
    for extra in ("system/fvSchemes.orig", "system/fvSchemes.vanleer"):
        p = os.path.join(dst, extra)
        if os.path.exists(p):
            os.remove(p)


def _set_end_time(case, end_time):
    path = os.path.join(case, "system", "controlDict")
    import re
    with open(path) as f:
        text = f.read()
    text = re.sub(r"(\nendTime\s+)[^;]+;", rf"\g<1>{end_time};", text)
    text = re.sub(r"(\nwriteInterval\s+)[^;]+;", rf"\g<1>{end_time};", text)
    with open(path, "w") as f:
        f.write(text)


def new_job(db, job_id, case_dir, stage=None, steps=None):
    ps = step_pipeline.initial_state()
    ps["case_dir"] = case_dir
    ps["augmented_prompt"] = "dry run"
    if steps:
        ps["steps"] = steps
    db.insert({"id": job_id, "user_id": "dryrun-user", "prompt": "dry run", "status": "running",
               "pipeline_mode": "controlled", "pipeline_stage": stage, "pipeline_state": ps})


def scenario_cylinder(args, rt, db):
    case = os.path.join(args.out, "case")
    _copy_case(args.case, case)
    _set_end_time(case, args.end_time)
    job_id = 1
    new_job(db, job_id, case)
    row = worker_resume(db, rt, job_id)
    show("after mesh step", row)
    assert row["pipeline_stage"] == "mesh_review", row["pipeline_stage"]
    if args.llm_mesh_revise:
        api_revise(db, job_id, args.llm_mesh_revise)
        row = worker_resume(db, rt, job_id)
        show("after mesh revision", row)
        print("\n--- revision diff ---\n" + last_revision(row).get("diff", "")[:3000])
    api_confirm(db, job_id, "mesh looks fine")
    row = worker_resume(db, rt, job_id)
    show("after mesh approve (setup view)", row)
    assert row["pipeline_stage"] == "setup_review"
    api_confirm(db, job_id)
    row = worker_resume(db, rt, job_id)
    show("after setup approve (run + default viz)", row)
    if row["pipeline_stage"] == "run_failed":
        # Always the canned fix here, so this branch never spends model quota.
        real_mcp, rt.mcp_impl = rt.mcp_impl, canned_apply_fixes
        api_revise(db, job_id, args.run_fix_request)
        row = worker_resume(db, rt, job_id)
        rt.mcp_impl = real_mcp
        show("after run_failed revision (re-run + default viz)", row)
        print("\n--- revision diff ---\n" + last_revision(row).get("diff", "")[:3000])
        if row["pipeline_stage"] == "run_failed":
            return row
    return viz_request_and_finish(args, rt, db, job_id, row)


def viz_request_and_finish(args, rt, db, job_id, row):
    assert row["pipeline_stage"] == "viz_review", row["pipeline_stage"]
    api_revise(db, job_id, args.viz_request)
    row = worker_resume(db, rt, job_id)
    show("after plot request", row)
    if args.bad_request:
        api_revise(db, job_id, args.bad_request)
        row = worker_resume(db, rt, job_id)
        show("after unusable plot request", row)
    api_confirm(db, job_id, "done")
    row = worker_resume(db, rt, job_id)
    show("final", row)
    return row


def scenario_viz(args, rt, db):
    case = os.path.join(args.out, "case")
    latest = step_views.time_dirs(args.case)[-1]
    _copy_case(args.case, case, keep_times=(latest,), keep_mesh=True)
    with open(os.path.join(args.case, "log.checkMesh")) as f:
        quality = step_views.mesh_quality(f.read())
    job_id = 2
    new_job(db, job_id, case, stage="step_visualizing",
            steps={"mesh": {"iteration": 1, "status": "approved", "quality": quality},
                   "setup": {"iteration": 1, "status": "approved"},
                   "run": {"iteration": 1, "status": "done", "last_time": latest}})
    row = worker_resume(db, rt, job_id)
    show("after default viz", row)
    return viz_request_and_finish(args, rt, db, job_id, row)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("scenario", choices=["cylinder", "viz"])
    ap.add_argument("--case", required=True, help="source case (read-only; copied)")
    ap.add_argument("--out", required=True, help="work + storage output directory")
    ap.add_argument("--end-time", default="0.0005", help="cylinder: shortened endTime for the run")
    ap.add_argument("--timeout", type=int, default=1800)
    ap.add_argument("--viz-request", default="20 Mach-number isolines near the cylinder")
    ap.add_argument("--canned-spec", default='{"field": "Ma", "kind": "isolines", "levels": 20, '
                                             '"region": [-1.5, 1.5, -1.5, 1.5]}',
                    help="model answer used for --viz-request when --llm-viz is off")
    ap.add_argument("--bad-request", default=None,
                    help="optional second plot request answered with an unusable spec (no model)")
    ap.add_argument("--run-fix-request", default="The sample function fails: in OpenFOAM 10 the set type "
                    "'uniform' is called 'lineUniform'. Fix system/sample.",
                    help="student comment used if the run fails (always answered by a canned apply_fixes)")
    ap.add_argument("--llm-mesh-revise", default=None, help="real apply_fixes with this comment")
    ap.add_argument("--llm-viz", action="store_true", help="translate --viz-request with a real model")
    ap.add_argument("--foam-agent-dir", default=os.environ.get("FOAM_AGENT_DIR", "/home/openfoam/Foam-Agent"))
    args = ap.parse_args(argv)

    os.makedirs(args.out, exist_ok=True)
    db = MemoryDB()

    def canned_llm(system, user):
        if args.bad_request and "Student's request:\n" + args.bad_request in user:
            return '{"field": "vorticity", "kind": "streamlines"}'
        return args.canned_spec

    mcp_impl = foam_agent_inprocess(args.foam_agent_dir) if args.llm_mesh_revise else None
    llm_impl = step_llm_subprocess(args.foam_agent_dir) if args.llm_viz else canned_llm
    rt = LocalRuntime(db, os.path.join(args.out, "work"), os.path.join(args.out, "storage"),
                      timeout=args.timeout, mcp_impl=mcp_impl, llm_impl=llm_impl)
    t0 = time.time()
    row = scenario_cylinder(args, rt, db) if args.scenario == "cylinder" else scenario_viz(args, rt, db)
    with open(os.path.join(args.out, "final_row.json"), "w") as f:
        json.dump(row, f, indent=1, ensure_ascii=False, default=str)
    images = sorted(os.path.relpath(os.path.join(r, n), rt.storage_root)
                    for r, _, files in os.walk(rt.storage_root) for n in files
                    if "/step/" in os.path.join(r, n))
    print(f"\n=== step images in storage ({len(images)}):")
    for p in images:
        print("  ", p, os.path.getsize(os.path.join(rt.storage_root, p)), "bytes")
    model_calls = [c[1] if c[0] == "mcp" else "llm" for c in rt.calls if c[0] in ("mcp", "llm")]
    print(f"model calls: {len(model_calls)} {model_calls}; wall time {time.time() - t0:.0f} s; "
          f"final status={row['status']} stage={row['pipeline_stage']}")
    return 0 if row["status"] in ("completed", "checkpoint") else 1


if __name__ == "__main__":
    sys.exit(main())
