"""Step-by-step controlled mode (v2): the state machine.

Contract: docs/active/step-mode-contract.md (stages §2, pipeline_state §3,
actions §4, revision scopes §5). Entered from worker._handle_controlled_pipeline
only when pipeline_state["version"] == 2; v1 controlled mode and auto mode never
reach this module.

    step_generating -> step_meshing -> mesh_review -(approve)-> setup_review
      -(approve)-> step_running -> step_visualizing -> viz_review -(approve)-> completed

    any review -(revise)-> step_revising -> the same review (a mesh revision re-meshes)
    step_running failure -> run_failed -(revise)-> step_revising -> step_running

A failed mesh is never retried automatically: it goes to mesh_review with
steps.mesh.error so the student decides. Only generation and revisions call a
model; every view (quality table, conditions, images) is computed by
step_views.py.

All I/O goes through a runtime object (`rt`) so the same code runs in the
worker (Supabase + Foam-Agent MCP) and in scripts/step_mode_dryrun.py (in-memory
DB, local "storage"). The runtime provides:

    rt.update(job_id, fields)            write columns of the simulations row
    rt.read(job_id) -> row | None        read the row (status, pipeline_state)
    rt.job_dir(job) -> path              scratch dir for this job (step images)
    rt.prepare_case(job, case_dir) -> case_dir   post-process input_writer output
    rt.upload_file(local, storage_path, content_type)
    rt.upload_case(job, case_dir) -> result_data dict (storage_base_path, file_tree, upload_stats)
    rt.mcp(tool, **kwargs) -> dict       Foam-Agent MCP tool call (plan, input_writer, apply_fixes)
    rt.llm(system, user) -> str          one plain-text model call (plot spec translation)
    rt.run_script(command, cwd, log_path, job_id, timeout) -> (rc, cancelled, timed_out, disk_exceeded)
    rt.render(command, case, out_dir, spec=None) -> renderer payload (see step_views CLI)
    rt.cancel(job, case_dir)             mark the job cancelled (after uploading what exists)
    rt.complete(job, case_dir, final_state)
    rt.log(job_id, stage, message)
    rt.job_timeout(job) -> seconds
    rt.explain_error(exc) -> str         readable message for a failed model call
"""

import difflib
import fnmatch
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
from datetime import datetime, timezone

import step_views

logger = logging.getLogger(__name__)

VERSION = 2
ACTIVE_CHECKPOINTS = ["mesh_review", "setup_review", "viz_review"]
REVIEW_STAGES = {"mesh_review": "mesh", "setup_review": "setup", "run_failed": "run", "viz_review": "viz"}
REVISABLE_STAGES = tuple(REVIEW_STAGES)
DIFF_LIMIT_BYTES = 20 * 1024
ERROR_TAIL_CHARS = 6000
MESH_TIMEOUT = int(os.environ.get("STEP_MESH_TIMEOUT", "1800"))

# Contract §5: prepended to the student's words before apply_fixes.
REVISE_SCOPE = {
    "mesh": (
        "[PLATFORM SCOPE] This is a revision of the MESH step only. Change only mesh-related files "
        "(system/blockMeshDict, system/snappyHexMeshDict, system/surfaceFeaturesDict, "
        "system/extrudeMeshDict, system/topoSetDict, Allmesh and geometry files). Keep every patch "
        "name unchanged; if a patch name really must change, update all files in 0/ to match. "
        "Do not change physical properties, boundary or initial conditions, solver settings or Allrun."
    ),
    "setup": (
        "[PLATFORM SCOPE] This is a revision of the SETUP step (boundary and initial conditions, "
        "physical properties, run controls, numerical schemes). Change only files in 0/, constant/ "
        "(never constant/polyMesh) and system/controlDict, system/fvSchemes, system/fvSolution. "
        "Do not change the mesh or any mesh-related file."
    ),
    "run": (
        "[PLATFORM SCOPE] The solver run failed. You may change any case file needed to fix the "
        "failure as the student describes."
    ),
}

MESH_FILE_PATTERNS = (
    "Allmesh", "generate_mesh.py", "*.msh",
    "system/blockMeshDict", "system/snappyHexMeshDict", "system/surfaceFeaturesDict",
    "system/surfaceFeatureExtractDict", "system/extrudeMeshDict", "system/topoSetDict",
    "system/createPatchDict", "system/refineMeshDict", "system/mirrorMeshDict",
    "system/meshQualityDict", "constant/polyMesh/blockMeshDict",
    "constant/triSurface/*", "constant/geometry/*",
)

