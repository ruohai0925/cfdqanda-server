"""
Local runner API: a user's own computer runs that user's jobs.

The runner (a Docker image on the student's machine) logs into codex/claude
locally; those credentials never reach this server. It never holds the
Supabase service key either. Instead it authenticates with a runner token:

  1. User (website, Supabase JWT):  POST /api/v1/runners/pairing-codes -> code (10 min, single use)
  2. Runner:                        POST /api/v1/runner/pair {code, name} -> token (shown once)
  3. Runner (Authorization: Bearer <runner token>):
       POST /api/v1/runner/heartbeat
       POST /api/v1/runner/jobs/claim                 next own queued run_on='local' job
       POST /api/v1/runner/jobs/{id}/progress         whitelisted fields only
       POST /api/v1/runner/jobs/{id}/upload-urls      signed upload URLs under public/<owner>/<id>/
       POST /api/v1/runner/jobs/{id}/complete         status completed|failed + whitelisted result_data

Only sha256 hashes of tokens and pairing codes are stored (sql/local_runner.sql).
A runner can only see and write jobs that belong to its owner, have
run_on='local', and that it claimed itself.

Mounted from api_server.py with app.include_router(). This module imports
api_server for the shared Supabase client, JWT check and rate limiter; the
import is resolved at call time (``_api.supabase``) so tests can patch
api_server.supabase as usual.
"""

import hashlib
import json
import logging
import os
import re
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel
from slowapi.util import get_remote_address

import api_server as _api  # partially initialised when api_server includes this router; see docstring

logger = logging.getLogger(__name__)

router = APIRouter()

RESULTS_BUCKET = "simulation_results"
PAIRING_CODE_TTL = timedelta(minutes=10)
PAIRING_CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # no 0/O, 1/I/L
PAIRING_CODE_LEN = 8
RUNNER_TOKEN_PREFIX = "far_"
MAX_ACTIVE_RUNNERS = 5
RUNNER_NAME_MAX = 64
SIGNED_DOWNLOAD_TTL = 3600           # seconds; mesh / case archive inputs
UPLOAD_URLS_PER_CALL = 100
UPLOAD_PATH_MAX = 512
UPLOAD_PATH_DEPTH_MAX = 24
RESULT_DATA_MAX_BYTES = 5 * 1024 * 1024
TEXT_FIELD_MAX = 10000
CLAIM_CANDIDATES = 5
# A local job may keep at most this much in Storage, the same per-task limit
# platform jobs have (TASK_DISK_LIMIT_MB). Measured server-side by listing the
# job folder, so the runner's self-reported upload_stats cannot understate it.
JOB_STORAGE_LIMIT_BYTES = int(os.environ.get("TASK_DISK_LIMIT_MB", "1024")) * 1024 * 1024
STORAGE_LIST_PAGE = 1000
SEEN_TOUCH_SECONDS = 60              # refresh runners.last_seen_at at most this often

# Path segments a runner may never upload (credential stores inside a run dir).
_FORBIDDEN_SEGMENTS = {".codex_auth", ".codex", ".claude", ".ssh", ".aws", ".config"}
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
_STAGE_RE = re.compile(r"^[a-z][a-z0-9_]{0,47}(:\d{1,4})?$")
_CATEGORY_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")

# Columns of `simulations` a runner may set while a job runs (auto mode).
# Step mode would add 'pipeline_state' here (see report / runner design notes).
PROGRESS_FIELDS = {"pipeline_stage"}

# result_data keys a runner may report on complete/fail, with their JSON type.
# Mirrors what worker.py writes for auto-mode jobs. storage_base_path is set by
# the server, never taken from the runner.
RESULT_DATA_FIELDS = {
    "error": str,
    "error_category": str,
    "warning": str,
    "warning_category": str,
    "termination_reason": str,
    "quota_resets_at": str,
    "workflow_report": str,        # path relative to the job's folder
    "zip_storage_path": str,       # must be inside public/<owner>/<job>/
    "file_tree": (dict, list),
    "upload_stats": dict,
    "allrun_audit": dict,
    "token_usage": dict,
    "solver_outcome": dict,
    "timeout_progress": dict,
    "lint_hints": list,
    "prompt_warnings": list,
}

