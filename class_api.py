"""Classes: a teacher sees everything their students submit in the class.

Mounted from api_server.py (`app.include_router(class_api.router)` after
`class_api.configure(...)`). Schema: sql/class_view.sql.

Roles
  admin    email in CLASS_ADMIN_EMAILS: creates classes and adds teachers.
  teacher  class_members.role = 'teacher': reads the class's jobs, files, history.
  student  joins with the join code after confirming that the teacher can see
           every task they submit in the class; their new jobs get the class_id
           unless they submit a task as personal.

The browser never reads class data from Supabase directly (RLS only lets a user
read their own membership rows). Everything here runs with the service key, so
every endpoint checks the caller's role itself.

Which jobs a teacher sees: simulations.class_id = the class AND the owner was a
student of the class when the job was created (joined_at <= created_at, and
before left_at if they left). The second condition holds by construction for
jobs attached by the API; it is re-checked so a row that got a class_id some
other way is never shown, and so jobs created before joining never are.
"""

import hashlib
import logging
import os
import re
import secrets
from datetime import datetime, timezone
from typing import Callable, Optional

import jwt
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel
from slowapi import Limiter
from slowapi.util import get_remote_address

logger = logging.getLogger(__name__)

BUCKET = "simulation_results"
JOIN_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O, 1/I
JOIN_CODE_LEN = 8
SIGNED_URL_SECONDS = 300
JOB_LIST_LIMIT = 1000
CLASS_NAME_MAX = 120
# Internal step-mode / worker bookkeeping that means nothing to a reader.
_STATE_INTERNAL_KEYS = ("assigned_worker_id", "case_dir", "custom_mesh_path", "allrun_script",
                        "pending_action", "confirmed", "confirmed_at", "mesh_logs")
_JOB_COLUMNS = ("id, user_id, class_id, prompt, status, created_at, deleted_at, pipeline_mode, "
                "pipeline_stage, pipeline_state, result_data, user_rating, user_comment, "
                "stage_ratings, timeout_minutes, llm_config")

_get_supabase: Optional[Callable] = None
router = APIRouter(prefix="/api/v1/classes", tags=["classes"])
def _rate_key(request):
    """Per signed-in session rather than per IP: a class joins at once from one
    campus NAT. Requests without a token fall back to the IP."""
    auth = request.headers.get("authorization", "")
    if auth:
        return "auth:" + hashlib.sha256(auth.encode()).hexdigest()[:32]
    return get_remote_address(request)


limiter = Limiter(key_func=_rate_key)
_bearer = HTTPBearer()


def configure(get_supabase):
    """get_supabase() -> the service-key client (looked up on every call)."""
    global _get_supabase
    _get_supabase = get_supabase


def _sb():
    if _get_supabase is None:
        raise RuntimeError("class_api.configure() was not called")
    return _get_supabase()


def admin_emails():
    return {e.strip().lower() for e in os.environ.get("CLASS_ADMIN_EMAILS", "").split(",") if e.strip()}


async def current_user(credentials: HTTPAuthorizationCredentials = Depends(_bearer)) -> dict:
    """{"id", "email"} from the Supabase JWT (same checks as api_server.verify_jwt)."""
    secret = os.environ.get("SUPABASE_JWT_SECRET")
    if not secret:
        raise HTTPException(status_code=500, detail="JWT verification is not configured")
    try:
        payload = jwt.decode(credentials.credentials, secret, algorithms=["HS256"], audience="authenticated")
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Token has expired")
    except jwt.InvalidTokenError as e:
        raise HTTPException(status_code=401, detail=f"Invalid token: {e}")
    if not payload.get("sub"):
        raise HTTPException(status_code=401, detail="Invalid token: missing user ID")
    return {"id": payload["sub"], "email": (payload.get("email") or "").strip().lower()}


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _rows(resp):
    data = getattr(resp, "data", None)
    return data if isinstance(data, list) else []


def _now():
    return datetime.now(timezone.utc).isoformat()


def _ts(value):
    if not value or not isinstance(value, str):
        return None
    try:
        t = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def _is_admin(user):
    return bool(user.get("email")) and user["email"] in admin_emails()


def _require_admin(user):
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="Only platform admins can do this.")