SPEC_SYSTEM_PROMPT = """You turn a student's plotting request for a finished OpenFOAM simulation into ONE JSON object for a fixed plotting program. Reply with the JSON object only: no prose, no code fences.

Schema:
{"field": str, "kind": "contour" | "isolines" | "line" | "surface",
 "levels": int (2-100, optional), "region": [x0, x1, y0, y1] (optional zoom box),
 "line": [[x0, y0], [x1, y1]] (required when kind is "line"),
 "time": "latest" or a number (default "latest"), "cmap": str (optional colour map, e.g. turbo, viridis, coolwarm, jet),
 "patch": str (optional wall patch name, only for kind "surface")}

Kinds: contour = filled colour map on the mid-plane; isolines = contour lines; line = the field sampled along a straight line, drawn as an x-y plot; surface = the field along a wall patch (e.g. pressure around a body), drawn as an x-y plot against the angle from the upstream stagnation point.

Rules: use only field names from the list you are given (Ma is the Mach number; U is the velocity, plotted as its magnitude; Ux, Uy, Uz are its components). Coordinates are in the case's length unit and must lie inside the domain bounds you are given. If the request cannot be done with this program (streamlines, animations, 3D views, a field the case does not have, changing the simulation, ...), reply {"error": "<one short sentence explaining why, in the student's language>"}."""


class _Stop(Exception):
    """The job reached a terminal state (e.g. cancelled) inside a step."""


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def initial_state():
    """pipeline_state written by the API when step_mode is requested (contract §1)."""
    return {"version": VERSION, "active_checkpoints": list(ACTIVE_CHECKPOINTS), "steps": {}, "history": []}


def is_v2(pipeline_state):
    return isinstance(pipeline_state, dict) and pipeline_state.get("version") == VERSION


# What the job was doing at each stage, for failure messages ("... stopped while <text>").
STAGE_ACTIVITY = {
    "step_generating": "generating the case files",
    "step_meshing": "generating the mesh",
    "mesh_review": "applying the mesh review",
    "setup_review": "applying the setup review",
    "step_running": "running the solver",
    "run_failed": "handling the failed run",
    "step_visualizing": "rendering the result plots",
    "viz_review": "applying the plot review",
}


def failure_message(stage, ps, err):
    """Error text for a step-mode job that stopped on an unexpected exception."""
    if stage == "step_revising":
        step = (ps or {}).get("revise_step")
        activity = f"revising the {step} step" if step else "applying a revision"
    elif stage is None:
        activity = "starting"
    else:
        activity = STAGE_ACTIVITY.get(stage, f"at stage {stage}")
    return f"Step-by-step mode stopped while {activity}: {err}"


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def advance(job, ps, rt):
    """Run the state machine from the job's current stage until the next checkpoint or the end."""
    ps.setdefault("version", VERSION)
    ps.setdefault("steps", {})
    ps.setdefault("history", [])
    ps.setdefault("active_checkpoints", list(ACTIVE_CHECKPOINTS))
    stage = job.get("pipeline_stage")
    action = ps.pop("pending_action", None)
    try:
        if stage in (None, "step_generating"):
            _generate(job, ps, rt)
        elif stage == "step_meshing":
            _mesh_to_review(job, ps, rt)
        elif stage == "step_running":
            _run(job, ps, rt, ps["steps"].get("run", {}).get("iteration", 1))
        elif stage == "step_visualizing":
            _viz_default(job, ps, rt)
        elif stage == "step_revising":
            step = ps.get("revise_step") or "mesh"
            if action and action.get("type") == "revise":
                _revise(job, ps, rt, step, action.get("comment", ""))
            else:
                _resume_after_interrupted_revise(job, ps, rt, step)
        elif stage in REVIEW_STAGES:
            step = REVIEW_STAGES[stage]
            if action and action.get("type") == "revise":
                _revise(job, ps, rt, step, action.get("comment", ""))
            else:
                _approve(job, ps, rt, stage, step)
        else:
            raise ValueError(f"Unknown step-mode pipeline_stage: {stage}")
    except _Stop:
        logger.info(f"Job {job['id']}: step pipeline stopped (terminal state)")


# ---------------------------------------------------------------------------
# DB helpers
# ---------------------------------------------------------------------------

def _set(job, ps, rt, stage, status, extra=None):
    fields = {"status": status, "pipeline_stage": stage, "pipeline_state": ps}
    if extra:
        fields.update(extra)
    rt.update(job["id"], fields)
    job["pipeline_stage"] = stage


def _check_cancelled(job, rt):
    row = rt.read(job["id"])
    if row and row.get("status") in ("cancelled", "failed", "completed"):
        raise _Stop()


def _checkpoint(job, ps, rt, stage, upload_case=True):
    _check_cancelled(job, rt)
    extra = None
    if upload_case and ps.get("case_dir") and os.path.isdir(ps["case_dir"]):
        try:
            extra = {"result_data": rt.upload_case(job, ps["case_dir"])}
        except Exception as e:  # browsing files is a convenience; the review still works
            logger.warning(f"Job {job['id']}: case upload at {stage} failed: {e}")
    _set(job, ps, rt, stage, "checkpoint", extra)
    rt.log(job["id"], "step", f"checkpoint {stage}")


def _history(ps, **entry):
    entry.setdefault("at", now_iso())
    ps["history"].append(entry)
    return entry


def _generated_entry(ps, step):
    for h in ps["history"]:
        if h.get("step") == step and h.get("action") == "generated":
            return h
    return None


def _confirm_comment(ps, stage):
    for fb in reversed(ps.get("stage_feedback") or []):
        if fb.get("action") == "confirm":
            return fb.get("comment", "") if fb.get("stage") == stage else ""
    return ""