# llm_config keys a runner gets back from a claim (no secrets, ever).
CLAIM_LLM_FIELDS = ("model_provider", "model_version")


# --- helpers -------------------------------------------------------------------

def _now() -> datetime:
    return datetime.now(timezone.utc)


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _normalise_code(code: str) -> str:
    return re.sub(r"[\s-]", "", code or "").upper()


def _parse_ts(value) -> Optional[datetime]:
    if not value:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        ts = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def _auth_rate_key(request: Request) -> str:
    """Rate-limit per credential rather than per IP: a whole class behind one
    university NAT must not share a single bucket."""
    auth = request.headers.get("authorization", "")
    if auth:
        return "auth:" + _sha256(auth)[:32]
    return get_remote_address(request)


def storage_base_path(user_id: str, job_id) -> str:
    """Same Storage folder worker.py uses for platform jobs."""
    return f"public/{user_id}/{job_id}"


def validate_relative_path(path: Any) -> str:
    """Validate a file path relative to a job's Storage folder.

    Rejects absolute paths, traversal ('..'), empty or '.' segments,
    backslashes, control characters and credential folders. Returns the path
    unchanged when it is acceptable; raises HTTPException(400) otherwise.
    """
    if not isinstance(path, str) or not path:
        raise HTTPException(status_code=400, detail="Invalid path: must be a non-empty string")
    if len(path) > UPLOAD_PATH_MAX:
        raise HTTPException(status_code=400, detail=f"Invalid path: longer than {UPLOAD_PATH_MAX} characters")
    if path.startswith("/") or "\\" in path or _CONTROL_CHARS.search(path):
        raise HTTPException(status_code=400, detail=f"Invalid path: {path!r}")
    segments = path.split("/")
    if len(segments) > UPLOAD_PATH_DEPTH_MAX:
        raise HTTPException(status_code=400, detail=f"Invalid path: deeper than {UPLOAD_PATH_DEPTH_MAX} levels")
    for seg in segments:
        if seg in ("", ".", ".."):
            raise HTTPException(status_code=400, detail=f"Invalid path (traversal or empty segment): {path!r}")
        if seg.lower() in _FORBIDDEN_SEGMENTS:
            raise HTTPException(status_code=400, detail=f"Invalid path (credential folder): {path!r}")
    return path


def _validate_in_job_folder(full_path: Any, base: str) -> str:
    if not isinstance(full_path, str) or not full_path.startswith(base + "/"):
        raise HTTPException(status_code=400, detail="Path is outside this job's folder")
    validate_relative_path(full_path[len(base) + 1:])
    return full_path


def _sb():
    return _api.supabase


# --- runner authentication -----------------------------------------------------

_runner_bearer = HTTPBearer()


async def verify_runner(credentials: HTTPAuthorizationCredentials = Depends(_runner_bearer)) -> dict:
    """Resolve 'Authorization: Bearer <runner token>' to an active runner row.

    Lookup is by sha256 hash; a revoked or unknown token gets 401.
    """
    token = credentials.credentials or ""
    if not token.startswith(RUNNER_TOKEN_PREFIX):
        raise HTTPException(status_code=401, detail="Invalid runner token")
    try:
        resp = _sb().table("runners").select("id, user_id, name, revoked_at, last_seen_at") \
            .eq("token_hash", _sha256(token)).execute()
    except Exception as e:
        logger.error(f"Runner token lookup failed: {e}")
        raise HTTPException(status_code=503, detail="Runner service unavailable")
    rows = resp.data or []
    if not rows:
        raise HTTPException(status_code=401, detail="Invalid runner token")
    runner = rows[0]
    if runner.get("revoked_at"):
        raise HTTPException(status_code=401, detail="This runner has been revoked. Pair it again from the website.")
    _touch_seen(runner)
    return runner