def normalize_code(code):
    return re.sub(r"[\s-]", "", str(code or "")).upper()


def _new_join_code():
    return "".join(secrets.choice(JOIN_CODE_ALPHABET) for _ in range(JOIN_CODE_LEN))


def _class(class_id):
    rows = _rows(_sb().table("classes").select("*").eq("id", class_id).execute())
    return rows[0] if rows else None


def _membership(class_id, user_id):
    rows = _rows(_sb().table("class_members").select("*")
                 .eq("class_id", class_id).eq("user_id", user_id).execute())
    return rows[0] if rows else None


def _require_teacher(class_id, user):
    """The class row, if the caller is a current teacher of it; 403 otherwise (also for no such class)."""
    m = _membership(class_id, user["id"])
    if not m or m.get("role") != "teacher" or m.get("left_at"):
        raise HTTPException(status_code=403, detail="Only this class's teachers can see it.")
    cls = _class(class_id)
    if not cls:
        raise HTTPException(status_code=403, detail="Only this class's teachers can see it.")
    return cls


def _student_windows(class_id):
    """{user_id: membership} for everyone who is or was a student of the class."""
    rows = _rows(_sb().table("class_members").select("*")
                 .eq("class_id", class_id).eq("role", "student").execute())
    return {r["user_id"]: r for r in rows if r.get("user_id")}


def job_in_class(job, class_id, windows):
    """True if the job belongs to the class: right class_id, created while its owner was a student."""
    if job.get("class_id") != class_id:
        return False
    m = windows.get(job.get("user_id"))
    if not m:
        return False
    created, joined, left = _ts(job.get("created_at")), _ts(m.get("joined_at")), _ts(m.get("left_at"))
    if not created or not joined or created < joined:
        return False
    return not (left and created > left)


def _names(user_ids):
    ids = sorted({u for u in user_ids if u})
    if not ids:
        return {}
    try:
        rows = _rows(_sb().table("user_profiles").select("id, display_name").in_("id", ids).execute())
    except Exception as e:  # names are a convenience; emails are on the membership rows
        logger.warning(f"class view: user_profiles lookup failed: {e}")
        return {}
    return {r["id"]: r.get("display_name") for r in rows if r.get("id")}


def _student(user_id, windows, names):
    m = windows.get(user_id) or {}
    return {"user_id": user_id, "email": m.get("email"), "display_name": names.get(user_id),
            "left": bool(m.get("left_at"))}


def _job_summary(job, windows, names):
    rd = job.get("result_data") or {}
    ps = job.get("pipeline_state") or {}
    llm = job.get("llm_config") or {}
    return {
        "id": job.get("id"),
        "student": _student(job.get("user_id"), windows, names),
        "prompt": job.get("prompt"),
        "status": job.get("status"),
        "created_at": job.get("created_at"),
        "deleted_by_student": bool(job.get("deleted_at")),
        "pipeline_mode": job.get("pipeline_mode"),
        "pipeline_stage": job.get("pipeline_stage"),
        "step_mode": job.get("pipeline_mode") == "controlled" and ps.get("version") == 2,
        "model": {"provider": llm.get("model_provider"), "version": llm.get("model_version")},
        "error": rd.get("error"),
        "error_category": rd.get("error_category"),
        "has_files": bool(rd.get("file_tree")),
        "has_report": bool(rd.get("workflow_report")),
    }


def _job_detail(job, windows, names):
    out = _job_summary(job, windows, names)
    ps = dict(job.get("pipeline_state") or {})
    for k in _STATE_INTERNAL_KEYS:
        ps.pop(k, None)
    out.update({
        "result_data": job.get("result_data") or {},
        "pipeline_state": ps,
        "user_rating": job.get("user_rating"),
        "user_comment": job.get("user_comment"),
        "stage_ratings": job.get("stage_ratings"),
        "timeout_minutes": job.get("timeout_minutes"),
    })
    return out


def _class_job(class_id, job_id):
    """(job, windows) for a job of this class, else 404 (the same for 'other class' and 'no such job')."""
    rows = _rows(_sb().table("simulations").select(_JOB_COLUMNS)
                 .eq("id", job_id).eq("class_id", class_id).execute())
    windows = _student_windows(class_id)
    if not rows or not job_in_class(rows[0], class_id, windows):
        raise HTTPException(status_code=404, detail="No such task in this class.")
    return rows[0], windows