# ---------------------------------------------------------------------------
# Steps
# ---------------------------------------------------------------------------

def _generate(job, ps, rt):
    case_dir = ps.get("case_dir")
    if case_dir and os.path.isfile(os.path.join(case_dir, "system", "controlDict")):
        # A case already exists (resumed job, or a base case prepared beforehand).
        rt.log(job["id"], "step", f"using existing case {case_dir}")
    else:
        _set(job, ps, rt, "step_generating", "running")
        prompt = ps.get("augmented_prompt") or job["prompt"]
        rt.log(job["id"], "plan", "Starting plan() ...")
        plan = rt.mcp("plan", user_requirement=prompt)
        ps.update({
            "subtasks": plan.get("subtasks", []),
            "case_name": plan.get("case_name", ""),
            "case_solver": plan.get("case_solver", ""),
            "case_domain": plan.get("case_domain", ""),
            "case_category": plan.get("case_category", ""),
        })
        rt.log(job["id"], "input_writer", "Starting input_writer() ...")
        files = rt.mcp("input_writer", case_name=ps["case_name"], subtasks=ps["subtasks"],
                       user_requirement=prompt, case_solver=ps["case_solver"],
                       case_domain=ps["case_domain"], case_category=ps["case_category"])
        case_dir = rt.prepare_case(job, files.get("case_dir", ""))
        if not case_dir or not os.path.isdir(case_dir):
            raise RuntimeError(f"input_writer returned no case directory ({files.get('case_dir')!r})")
        ps["case_dir"] = case_dir
        ps["allrun_script"] = files.get("allrun_script", "")
    if _generated_entry(ps, "mesh") is None:
        _history(ps, step="mesh", iteration=1, action="generated")
    ps["steps"].setdefault("mesh", {"iteration": 1})
    _mesh_to_review(job, ps, rt)


def _mesh_to_review(job, ps, rt):
    _mesh(job, ps, rt)
    _checkpoint(job, ps, rt, "mesh_review")


def _mesh(job, ps, rt):
    """Mesh the case and fill steps.mesh. Returns True on success. Never retries."""
    case = ps["case_dir"]
    mesh = ps["steps"].setdefault("mesh", {"iteration": 1})
    mesh.setdefault("iteration", 1)
    _set(job, ps, rt, "step_meshing", "running")
    rt.log(job["id"], "mesh", f"meshing iteration {mesh['iteration']}")
    error = _run_mesh(job, ps, rt, case)
    log_path = os.path.join(case, "log.checkMesh")
    quality = {}
    if os.path.isfile(log_path):
        with open(log_path, errors="replace") as f:
            quality = step_views.mesh_quality(f.read())
    if error is None:
        meta = {}
        images, render_error = _render_images(job, rt, case, "mesh", "mesh", mesh["iteration"], meta=meta)
        if meta.get("body_patches"):
            # Internal (frontend ignores it): lets the plot translator place "near the body" boxes.
            ps["body"] = {"patches": meta["body_patches"], "bounds": meta.get("body_bounds")}
        mesh.update(status="review", quality=quality, images=images, error=None)
        # Later versions carry their images on their history entry; give version 1
        # the same, so earlier versions stay viewable after a revision.
        gen = _generated_entry(ps, "mesh") if mesh["iteration"] == 1 else None
        if gen is not None:
            gen["images"] = images
        if render_error:
            mesh["render_error"] = render_error
        else:
            mesh.pop("render_error", None)
        ps["mesh_logs"] = sorted(n for n in os.listdir(case) if n.startswith("log."))
        return True
    mesh.update(status="failed", quality=quality, images=[], error=error)
    mesh.pop("render_error", None)
    return False


def _setup_to_review(job, ps, rt):
    setup = ps["steps"].setdefault("setup", {"iteration": 1})
    setup.setdefault("iteration", 1)
    setup.update(step_views.setup_view(ps["case_dir"]))
    setup["status"] = "review"
    _checkpoint(job, ps, rt, "setup_review")


def _run(job, ps, rt, iteration):
    case = ps["case_dir"]
    run = ps["steps"].setdefault("run", {})
    run.update(iteration=iteration, status="running", error=None, last_time=None)
    _set(job, ps, rt, "step_running", "running")
    timeout = rt.job_timeout(job)
    rt.log(job["id"], "run", f"running Allrun (attempt {iteration}, timeout {timeout}s)")
    allrun = os.path.join(case, "Allrun")
    error = None
    if not os.path.isfile(allrun):
        error = "The case has no Allrun script, so the solver cannot be started."
    else:
        blockers = script_blockers(allrun)
        if blockers:
            error = ("Allrun was not run because it contains commands the platform does not allow:\n"
                     + "\n".join(blockers))
    if error is None:
        _clean_run_outputs(case, keep_logs=ps.get("mesh_logs") or [])
        rc, cancelled, timed_out, disk = rt.run_script(
            f"{openfoam_prefix()}cd {shlex.quote(case)} && bash ./Allrun",
            case, os.path.join(case, "Allrun.out"), job["id"], timeout)
        if cancelled:
            rt.cancel(job, case)
            raise _Stop()
        last = _last_time(case)
        run["last_time"] = last
        if timed_out:
            error = (f"The solver did not finish within the {max(1, timeout // 60)}-minute time limit "
                     f"(last written time: {last or 'none'}). Shorten endTime, coarsen the mesh or "
                     f"write results less often.")
        elif disk:
            error = ("The run was stopped because its output exceeded the per-task disk limit. "
                     "Write results less often (writeInterval) or coarsen the mesh.")
        elif rc != 0:
            error = f"Allrun exited with code {rc}.\n" + _failure_tail(case, "Allrun.out")
        else:
            fatal = _fatal_logs(case)
            if fatal:
                error = "The solver reported an error.\n" + fatal
            elif last is None:
                error = "Allrun finished but no result time directory was written.\n" + \
                    _failure_tail(case, "Allrun.out")
    if error:
        run.update(status="failed", error=error[-ERROR_TAIL_CHARS:])
        _checkpoint(job, ps, rt, "run_failed")
        return
    run.update(status="done", error=None)
    _viz_default(job, ps, rt)