def _touch_seen(runner: dict) -> None:
    """Any authenticated runner call counts as a sign of life. Orphaned local
    jobs (worker.expire_orphaned_local_jobs) are judged by last_seen_at."""
    last = _parse_ts(runner.get("last_seen_at"))
    now = _now()
    if last and (now - last).total_seconds() < SEEN_TOUCH_SECONDS:
        return
    try:
        _sb().table("runners").update({"last_seen_at": now.isoformat()}).eq("id", runner["id"]).execute()
    except Exception as e:  # never fail a runner call over bookkeeping
        logger.warning(f"Could not update last_seen_at for runner {runner.get('id')}: {e}")


def storage_usage(prefix: str) -> int:
    """Bytes stored under a Storage prefix (recursive; list() is one level, paged)."""
    bucket = _sb().storage.from_(RESULTS_BUCKET)
    total, stack = 0, [prefix]
    while stack:
        folder = stack.pop()
        offset = 0
        while True:
            items = bucket.list(folder, {"limit": STORAGE_LIST_PAGE, "offset": offset}) or []
            for item in items:
                if item.get("id") is None:          # folder entry
                    stack.append(f"{folder}/{item['name']}")
                else:
                    total += int((item.get("metadata") or {}).get("size") or 0)
            if len(items) < STORAGE_LIST_PAGE:
                break
            offset += STORAGE_LIST_PAGE
    return total


def remove_storage_folder(prefix: str) -> None:
    """Delete everything under a Storage prefix."""
    bucket = _sb().storage.from_(RESULTS_BUCKET)
    files, stack = [], [prefix]
    while stack:
        folder = stack.pop()
        offset = 0
        while True:
            items = bucket.list(folder, {"limit": STORAGE_LIST_PAGE, "offset": offset}) or []
            for item in items:
                path = f"{folder}/{item['name']}"
                (stack if item.get("id") is None else files).append(path)
            if len(items) < STORAGE_LIST_PAGE:
                break
            offset += STORAGE_LIST_PAGE
    for i in range(0, len(files), 1000):
        bucket.remove(files[i:i + 1000])


def _measured_usage(base: str) -> Optional[int]:
    try:
        return storage_usage(base)
    except Exception as e:  # Storage hiccup: don't block the runner, but say so
        logger.warning(f"Could not measure Storage use of {base}: {e}")
        return None


def _runner_job(runner: dict, job_id: int, require_running: bool = True) -> dict:
    """Fetch a job this runner may act on, or raise 404/409.

    Another user's job, a platform job, or a job claimed by a different runner
    all look the same to the caller: 404.
    """
    resp = _sb().table("simulations").select("id, user_id, status, run_on, runner_id") \
        .eq("id", job_id).execute()
    job = (resp.data or [None])[0]
    if (not job or job.get("user_id") != runner["user_id"] or job.get("run_on") != "local"
            or job.get("runner_id") != runner["id"]):
        raise HTTPException(status_code=404, detail=f"Job {job_id} not found")
    if require_running and job.get("status") != "running":
        raise _not_running(job_id, job.get("status"))
    return job


def _not_running(job_id, status) -> HTTPException:
    # 409 tells the runner to stop working on this job (cancelled by the user,
    # already finished, ...). The current status is in the detail.
    return HTTPException(status_code=409,
                         detail={"message": f"Job {job_id} is not running", "status": status})


def _guarded_update(job_id: int, runner: dict, fields: dict) -> list:
    """Update a job only while it is still running on this runner (atomic)."""
    resp = _sb().table("simulations").update(fields) \
        .eq("id", job_id).eq("user_id", runner["user_id"]).eq("run_on", "local") \
        .eq("runner_id", runner["id"]).eq("status", "running").execute()
    return resp.data or []


def _current_status(job_id: int) -> Optional[str]:
    try:
        resp = _sb().table("simulations").select("status").eq("id", job_id).execute()
        return (resp.data or [{}])[0].get("status")
    except Exception:
        return None