def job_storage_path(path, owner_id, job_id):
    """Validate a Storage path a teacher asks for: it must lie inside this job's folder.

    Job files live at public/<owner>/<job>/... (case files, report, zip, step images)."""
    if not isinstance(path, str) or not path or len(path) > 1024:
        raise HTTPException(status_code=400, detail="Invalid file path.")
    if any(c in path for c in ("\\", "\x00", "%")) or path.startswith("/"):
        raise HTTPException(status_code=400, detail="Invalid file path.")
    parts = path.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise HTTPException(status_code=400, detail="Invalid file path.")
    prefix = ["public", str(owner_id), str(job_id)]
    if len(parts) <= len(prefix) or parts[:len(prefix)] != prefix:
        raise HTTPException(status_code=403, detail="That file does not belong to this task.")
    return path


def _signed_url(resp):
    if isinstance(resp, dict):
        return resp.get("signedURL") or resp.get("signedUrl") or resp.get("signed_url")
    return getattr(resp, "signed_url", None) or getattr(resp, "signedURL", None)


# ---------------------------------------------------------------------------
# Attaching new jobs (called from create_simulation_task)
# ---------------------------------------------------------------------------

def class_for_new_job(user_id, personal=False):
    """class_id for a job this user is creating now, or None.

    Only a current student of a live (not archived) class with recorded consent
    gets one, and only when the task is not submitted as personal. Any lookup
    failure means "no class" so job creation never breaks because of classes."""
    if personal:
        return None
    try:
        sb = _sb()
        rows = [r for r in _rows(sb.table("class_members").select("*")
                                 .eq("user_id", user_id).eq("role", "student").execute())
                if not r.get("left_at") and r.get("consent_at")]
        if not rows:
            return None
        live = {c["id"] for c in _rows(sb.table("classes").select("id, archived_at")
                                       .in_("id", [r["class_id"] for r in rows]).execute())
                if not c.get("archived_at")}
        rows = [r for r in rows if r["class_id"] in live]
        if not rows:
            return None
        rows.sort(key=lambda r: _ts(r.get("joined_at")) or datetime.min.replace(tzinfo=timezone.utc))
        return rows[-1]["class_id"]
    except Exception as e:
        logger.warning(f"class lookup for new job of {user_id} failed; creating it as personal: {e}")
        return None


# ---------------------------------------------------------------------------
# Everyone: my classes
# ---------------------------------------------------------------------------

@router.get("/me")
async def my_classes(user: dict = Depends(current_user)):
    """The caller's current memberships. Empty for most users: the UI then shows nothing class-related."""
    sb = _sb()
    rows = [r for r in _rows(sb.table("class_members").select("*").eq("user_id", user["id"]).execute())
            if not r.get("left_at")]
    is_admin = _is_admin(user)
    classes = {}
    ids = sorted({r["class_id"] for r in rows})
    if is_admin:
        classes = {c["id"]: c for c in _rows(sb.table("classes").select("*").execute())}
    elif ids:
        classes = {c["id"]: c for c in _rows(sb.table("classes").select("*").in_("id", ids).execute())}
    out = []
    for r in rows:
        c = classes.get(r["class_id"])
        if not c or (r.get("role") == "student" and c.get("archived_at")):
            continue
        item = {"class_id": c["id"], "name": c.get("name"), "role": r.get("role"),
                "joined_at": r.get("joined_at"), "consent_at": r.get("consent_at"),
                "archived": bool(c.get("archived_at"))}
        if r.get("role") == "teacher":
            item["join_code"] = c.get("join_code")
        out.append(item)
    resp = {"is_admin": is_admin, "classes": out}
    if is_admin:
        resp["all_classes"] = [{"class_id": c["id"], "name": c.get("name"), "join_code": c.get("join_code"),
                                "archived": bool(c.get("archived_at")), "created_at": c.get("created_at")}
                               for c in sorted(classes.values(), key=lambda c: c["id"])]
    return resp


# ---------------------------------------------------------------------------
# Students: join / leave
# ---------------------------------------------------------------------------

class JoinRequest(BaseModel):
    code: str
    consent: bool = False