def _viz_default(job, ps, rt):
    case = ps["case_dir"]
    viz = ps["steps"].setdefault("viz", {})
    _set(job, ps, rt, "step_visualizing", "running")
    images, err = _render_images(job, rt, case, "viz-default", "viz", 1)
    if not images and err is None:
        err = "None of the default fields (Ma, p, T, U) were found in the results; ask for a plot of another field."
    viz.update(iteration=1, status="review", images=images, error=err)
    gen = _generated_entry(ps, "viz") or _history(ps, step="viz", iteration=1, action="generated")
    gen["images"] = images  # keeps version 1 viewable after later plot requests
    _checkpoint(job, ps, rt, "viz_review")


def _approve(job, ps, rt, stage, step):
    comment = _confirm_comment(ps, stage)
    st = ps["steps"].setdefault(step, {})
    it = st.get("iteration", 1)
    if step == "mesh":
        if st.get("status") == "failed":
            # Approving a failed mesh means "try again as it is" (the student asked; not automatic).
            _history(ps, step="mesh", iteration=it, action="retry", comment=comment)
            _mesh_to_review(job, ps, rt)
            return
        st["status"] = "approved"
        _history(ps, step="mesh", iteration=it, action="approve", comment=comment)
        _setup_to_review(job, ps, rt)
    elif step == "setup":
        st["status"] = "approved"
        _history(ps, step="setup", iteration=it, action="approve", comment=comment)
        _run(job, ps, rt, 1)
    elif step == "run":
        # Confirm at run_failed = run again unchanged (e.g. after a timeout).
        _history(ps, step="run", iteration=it + 1, action="retry", comment=comment)
        _run(job, ps, rt, it + 1)
    elif step == "viz":
        st["status"] = "approved"
        st["error"] = None
        _history(ps, step="viz", iteration=st.get("iteration", 1), action="approve", comment=comment)
        _complete(job, ps, rt)


def _complete(job, ps, rt):
    _check_cancelled(job, rt)
    for key in ("confirmed", "confirmed_at", "pending_action", "revise_step"):
        ps.pop(key, None)
    rt.log(job["id"], "step", "completed")
    rt.complete(job, ps["case_dir"], ps)


# ---------------------------------------------------------------------------
# Revisions
# ---------------------------------------------------------------------------

def _review_stage(step):
    return {"mesh": "mesh_review", "setup": "setup_review", "run": "run_failed", "viz": "viz_review"}[step]


def _revise(job, ps, rt, step, comment):
    comment = (comment or "").strip()
    ps["revise_step"] = step
    _set(job, ps, rt, "step_revising", "running")
    rt.log(job["id"], "revise", f"{step}: {comment[:200]}")
    if step == "viz":
        _viz_request(job, ps, rt, comment)
        return
    case = ps["case_dir"]
    st = ps["steps"].setdefault(step, {})
    cur = st.get("iteration", 1)
    before = snapshot_case(case)
    errors = collect_errors(case) if step == "run" else []
    try:
        rt.mcp("apply_fixes", case_dir=case, error_logs=errors,
               review_analysis=revision_request(step, comment),
               user_requirement=ps.get("augmented_prompt") or job.get("prompt", ""))
    except Exception as e:
        msg = rt.explain_error(e)
        st["notice"] = f"The change could not be made: {msg}"
        _history(ps, step=step, iteration=cur, action="revise", comment=comment,
                 changed_files=[], diff="", error=msg)
        _checkpoint(job, ps, rt, _review_stage(step), upload_case=False)
        return
    changed, diff = diff_snapshots(before, snapshot_case(case))
    entry = _history(ps, step=step, iteration=cur, action="revise", comment=comment,
                     changed_files=changed, diff=diff)
    if not changed:
        entry["note"] = "no_changes"
        st["notice"] = "The agent made no changes for this request. Try describing the change more specifically."
        _checkpoint(job, ps, rt, _review_stage(step), upload_case=False)
        return
    st.pop("notice", None)
    entry["iteration"] = cur + 1
    st["iteration"] = cur + 1
    mesh_changed = any(touches_mesh(p) for p in changed)

    if step == "mesh":
        _mesh(job, ps, rt)
        mesh = ps["steps"]["mesh"]
        entry["quality"] = {k: mesh.get("quality", {}).get(k) for k in ("cells", "verdict")}
        entry["images"] = mesh.get("images", [])
        if mesh.get("error"):
            entry["error"] = "mesh generation failed"
        _checkpoint(job, ps, rt, "mesh_review")
    elif step == "setup":
        if mesh_changed and not _remesh_silently(job, ps, rt):
            _checkpoint(job, ps, rt, "mesh_review")
            return
        _setup_to_review(job, ps, rt)
    else:  # run_failed
        if mesh_changed and not _remesh_silently(job, ps, rt):
            run = ps["steps"].setdefault("run", {})
            run.update(status="failed",
                       error="Re-meshing failed after the change:\n" + (ps["steps"]["mesh"].get("error") or ""))
            _checkpoint(job, ps, rt, "run_failed")
            return
        _run(job, ps, rt, cur + 1)