# --- user side (Supabase JWT) ----------------------------------------------------

@router.post("/api/v1/runners/pairing-codes")
@_api.limiter.limit("5/minute", key_func=_auth_rate_key)
async def create_pairing_code(request: Request, user_id: str = Depends(_api.verify_jwt)):
    """Create a single-use pairing code, valid for 10 minutes. Shown once."""
    raw = "".join(secrets.choice(PAIRING_CODE_ALPHABET) for _ in range(PAIRING_CODE_LEN))
    expires_at = _now() + PAIRING_CODE_TTL
    _sb().table("runner_pairing_codes").insert({
        "user_id": user_id,
        "code_hash": _sha256(raw),
        "expires_at": expires_at.isoformat(),
    }).execute()
    logger.info(f"Pairing code created for user {user_id}")
    return {"code": f"{raw[:4]}-{raw[4:]}", "expires_at": expires_at.isoformat(),
            "expires_in_seconds": int(PAIRING_CODE_TTL.total_seconds())}


@router.get("/api/v1/runners")
async def list_runners(user_id: str = Depends(_api.verify_jwt)):
    """List the caller's runners (revoked ones included, newest first). Never the token hash."""
    resp = _sb().table("runners").select("id, name, created_at, last_seen_at, revoked_at") \
        .eq("user_id", user_id).order("created_at", desc=True).execute()
    return {"runners": resp.data or []}


@router.post("/api/v1/runners/{runner_id}/revoke")
@_api.limiter.limit("10/minute", key_func=_auth_rate_key)
async def revoke_runner(request: Request, runner_id: str, user_id: str = Depends(_api.verify_jwt)):
    """Revoke one of the caller's runners. Its token stops working at once and
    any job it was running is marked failed (nobody else will finish it)."""
    try:
        runner_id = str(uuid.UUID(runner_id))
    except ValueError:
        raise HTTPException(status_code=404, detail="Runner not found")
    now = _now().isoformat()
    resp = _sb().table("runners").update({"revoked_at": now}) \
        .eq("id", runner_id).eq("user_id", user_id).is_("revoked_at", "null").execute()
    if not resp.data:
        # Unknown, someone else's, or already revoked: same answer.
        raise HTTPException(status_code=404, detail="Runner not found")
    _sb().table("simulations").update({
        "status": "failed",
        "result_data": {"error": "The local runner running this job was revoked.",
                        "error_category": "runner_revoked"},
        "updated_at": now,
    }).eq("runner_id", runner_id).eq("user_id", user_id).eq("status", "running").execute()
    logger.info(f"Runner {runner_id} revoked by user {user_id}")
    return {"status": "success", "runner_id": runner_id, "revoked_at": now}


# --- runner side ---------------------------------------------------------------------

class PairRequest(BaseModel):
    code: str
    name: str


@router.post("/api/v1/runner/pair")
@_api.limiter.limit("120/minute")  # per IP (no JWT here): a class may pair at once from one campus NAT; 31^8 codes, 10-minute life
async def pair_runner(request: Request, body: PairRequest):
    """Exchange a pairing code for a runner token. The token is returned once."""
    name = _CONTROL_CHARS.sub("", body.name or "").strip()
    if not 1 <= len(name) <= RUNNER_NAME_MAX:
        raise HTTPException(status_code=400, detail=f"name must be 1-{RUNNER_NAME_MAX} characters")
    code_hash = _sha256(_normalise_code(body.code))
    invalid = HTTPException(status_code=400, detail="Invalid or expired pairing code")

    rows = _sb().table("runner_pairing_codes").select("id, user_id, expires_at, used_at") \
        .eq("code_hash", code_hash).execute().data or []
    if not rows:
        raise invalid
    pc = rows[0]
    now = _now()
    expires_at = _parse_ts(pc.get("expires_at"))
    if pc.get("used_at") or not expires_at or expires_at <= now:
        raise invalid
    user_id = pc["user_id"]

    active = _sb().table("runners").select("id").eq("user_id", user_id) \
        .is_("revoked_at", "null").execute().data or []
    if len(active) >= MAX_ACTIVE_RUNNERS:
        raise HTTPException(status_code=409,
                            detail=f"This account already has {MAX_ACTIVE_RUNNERS} runners. "
                                   f"Revoke one on the website first.")

    # Single use, atomically: only the request that flips used_at from NULL wins.
    claimed = _sb().table("runner_pairing_codes").update({"used_at": now.isoformat()}) \
        .eq("id", pc["id"]).is_("used_at", "null").gt("expires_at", now.isoformat()).execute().data
    if not claimed:
        raise invalid

    token = RUNNER_TOKEN_PREFIX + secrets.token_urlsafe(32)
    runner = _sb().table("runners").insert({
        "user_id": user_id,
        "name": name,
        "token_hash": _sha256(token),
    }).execute().data[0]
    _sb().table("runner_pairing_codes").update({"runner_id": runner["id"]}).eq("id", pc["id"]).execute()
    logger.info(f"Runner {runner['id']} ({name!r}) paired for user {user_id}")
    return {"runner_id": runner["id"], "name": name, "token": token}