@router.post("/join")
@limiter.limit("10/minute")
async def join_class(request: Request, body: JoinRequest, user: dict = Depends(current_user)):
    if body.consent is not True:
        raise HTTPException(status_code=400,
                            detail="Please confirm that the teacher can see all tasks you submit in this class.")
    code = normalize_code(body.code)
    if not re.fullmatch(r"[A-Z0-9]{4,16}", code):
        raise HTTPException(status_code=400, detail="That class code is not valid.")
    sb = _sb()
    found = _rows(sb.table("classes").select("*").eq("join_code", code).execute())
    if not found or found[0].get("archived_at"):
        raise HTTPException(status_code=404, detail="That class code is not valid.")
    cls = found[0]
    mine = _rows(sb.table("class_members").select("*").eq("user_id", user["id"]).execute())
    if any(m.get("class_id") != cls["id"] and m.get("role") == "student" and not m.get("left_at")
           for m in mine):
        raise HTTPException(status_code=409, detail="You are already in a class. Leave it before joining another.")
    existing = next((m for m in mine if m.get("class_id") == cls["id"]), None)
    now = _now()
    if existing and existing.get("role") == "teacher":
        raise HTTPException(status_code=409, detail="You are a teacher of this class.")
    if existing and not existing.get("left_at"):
        return {"status": "already_member", "class_id": cls["id"], "name": cls.get("name")}
    fields = {"role": "student", "email": user.get("email") or None, "joined_at": now,
              "consent_at": now, "left_at": None}
    if existing:  # rejoining after leaving: a new membership window starts now
        sb.table("class_members").update(fields).eq("class_id", cls["id"]).eq("user_id", user["id"]).execute()
    else:
        sb.table("class_members").insert({"class_id": cls["id"], "user_id": user["id"], **fields}).execute()
    logger.info(f"user {user['id']} joined class {cls['id']} as student")
    return {"status": "joined", "class_id": cls["id"], "name": cls.get("name")}


@router.post("/{class_id}/leave")
async def leave_class(class_id: int, user: dict = Depends(current_user)):
    m = _membership(class_id, user["id"])
    if not m or m.get("role") != "student" or m.get("left_at"):
        raise HTTPException(status_code=404, detail="You are not a student of this class.")
    _sb().table("class_members").update({"left_at": _now()}) \
        .eq("class_id", class_id).eq("user_id", user["id"]).execute()
    logger.info(f"user {user['id']} left class {class_id}")
    return {"status": "left"}


# ---------------------------------------------------------------------------
# Admin: create a class, add a teacher
# ---------------------------------------------------------------------------

class CreateClassRequest(BaseModel):
    name: str


class AddTeacherRequest(BaseModel):
    email: str


@router.post("")
async def create_class(body: CreateClassRequest, user: dict = Depends(current_user)):
    _require_admin(user)
    name = (body.name or "").strip()
    if not name or len(name) > CLASS_NAME_MAX:
        raise HTTPException(status_code=400, detail=f"Class name must be 1-{CLASS_NAME_MAX} characters.")
    sb = _sb()
    for _ in range(5):
        code = _new_join_code()
        if not _rows(sb.table("classes").select("id").eq("join_code", code).execute()):
            break
    else:
        raise HTTPException(status_code=500, detail="Could not generate a unique join code.")
    rows = _rows(sb.table("classes").insert({"name": name, "join_code": code, "created_by": user["id"]}).execute())
    if not rows:
        raise HTTPException(status_code=500, detail="Could not create the class.")
    logger.info(f"admin {user['id']} created class {rows[0].get('id')}")
    return {"class_id": rows[0]["id"], "name": name, "join_code": code}


def _find_user_by_email(email):
    """Auth user id for an email (admin API, paged); None if there is no such account."""
    admin = _sb().auth.admin
    for page in range(1, 51):
        users = admin.list_users(page=page, per_page=200)
        users = getattr(users, "users", users) or []
        for u in users:
            u_email = u.get("email") if isinstance(u, dict) else getattr(u, "email", None)
            if (u_email or "").strip().lower() == email:
                return u.get("id") if isinstance(u, dict) else getattr(u, "id", None)
        if len(users) < 200:
            return None
    return None