def _remesh_silently(job, ps, rt):
    """A setup/run revision touched mesh files: re-mesh so the case stays consistent."""
    mesh = ps["steps"].setdefault("mesh", {"iteration": 1})
    mesh["iteration"] = mesh.get("iteration", 1) + 1
    ok = _mesh(job, ps, rt)
    if ok:
        mesh["status"] = "approved"
    return ok


def _resume_after_interrupted_revise(job, ps, rt, step):
    """Worker restarted during a revision: redo the step's view and return to its review."""
    if step == "mesh":
        _mesh_to_review(job, ps, rt)
    elif step == "setup":
        _setup_to_review(job, ps, rt)
    elif step == "run":
        _run(job, ps, rt, ps["steps"].get("run", {}).get("iteration", 1))
    else:
        _checkpoint(job, ps, rt, "viz_review", upload_case=False)


def revision_request(step, comment):
    """review_analysis for apply_fixes: the scope constraint, then the student's words verbatim."""
    return f"{REVISE_SCOPE[step]}\n\nStudent's request:\n{comment}"


def _viz_request(job, ps, rt, comment):
    case = ps["case_dir"]
    viz = ps["steps"].setdefault("viz", {"iteration": 0, "images": []})
    entry = {"step": "viz", "action": "request", "comment": comment}
    spec = None
    try:
        spec = translate_viz_request(rt, case, comment, ps)
        it = viz.get("iteration", 0) + 1
        images, err = _render_images(job, rt, case, "spec", "viz", it, spec=spec)
        if err or not images:
            raise step_views.SpecError(err or "The plot could not be drawn.")
        viz.update(iteration=it, status="review", images=images, error=None)
        entry.update(iteration=it, spec=spec, images=images)
    except step_views.SpecError as e:
        viz["error"] = str(e)
        entry.update(iteration=viz.get("iteration", 0), error=str(e))
        if spec:
            entry["spec"] = spec
    except Exception as e:  # model/transport failure: tell the student, keep the job alive
        msg = rt.explain_error(e)
        viz["error"] = f"The plot request could not be processed: {msg}"
        entry.update(iteration=viz.get("iteration", 0), error=viz["error"])
    _history(ps, **entry)
    _checkpoint(job, ps, rt, "viz_review", upload_case=False)


def viz_context(case, ps):
    """What the translator needs to know about the case (fields, times, bounds, patches)."""
    fields = step_views.available_fields(case)
    if "Ma" not in fields and "U" in fields and "T" in fields and step_views._thermo_constants(case):
        fields = fields + ["Ma"]
    times = [t for t in step_views.time_dirs(case) if float(t) > 0] or step_views.time_dirs(case)
    try:
        bnd = step_views.read_boundary(case)
    except Exception:
        bnd = {}
    bbox = (ps.get("steps", {}).get("mesh", {}).get("quality", {}) or {}).get("bounding_box")
    return {"fields": fields, "times": times, "bounding_box": bbox,
            "patches": {k: v.get("type") for k, v in bnd.items()}, "body": ps.get("body")}