@router.post("/api/v1/runner/heartbeat")
@_api.limiter.limit("30/minute", key_func=_auth_rate_key)
async def heartbeat(request: Request, runner: dict = Depends(verify_runner)):
    now = _now().isoformat()
    _sb().table("runners").update({"last_seen_at": now}).eq("id", runner["id"]).execute()
    return {"runner_id": runner["id"], "name": runner.get("name"), "server_time": now}


def _signed_download(path: Optional[str], allowed_prefix: str) -> Optional[str]:
    if not path or not path.startswith(allowed_prefix):
        return None
    signed = _sb().storage.from_(RESULTS_BUCKET).create_signed_url(path, SIGNED_DOWNLOAD_TTL)
    return signed.get("signedURL") or signed.get("signedUrl") or signed.get("signed_url")


def _claim_payload(job: dict) -> dict:
    """What a runner needs to run a job. No secrets, no other user's data."""
    owner = job["user_id"]
    llm = job.get("llm_config") or {}
    payload = {
        "id": job["id"],
        "prompt": job.get("prompt") or "",
        "llm_config": {k: llm[k] for k in CLAIM_LLM_FIELDS if llm.get(k)},
        "timeout_minutes": job.get("timeout_minutes"),
        "pre_run_end_time": job.get("pre_run_end_time"),
        "pipeline_mode": job.get("pipeline_mode") or "auto",
        "pipeline_stage": job.get("pipeline_stage"),
        "pipeline_state": job.get("pipeline_state"),
        "created_at": job.get("created_at"),
        "storage_base_path": storage_base_path(owner, job["id"]),
        "mesh_file": None,
        "case_archive": None,
    }
    mesh = job.get("mesh_file")
    if mesh:
        payload["mesh_file"] = {
            "original_name": mesh.get("original_name"),
            "size_bytes": mesh.get("size_bytes"),
            "download_url": _signed_download(mesh.get("storage_path"), f"mesh_uploads/{owner}/"),
        }
    archive = (job.get("parameters") or {}).get("case_archive")
    if archive:
        payload["case_archive"] = {
            "original_name": archive.get("original_name"),
            "size_bytes": archive.get("size_bytes"),
            "download_url": _signed_download(archive.get("storage_path"), f"case_uploads/{owner}/"),
        }
    return payload