@router.post("/{class_id}/teachers")
async def add_teacher(class_id: int, body: AddTeacherRequest, user: dict = Depends(current_user)):
    _require_admin(user)
    if not _class(class_id):
        raise HTTPException(status_code=404, detail="No such class.")
    email = (body.email or "").strip().lower()
    if "@" not in email:
        raise HTTPException(status_code=400, detail="Enter the teacher's account email.")
    teacher_id = _find_user_by_email(email)
    if not teacher_id:
        raise HTTPException(status_code=404, detail="No account with that email. Ask them to sign up first.")
    sb = _sb()
    fields = {"role": "teacher", "email": email, "left_at": None}
    if _membership(class_id, teacher_id):
        sb.table("class_members").update(fields).eq("class_id", class_id).eq("user_id", teacher_id).execute()
    else:
        sb.table("class_members").insert({"class_id": class_id, "user_id": teacher_id,
                                          "joined_at": _now(), **fields}).execute()
    logger.info(f"admin {user['id']} made {teacher_id} a teacher of class {class_id}")
    return {"status": "ok", "class_id": class_id, "user_id": teacher_id}


# ---------------------------------------------------------------------------
# Teachers: roster, jobs, files
# ---------------------------------------------------------------------------

@router.get("/{class_id}/members")
async def class_members(class_id: int, user: dict = Depends(current_user)):
    cls = _require_teacher(class_id, user)
    rows = _rows(_sb().table("class_members").select("*").eq("class_id", class_id).execute())
    names = _names(r.get("user_id") for r in rows)
    return {
        "class": {"class_id": cls["id"], "name": cls.get("name"), "join_code": cls.get("join_code"),
                  "archived": bool(cls.get("archived_at"))},
        "members": [{"user_id": r.get("user_id"), "role": r.get("role"), "email": r.get("email"),
                     "display_name": names.get(r.get("user_id")), "joined_at": r.get("joined_at"),
                     "consent_at": r.get("consent_at"), "left_at": r.get("left_at")}
                    for r in sorted(rows, key=lambda r: (r.get("role") != "teacher", r.get("joined_at") or ""))],
    }


@router.get("/{class_id}/jobs")
async def class_jobs(class_id: int, user: dict = Depends(current_user)):
    _require_teacher(class_id, user)
    rows = _rows(_sb().table("simulations").select(_JOB_COLUMNS).eq("class_id", class_id)
                 .order("created_at", desc=True).limit(JOB_LIST_LIMIT).execute())
    windows = _student_windows(class_id)
    rows = [r for r in rows if job_in_class(r, class_id, windows)]
    names = _names(r.get("user_id") for r in rows)
    return {"jobs": [_job_summary(r, windows, names) for r in rows]}


@router.get("/{class_id}/jobs/{job_id}")
async def class_job(class_id: int, job_id: int, user: dict = Depends(current_user)):
    _require_teacher(class_id, user)
    job, windows = _class_job(class_id, job_id)
    return _job_detail(job, windows, _names([job.get("user_id")]))


@router.get("/{class_id}/jobs/{job_id}/files")
async def class_job_files(class_id: int, job_id: int, user: dict = Depends(current_user)):
    _require_teacher(class_id, user)
    job, _ = _class_job(class_id, job_id)
    rd = job.get("result_data") or {}
    return {"job_id": job_id, "status": job.get("status"),
            "storage_base_path": rd.get("storage_base_path"), "file_tree": rd.get("file_tree")}


@router.get("/{class_id}/jobs/{job_id}/file-url")
async def class_job_file_url(class_id: int, job_id: int, path: str = Query(..., max_length=1024),
                             user: dict = Depends(current_user)):
    """Short-lived signed URL for one file of a class job (students' files are not readable with the teacher's JWT)."""
    _require_teacher(class_id, user)
    job, _ = _class_job(class_id, job_id)
    path = job_storage_path(path, job.get("user_id"), job_id)
    try:
        url = _signed_url(_sb().storage.from_(BUCKET).create_signed_url(path, SIGNED_URL_SECONDS))
    except Exception as e:
        logger.warning(f"class view: signing {path} failed: {e}")
        url = None
    if not url:
        raise HTTPException(status_code=404, detail="File not found.")
    return {"url": url, "expires_in": SIGNED_URL_SECONDS}