def translate_viz_request(rt, case, comment, ps):
    """Student's words -> validated plot spec (contract §5). Raises SpecError for unusable answers."""
    ctx = viz_context(case, ps)
    bbox = ctx["bounding_box"]
    lines = [f"- fields available at the latest time: {', '.join(ctx['fields']) or 'none'}",
             f"- times with results: {', '.join(ctx['times'][-12:]) or 'none'}"]
    if bbox:
        lines.append(f"- domain bounds: x {bbox[0][0]:g} .. {bbox[1][0]:g}, y {bbox[0][1]:g} .. {bbox[1][1]:g}, "
                     f"z {bbox[0][2]:g} .. {bbox[1][2]:g}")
    if ctx["patches"]:
        lines.append("- patches: " + ", ".join(f"{k} ({v})" for k, v in ctx["patches"].items()))
    body = ctx.get("body") or {}
    if body.get("bounds"):
        b = body["bounds"]
        lines.append(f"- body ({', '.join(body.get('patches', []))}) spans x {b[0]:g} .. {b[1]:g}, "
                     f"y {b[2]:g} .. {b[3]:g}; for requests about the flow near the body, use a region "
                     f"of about three body sizes around it")
    user = "Case information:\n" + "\n".join(lines) + f"\n\nStudent's request:\n{comment}"
    text = rt.llm(SPEC_SYSTEM_PROMPT, user)
    obj = extract_json(text)
    if obj is None:
        raise step_views.SpecError("The request could not be turned into a plot description. "
                                   "Try naming the field and the kind of plot (contour, isolines, line, surface).")
    if isinstance(obj, dict) and obj.get("error") and not obj.get("field"):
        raise step_views.SpecError(str(obj["error"])[:300])
    spec = step_views.validate_spec(obj)
    base = re.fullmatch(r"([A-Za-z]+)_?[xyz]", spec["field"])
    known = set(ctx["fields"]) | {"magU", "mag(U)", "Umag", "U_mag"}
    if ctx["fields"] and spec["field"] not in known and not (base and base.group(1) in ctx["fields"]):
        raise step_views.SpecError(f"Field '{spec['field']}' is not in this case. "
                                   f"Available fields: {', '.join(ctx['fields'])}.")
    if spec.get("patch") and ctx["patches"] and spec["patch"] not in ctx["patches"]:
        raise step_views.SpecError(f"Patch '{spec['patch']}' is not in this mesh. "
                                   f"Patches: {', '.join(ctx['patches'])}.")
    return spec


def extract_json(text):
    """First JSON object in a model reply (tolerates code fences and surrounding prose)."""
    if not isinstance(text, str):
        return text if isinstance(text, dict) else None
    t = text.strip()
    t = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", t)
    t = re.sub(r"\s*```$", "", t)
    try:
        return json.loads(t)
    except ValueError:
        pass
    start = t.find("{")
    while start >= 0:
        depth = 0
        for i in range(start, len(t)):
            if t[i] == "{":
                depth += 1
            elif t[i] == "}":
                depth -= 1
                if depth == 0:
                    try:
                        return json.loads(t[start:i + 1])
                    except ValueError:
                        break
        start = t.find("{", start + 1)
    return None


# ---------------------------------------------------------------------------
# Images
# ---------------------------------------------------------------------------

def image_storage_path(job, step, iteration, filename):
    return f"public/{job['user_id']}/{job['id']}/step/{step}/{iteration}/{filename}"


def _render_images(job, rt, case, command, step, iteration, spec=None, meta=None):
    """Render, upload and describe images. Returns (images, error_message_or_None).

    `meta`, if given, receives the renderer's other result keys (e.g. body_bounds)."""
    out_dir = os.path.join(rt.job_dir(job), "step", step, str(iteration))
    shutil.rmtree(out_dir, ignore_errors=True)
    os.makedirs(out_dir, exist_ok=True)
    try:
        payload = rt.render(command, case, out_dir, spec)
    except Exception as e:
        payload = {"ok": False, "error": f"{type(e).__name__}: {e}", "user_error": False}
    if not payload.get("ok"):
        err = payload.get("error") or "unknown error"
        logger.warning(f"Job {job['id']}: render {command} failed: {err}")
        if payload.get("user_error"):
            return [], err
        return [], "Images could not be rendered on the server: " + err[:500]
    if meta is not None:
        meta.update({k: v for k, v in payload["result"].items() if k != "images"})
    images = []
    for img in payload["result"].get("images", []):
        fname = os.path.basename(img["file"])
        path = image_storage_path(job, step, iteration, fname)
        rt.upload_file(img["file"], path, "image/png")
        entry = {"path": path, "caption": img.get("caption", fname)}
        if img.get("spec"):
            entry["spec"] = img["spec"]
        images.append(entry)
    return images, None


VIEWS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "step_views.py")


def render_subprocess(command, case, out_dir, spec=None, timeout=600, env=None, python=None):
    """Run step_views.py in a subprocess (under xvfb-run when there is no display)."""
    result_path = os.path.join(out_dir, ".render_result.json")
    cmd = [python or sys.executable, VIEWS_PATH, command, "--case", case, "--out", out_dir,
           "--result", result_path]
    if spec is not None:
        cmd += ["--spec", json.dumps(spec)]
    env = dict(env if env is not None else os.environ)
    if not env.get("DISPLAY") and shutil.which("xvfb-run"):
        cmd = ["xvfb-run", "-a", "-s", "-screen 0 1600x1200x24"] + cmd
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"rendering took longer than {timeout} s", "user_error": False}
    try:
        with open(result_path) as f:
            payload = json.load(f)
        os.remove(result_path)
        return payload
    except (OSError, ValueError):
        tail = (proc.stderr or proc.stdout or "")[-800:]
        return {"ok": False, "error": f"renderer exited with code {proc.returncode}: {tail}",
                "user_error": False}


# ---------------------------------------------------------------------------
# Case files: meshing, cleaning, logs, snapshots
# ---------------------------------------------------------------------------