@router.post("/api/v1/runner/jobs/claim")
@_api.limiter.limit("30/minute", key_func=_auth_rate_key)
async def claim_job(request: Request, runner: dict = Depends(verify_runner)):
    """Claim the owner's oldest queued run_on='local' job, or {"job": null}.

    Atomic: the queued -> running flip is a conditional update, so of two
    runners racing for one job exactly one gets a row back.
    """
    owner = runner["user_id"]
    now = _now().isoformat()
    _sb().table("runners").update({"last_seen_at": now}).eq("id", runner["id"]).execute()

    candidates = _sb().table("simulations").select("id") \
        .eq("user_id", owner).eq("run_on", "local").eq("status", "queued") \
        .is_("deleted_at", "null").order("created_at", desc=False) \
        .limit(CLAIM_CANDIDATES).execute().data or []
    for cand in candidates:
        won = _sb().table("simulations").update({
            "status": "running", "runner_id": runner["id"], "updated_at": now,
        }).eq("id", cand["id"]).eq("user_id", owner).eq("run_on", "local") \
            .eq("status", "queued").execute().data
        if won:
            job = won[0]
            logger.info(f"Runner {runner['id']} claimed job {job['id']} (user {owner})")
            return {"job": _claim_payload(job)}
    return {"job": None}


@router.post("/api/v1/runner/jobs/{job_id}/progress")
@_api.limiter.limit("60/minute", key_func=_auth_rate_key)
async def report_progress(request: Request, job_id: int, runner: dict = Depends(verify_runner)):
    """Set whitelisted progress fields while the job runs on this runner.

    Unknown keys are ignored and listed in the response. A 409 means the job is
    no longer running (e.g. the user cancelled it): stop working on it.
    """
    body = await _json_object(request)
    fields, ignored = {}, sorted(k for k in body if k not in PROGRESS_FIELDS)
    if "pipeline_stage" in body:
        stage = body["pipeline_stage"]
        if stage is not None and (not isinstance(stage, str) or not _STAGE_RE.match(stage)):
            raise HTTPException(status_code=400, detail="Invalid pipeline_stage")
        fields["pipeline_stage"] = stage
    _runner_job(runner, job_id)
    if fields and not _guarded_update(job_id, runner, fields):
        raise _not_running(job_id, _current_status(job_id))
    return {"status": "running", "updated": sorted(fields), "ignored": ignored}


class UploadUrlsRequest(BaseModel):
    paths: List[str]


@router.post("/api/v1/runner/jobs/{job_id}/upload-urls")
@_api.limiter.limit("120/minute", key_func=_auth_rate_key)
async def create_upload_urls(request: Request, job_id: int, body: UploadUrlsRequest,
                             runner: dict = Depends(verify_runner)):
    """Signed upload URLs for files of this job.

    `paths` are relative to the job's folder; the server prefixes
    public/<owner>/<job_id>/ itself, so a runner cannot name another folder.
    Existing objects are overwritten (x-upsert), so a retried upload works.
    """
    if not body.paths or len(body.paths) > UPLOAD_URLS_PER_CALL:
        raise HTTPException(status_code=400, detail=f"paths must hold 1-{UPLOAD_URLS_PER_CALL} entries")
    for p in body.paths:
        validate_relative_path(p)
    _runner_job(runner, job_id)
    base = storage_base_path(runner["user_id"], job_id)
    used = _measured_usage(base)
    if used is not None and used >= JOB_STORAGE_LIMIT_BYTES:
        raise HTTPException(status_code=413, detail={
            "message": f"This task already stores {used // (1024 * 1024)} MB; the per-task limit is "
                       f"{JOB_STORAGE_LIMIT_BYTES // (1024 * 1024)} MB.",
            "used_bytes": used, "limit_bytes": JOB_STORAGE_LIMIT_BYTES})
    bucket = _sb().storage.from_(RESULTS_BUCKET)
    try:
        from storage3.types import CreateSignedUploadUrlOptions
        options = CreateSignedUploadUrlOptions(upsert="true")
    except Exception:  # pragma: no cover - storage3 always ships it in our images
        options = None
    uploads = []
    for p in body.paths:
        full = f"{base}/{p}"
        signed = bucket.create_signed_upload_url(full, options)
        uploads.append({"path": p, "storage_path": full,
                        "signed_url": signed.get("signed_url") or signed.get("signedUrl"),
                        "token": signed.get("token")})
    return {"bucket": RESULTS_BUCKET, "storage_base_path": base, "uploads": uploads}