def openfoam_prefix():
    """Shell prefix that makes OpenFOAM commands available when the env is not sourced yet."""
    if shutil.which("blockMesh"):
        return ""
    for bashrc in ("/opt/openfoam10/etc/bashrc",):
        if os.path.isfile(bashrc):
            return f"source {bashrc} >/dev/null 2>&1; "
    return ""


def _is_time_dir(case, name):
    try:
        float(name)
    except ValueError:
        return False
    return os.path.isdir(os.path.join(case, name))


def _last_time(case):
    times = [n for n in os.listdir(case) if _is_time_dir(case, n) and float(n) > 0]
    return max(times, key=float) if times else None


def _rm(path):
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path, ignore_errors=True)
    elif os.path.lexists(path):
        os.remove(path)


def _clean_results(case):
    for name in os.listdir(case):
        if (_is_time_dir(case, name) and float(name) > 0) or name.startswith("processor") \
                or name == "postProcessing":
            _rm(os.path.join(case, name))


def clean_for_mesh(case, regenerate):
    """Before (re-)meshing: drop the old mesh, logs and any results computed on it."""
    if not regenerate:
        _rm(os.path.join(case, "log.checkMesh"))
        return
    poly = os.path.join(case, "constant", "polyMesh")
    if os.path.isdir(poly):
        for name in os.listdir(poly):
            if name != "blockMeshDict":
                _rm(os.path.join(poly, name))
    for name in os.listdir(case):
        if name.startswith("log.") or name in ("Allmesh.out", "Allmesh.err", "Allrun.out", "Allrun.err"):
            _rm(os.path.join(case, name))
    _clean_results(case)


def _clean_run_outputs(case, keep_logs):
    """Before (re-)running the solver: drop old results and solver logs, keep the mesh logs."""
    keep = set(keep_logs) | {"log.checkMesh"}
    for name in os.listdir(case):
        if (name.startswith("log.") and name not in keep) or name in ("Allrun.out", "Allrun.err"):
            _rm(os.path.join(case, name))
    _clean_results(case)


def _has_mesh(case):
    poly = os.path.join(case, "constant", "polyMesh")
    return any(os.path.isfile(os.path.join(poly, n)) for n in ("owner", "owner.gz"))


def _run_mesh(job, ps, rt, case):
    """Run the mesh part only. Returns None on success or a readable error (log tail)."""
    has_allmesh = os.path.isfile(os.path.join(case, "Allmesh"))
    block = os.path.isfile(os.path.join(case, "system", "blockMeshDict")) or \
        os.path.isfile(os.path.join(case, "constant", "polyMesh", "blockMeshDict"))
    snappy = os.path.isfile(os.path.join(case, "system", "snappyHexMeshDict"))
    regenerate = has_allmesh or block or snappy
    if has_allmesh:
        blockers = script_blockers(os.path.join(case, "Allmesh"))
        if blockers:
            return ("Allmesh was not run because it contains commands the platform does not allow:\n"
                    + "\n".join(blockers))
    if not regenerate and not _has_mesh(case):
        return ("The case has no mesh and no way to make one (no Allmesh, blockMeshDict or "
                "snappyHexMeshDict).")
    clean_for_mesh(case, regenerate)
    timeout = min(MESH_TIMEOUT, rt.job_timeout(job))
    prefix = f"{openfoam_prefix()}cd {shlex.quote(case)} && "
    log_path = os.path.join(case, "Allmesh.out")
    if regenerate:
        if has_allmesh:
            steps = ["bash ./Allmesh"]
        else:
            steps = []
            if block:
                steps.append("blockMesh > log.blockMesh 2>&1")
            if snappy:
                if os.path.isfile(os.path.join(case, "system", "surfaceFeaturesDict")):
                    steps.append("surfaceFeatures > log.surfaceFeatures 2>&1")
                steps.append("snappyHexMesh -overwrite > log.snappyHexMesh 2>&1")
        rc, cancelled, timed_out, disk = rt.run_script(prefix + " && ".join(steps), case, log_path,
                                                       job["id"], timeout)
        if cancelled:
            rt.cancel(job, case)
            raise _Stop()
        if timed_out:
            return f"Meshing did not finish within {max(1, timeout // 60)} minutes.\n" + \
                _failure_tail(case, "Allmesh.out")
        if disk:
            return "Meshing was stopped because the case exceeded the per-task disk limit."
        if rc != 0 or not _has_mesh(case):
            return (f"Mesh generation failed (exit code {rc}).\n" if rc != 0 else
                    "Mesh generation finished but constant/polyMesh was not written.\n") + \
                _failure_tail(case, "Allmesh.out")
    # Always produce our own log.checkMesh for the quality table.
    rc, cancelled, _, _ = rt.run_script(prefix + "checkMesh > log.checkMesh 2>&1", case,
                                        os.path.join(case, "checkMesh.out"), job["id"], timeout)
    _rm(os.path.join(case, "checkMesh.out"))
    if cancelled:
        rt.cancel(job, case)
        raise _Stop()
    log = os.path.join(case, "log.checkMesh")
    text = open(log, errors="replace").read() if os.path.isfile(log) else ""
    if "FOAM FATAL" in text or "Mesh stats" not in text:
        return "checkMesh could not read the mesh.\n" + text[-ERROR_TAIL_CHARS:]
    return None


def _tail(path, chars):
    try:
        with open(path, errors="replace") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - chars * 2))
            return f.read()[-chars:]
    except OSError:
        return ""


def _looks_fatal(text):
    return ("FOAM FATAL" in text or "Floating point exception" in text
            or re.search(r"^#0\s", text, re.M) is not None)


def _fatal_logs(case):
    parts = []
    for name in sorted(os.listdir(case)):
        if not name.startswith("log."):
            continue
        tail = _tail(os.path.join(case, name), 3000)
        if _looks_fatal(tail):
            parts.append(f"--- {name} (last lines) ---\n{tail}")
    return "\n".join(parts)[-ERROR_TAIL_CHARS:]


def _failure_tail(case, script_log):
    fatal = _fatal_logs(case)
    if fatal:
        return fatal
    return f"--- {script_log} (last lines) ---\n" + _tail(os.path.join(case, script_log), 3000)


def collect_errors(case):
    """Error texts from the last run, passed to apply_fixes at run_failed."""
    errors = []
    for name in sorted(os.listdir(case)):
        if name.startswith("log."):
            tail = _tail(os.path.join(case, name), 2000)
            if _looks_fatal(tail):
                errors.append(f"{name}: {tail}")
    err = _tail(os.path.join(case, "Allrun.out"), 2000)
    if not errors and err.strip():
        errors.append(f"Allrun.out: {err}")
    return errors


def touches_mesh(relpath):
    return any(fnmatch.fnmatch(relpath, pat) for pat in MESH_FILE_PATTERNS)


_SNAPSHOT_SKIP_DIRS = {"postProcessing", "dynamicCode", "step"}
_SNAPSHOT_SKIP_FILES = ("log.*", "*.log", "*.out", "*.err", "*.foam", "*.png", "*.zip", "*.gz", "*.orig")
SNAPSHOT_MAX_BYTES = 512 * 1024


def snapshot_case(case):
    """{relpath: text} of the editable case inputs (no mesh data, results or logs)."""
    snap = {}
    case = os.path.abspath(case)
    for root, dirs, files in os.walk(case):
        rel_root = os.path.relpath(root, case)
        rel_root = "" if rel_root == "." else rel_root
        keep = []
        for d in dirs:
            if d.startswith(".") or d in _SNAPSHOT_SKIP_DIRS or d.startswith("processor"):
                continue
            if rel_root == "" and _is_time_dir(case, d) and float(d) != 0:
                continue
            keep.append(d)
        dirs[:] = keep
        for name in files:
            rel = os.path.join(rel_root, name) if rel_root else name
            if any(fnmatch.fnmatch(name, pat) for pat in _SNAPSHOT_SKIP_FILES):
                continue
            if rel.startswith(os.path.join("constant", "polyMesh") + os.sep) and name != "blockMeshDict":
                continue
            path = os.path.join(root, name)
            try:
                if os.path.getsize(path) > SNAPSHOT_MAX_BYTES:
                    continue
                with open(path, "rb") as f:
                    data = f.read()
            except OSError:
                continue
            if b"\0" in data:
                continue
            snap[rel] = data.decode("utf-8", errors="replace")
    return snap


def diff_snapshots(before, after, limit=DIFF_LIMIT_BYTES):
    """(changed relpaths, unified diff truncated to `limit` bytes)."""
    changed, chunks = [], []
    for rel in sorted(set(before) | set(after)):
        a, b = before.get(rel), after.get(rel)
        if a == b:
            continue
        changed.append(rel)
        chunks.extend(difflib.unified_diff(
            (a or "").splitlines(keepends=True), (b or "").splitlines(keepends=True),
            fromfile=f"a/{rel}" if a is not None else "/dev/null",
            tofile=f"b/{rel}" if b is not None else "/dev/null"))
        if chunks and not chunks[-1].endswith("\n"):
            chunks[-1] += "\n"
    diff = "".join(chunks)
    raw = diff.encode("utf-8")
    if len(raw) > limit:
        marker = "\n... (diff truncated)\n"
        diff = raw[:limit - len(marker)].decode("utf-8", errors="ignore") + marker
    return changed, diff


def _rm_is_local(line):
    """True if every `rm` in the line only targets relative paths inside the case."""
    for seg in re.split(r"[;&|]", line):
        toks = seg.split()
        if not toks or toks[0].lstrip("./") != "rm":
            continue
        for arg in toks[1:]:
            if arg.startswith("-"):
                continue
            if arg.startswith(("/", "~")) or ".." in arg or "$" in arg or "`" in arg or \
                    arg in ("*", ".", "./"):
                return False
    return True


def script_blockers(path):
    """Lines of Allmesh/Allrun that must not run (allrun_validator dangerous list, local rm allowed)."""
    from allrun_validator import validate_allrun
    res = validate_allrun(path)
    bad = []
    for d in res.get("dangerous_commands", []):
        if d.get("command") == "rm" and _rm_is_local(d.get("line", "")):
            continue
        line = f"line {d.get('line_num')}: {d.get('line')}"
        if line not in bad:
            bad.append(line)
    return bad