def clean_result_data(raw: dict, base: str) -> Tuple[dict, list]:
    """Keep whitelisted, well-typed result_data keys. Returns (clean, ignored_keys)."""
    clean, ignored = {}, []
    for key, value in raw.items():
        expected = RESULT_DATA_FIELDS.get(key)
        if expected is None:
            ignored.append(key)
            continue
        if value is None:
            continue
        if not isinstance(value, expected):
            raise HTTPException(status_code=400, detail=f"result_data.{key} has the wrong type")
        if isinstance(value, str) and len(value) > TEXT_FIELD_MAX:
            raise HTTPException(status_code=400, detail=f"result_data.{key} is too long")
        if key in ("error_category", "warning_category") and not _CATEGORY_RE.match(value):
            raise HTTPException(status_code=400, detail=f"Invalid result_data.{key}")
        if key == "workflow_report":
            validate_relative_path(value)
        if key == "zip_storage_path":
            _validate_in_job_folder(value, base)
        clean[key] = value
    return clean, sorted(ignored)


@router.post("/api/v1/runner/jobs/{job_id}/complete")
@_api.limiter.limit("20/minute", key_func=_auth_rate_key)
async def complete_job(request: Request, job_id: int, runner: dict = Depends(verify_runner)):
    """Finish a job: {"status": "completed"|"failed", "result_data": {...}}.

    Only whitelisted result_data keys are stored (others are ignored and
    listed); storage_base_path is always set by the server.
    """
    body = await _json_object(request)
    status = body.get("status")
    if status not in ("completed", "failed"):
        raise HTTPException(status_code=400, detail="status must be 'completed' or 'failed'")
    raw = body.get("result_data")
    raw = {} if raw is None else raw
    if not isinstance(raw, dict):
        raise HTTPException(status_code=400, detail="result_data must be an object")
    if len(json.dumps(raw, default=str)) > RESULT_DATA_MAX_BYTES:
        raise HTTPException(status_code=413, detail="result_data is too large")

    owner = runner["user_id"]
    base = storage_base_path(owner, job_id)
    clean, ignored = clean_result_data(raw, base)
    if status == "failed" and not clean.get("error"):
        clean["error"] = "The local runner reported a failure."
    clean["storage_base_path"] = base

    _runner_job(runner, job_id)
    used = _measured_usage(base)
    if used is not None:
        # The storage quota sums upload_stats.total_bytes: use what is really there.
        clean["upload_stats"] = {**(clean.get("upload_stats") or {}), "total_bytes": used}
        if used > JOB_STORAGE_LIMIT_BYTES:
            limit_mb = JOB_STORAGE_LIMIT_BYTES // (1024 * 1024)
            try:
                remove_storage_folder(base)
            except Exception as e:
                logger.error(f"Job {job_id}: could not remove over-limit uploads under {base}: {e}")
            status = "failed"
            clean = {"storage_base_path": base, "error_category": "disk_exceeded",
                     "upload_stats": {"total_bytes": 0},
                     "error": f"The results uploaded from your computer ({used // (1024 * 1024)} MB) exceed "
                              f"the {limit_mb} MB per-task limit, so they were removed. Use a coarser mesh, "
                              f"fewer write times or purgeWrite, and run it again."}
    fields = {"status": status, "result_data": clean, "updated_at": _now().isoformat()}
    if status == "completed":
        # Same as worker._upload_and_complete for auto mode.
        fields["pipeline_stage"] = None
        fields["pipeline_state"] = None
    if not _guarded_update(job_id, runner, fields):
        raise _not_running(job_id, _current_status(job_id))
    _api._storage_cache.pop(owner, None)  # quota check must see the new upload
    if ignored:
        logger.warning(f"Job {job_id}: runner {runner['id']} sent non-whitelisted result_data keys {ignored}")
    logger.info(f"Job {job_id} {status} by runner {runner['id']}")
    return {"status": status, "ignored": ignored}


async def _json_object(request: Request) -> Dict[str, Any]:
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Body must be a JSON object")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Body must be a JSON object")
    return body
