import base64
import os
import re
import sys
import time
import logging
import subprocess
import signal
import json
import shutil
import threading
import fnmatch
import urllib.request
import urllib.error
from datetime import datetime, timedelta, timezone
from http.server import HTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from supabase import create_client, Client
from allrun_validator import audit_allrun_scripts
from case_lint import lint_hints
import taxonomy
from token_extractor import extract_token_usage

# --- 1. 初始化与配置 ---

# 配置日志，方便我们观察 Worker 的一举一动
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

# Default Codex model when a job names none. gpt-6-luna since 2026-11-24 (owner's
# call: strong results at low cost, and it is the model behind Foam-Agent's
# published FoamBench numbers). Override with DEFAULT_CODEX_MODEL.
DEFAULT_CODEX_MODEL = os.environ.get('DEFAULT_CODEX_MODEL', 'gpt-6-luna')

# --- 新增这两行 ---
from dotenv import load_dotenv
load_dotenv()  # 自动读取同目录下的 .env 文件
# ------------------

# --- Worker identification (for multi-worker setups) ---
# Identity used for controlled-mode affinity (pipeline_state.assigned_worker_id).
# The worker is PID 1 inside its container, so the old default f"worker-{pid}"
# made every worker on every machine "worker-1", and the affinity check could
# never tell GCP from the desktop: a job paused at a checkpoint on one machine
# could be resumed on the other, where its case files do not exist. Case files
# live on the machine's disk and are shared by that machine's replicas, so the
# identity must be per machine and stable across container recreation — set
# WORKER_SITE (e.g. gcp / desktop) in each machine's .env. Unset keeps the old
# behaviour.
WORKER_ID = (os.environ.get("WORKER_ID") or os.environ.get("WORKER_SITE")
             or f"worker-{os.getpid()}")

# --- Foam-Agent 目录配置 ---
FOAM_AGENT_DIR = os.environ.get("FOAM_AGENT_DIR")
if not FOAM_AGENT_DIR:
    logger.error("FATAL: FOAM_AGENT_DIR is not set. Set it in .env to point to the Foam-Agent directory.")
    raise RuntimeError("FOAM_AGENT_DIR is not set in the environment variables.")
FOAM_AGENT_DIR = os.path.abspath(FOAM_AGENT_DIR)
if not os.path.isdir(FOAM_AGENT_DIR):
    logger.error(f"FATAL: FOAM_AGENT_DIR={FOAM_AGENT_DIR} does not exist or is not a directory.")
    raise RuntimeError(f"FOAM_AGENT_DIR={FOAM_AGENT_DIR} does not exist.")
logger.info(f"FOAM_AGENT_DIR resolved to: {FOAM_AGENT_DIR}")

# Simulation subprocess timeout (seconds). Default: 3600 (1 hour).
SIMULATION_TIMEOUT = int(os.environ.get("SIMULATION_TIMEOUT", "3600"))
logger.info(f"Simulation timeout set to {SIMULATION_TIMEOUT} seconds")

# Stale job recovery threshold (seconds).
# A running job older than this is considered stuck and will be reset to 'queued'.
# Defaults to SIMULATION_TIMEOUT + 10 min buffer (for upload/cleanup time).
_default_stale = SIMULATION_TIMEOUT + 600
STALE_JOB_THRESHOLD = int(os.environ.get("STALE_JOB_THRESHOLD", str(_default_stale)))
logger.info(f"Stale job threshold set to {STALE_JOB_THRESHOLD} seconds ({STALE_JOB_THRESHOLD//60} min)")

# How often (seconds) to check DB for cancellation while subprocess is running.
CANCEL_CHECK_INTERVAL = int(os.environ.get("CANCEL_CHECK_INTERVAL", "5"))
logger.info(f"Cancel check interval set to {CANCEL_CHECK_INTERVAL} seconds")

# Pre-run timeout (seconds). Default: 300 (5 minutes). Much shorter than full simulation.
PRE_RUN_TIMEOUT = int(os.environ.get("PRE_RUN_TIMEOUT", "300"))
logger.info(f"Pre-run timeout set to {PRE_RUN_TIMEOUT} seconds")

# Max disk usage per task (bytes). Default: 1024 MB. Task is killed if exceeded.
# Bumped from 400 MB after task #325 hit ENOSPC after 11 Rewrite loops on a
# real heatTransfer case — the agent often produces several tens of MB per
# loop, so 400 was too tight for cases that need deep error correction.
TASK_DISK_LIMIT_BYTES = int(os.environ.get("TASK_DISK_LIMIT_MB", "1024")) * 1024 * 1024
logger.info(f"Task disk limit set to {TASK_DISK_LIMIT_BYTES // (1024*1024)} MB")

# How often (seconds) to check disk usage during subprocess run.
DISK_CHECK_INTERVAL = int(os.environ.get("DISK_CHECK_INTERVAL", "30"))
logger.info(f"Disk check interval set to {DISK_CHECK_INTERVAL} seconds")

# Health check HTTP server port. Set to 0 to disable.
HEALTH_CHECK_PORT = int(os.environ.get("HEALTH_CHECK_PORT", "8001"))

# Default OpenAI-compatible endpoints for non-OpenAI providers, used when the
# user picks BYOK with `qwen` or `deepseek` but doesn't supply an explicit
# `base_url`. Without these, the request goes to api.openai.com and gets
# rejected with "Incorrect API key" — see 2026-05-21 incident
# (zhuge7777@139.com, 10 BYOK failures across qwen/deepseek/openai that were
# all our routing bug, not the user's keys).
PROVIDER_DEFAULT_BASE_URLS = {
    'qwen':     'https://dashscope.aliyuncs.com/compatible-mode/v1',
    'deepseek': 'https://api.deepseek.com',
}

# --- Subscription-Claude bridge (opt-in, machine-specific) ---
# Jobs with llm_config.model_provider == 'claude-bridge' run against a local
# claude-bridge sidecar (platform repo claude-bridge/) that fronts subscription
# Claude Code (`claude -p`, no API key). Only workers with CLAUDE_BRIDGE_URL
# configured can run them; workers without it re-queue the job so a
# bridge-equipped worker (currently: the desktop) picks it up.
CLAUDE_BRIDGE_URL = os.environ.get('CLAUDE_BRIDGE_URL', '').strip()
CLAUDE_BRIDGE_TOKEN = os.environ.get('CLAUDE_BRIDGE_TOKEN', '').strip()

# --- Controlled pipeline: exclusive worker lock ---
# When a worker is bound to a controlled-pipeline job, it must not claim
# other jobs until that job completes/fails/is cancelled.
# Stores the job ID (int/str) or None.
_bound_pipeline_job_id = None
# Timestamp (UTC) when the bound job entered its current checkpoint.
_bound_checkpoint_since = None
# How long (seconds) to wait for user confirmation before auto-failing.
# 2 hours: users may need time to inspect generated files before confirming.
CHECKPOINT_TIMEOUT = int(os.environ.get("CHECKPOINT_TIMEOUT", "7200"))  # 2 h

# Max review→fix iterations in controlled-mode pre-run before giving up.
# 8 chosen after observing real failures (jobs 433/443) where 5 iterations
# weren't enough for the LLM to converge on dictionary/boundary-field fixes.
PRE_RUN_MAX_FIX_ATTEMPTS = int(os.environ.get("PRE_RUN_MAX_FIX_ATTEMPTS", "8"))

# --- Middleware directory configuration ---
MIDDLEWARE_DIR = os.environ.get("MIDDLEWARE_DIR")
if MIDDLEWARE_DIR:
    MIDDLEWARE_DIR = os.path.abspath(MIDDLEWARE_DIR)
    pre_run_module_path = os.path.join(MIDDLEWARE_DIR, "Foam-Agent", "pre-run")
    if os.path.isdir(pre_run_module_path):
        sys.path.insert(0, pre_run_module_path)
        logger.info(f"Middleware pre-run path added to sys.path: {pre_run_module_path}")
    else:
        logger.warning(f"MIDDLEWARE_DIR set but pre-run path not found: {pre_run_module_path}")
else:
    logger.info("MIDDLEWARE_DIR not set, checkpoint pre-run disabled.")

# 从环境变量加载 Supabase 配置
SUPABASE_URL = os.environ.get("SUPABASE_URL")
SUPABASE_SERVICE_KEY = os.environ.get("SUPABASE_SERVICE_KEY")

if not SUPABASE_URL or not SUPABASE_SERVICE_KEY:
    logger.error("FATAL: Supabase credentials are not set in the environment variables.")
    raise RuntimeError("Supabase credentials are not set in the environment variables.")

logger.info("Initializing Supabase client for Worker...")
supabase: Client = create_client(SUPABASE_URL, SUPABASE_SERVICE_KEY)
logger.info(f"Supabase client initialized successfully. WORKER_ID={WORKER_ID}")

# --- Security: subprocess environment and log sanitization ---

# Server-side env vars that must NOT be passed to Foam-Agent subprocess.
# The subprocess only needs: system vars, OpenFOAM vars, and LLM credentials.
_SUBPROCESS_ENV_BLOCKLIST = frozenset({
    'SUPABASE_URL',
    'SUPABASE_SERVICE_KEY',
    'SUPABASE_JWT_SECRET',
    'EXTRA_CORS_ORIGINS',
    'WORKER_ID',
    'HEALTH_CHECK_PORT',
    'WORKER_HEALTH_URL',
    'USER_STORAGE_LIMIT_MB',
    'USER_DAILY_TASK_LIMIT',
    'FOAM_AGENT_HOST_PATH',
    'MIDDLEWARE_HOST_PATH',
    'MIDDLEWARE_DIR',
    'SIMULATION_TIMEOUT',
    'STALE_JOB_THRESHOLD',
    'TASK_DISK_LIMIT_MB',
    'DISK_CHECK_INTERVAL',
    'MCP_SERVER_PORT',
})

# Patterns to redact from simulation.log before uploading to user-accessible storage
_SENSITIVE_LOG_PATTERNS = [
    (re.compile(r'sk-proj-[A-Za-z0-9_-]{20,}'), '[REDACTED_OPENAI_KEY]'),
    (re.compile(r'sk-ant-[A-Za-z0-9_-]{20,}'), '[REDACTED_ANTHROPIC_KEY]'),
    # Generic sk- keys (OpenAI/DeepSeek format, 30+ chars to catch all variants)
    (re.compile(r'(?<![A-Za-z0-9_-])sk-[A-Za-z0-9]{30,}'), '[REDACTED_API_KEY]'),
    # JWT tokens (three dot-separated base64 segments, e.g. Supabase service key)
    (re.compile(r'eyJ[A-Za-z0-9_/+-]{50,}\.[A-Za-z0-9_/+-]{50,}\.[A-Za-z0-9_/+-]{20,}'),
     '[REDACTED_TOKEN]'),
]


def _build_subprocess_env():
    """Build a sanitized environment dict for simulation subprocesses.

    Starts from the current process environment and removes server-side secrets
    (Supabase credentials, worker config, etc.) so that the subprocess cannot
    read or leak them.
    """
    return {k: v for k, v in os.environ.items() if k not in _SUBPROCESS_ENV_BLOCKLIST}


def _sanitize_log_file(log_path):
    """Redact sensitive patterns (API keys, JWT tokens) from a log file in-place.

    Called before uploading simulation.log to user-accessible Supabase Storage
    to prevent accidental credential exposure through subprocess output.
    """
    if not log_path or not os.path.isfile(log_path):
        return
    try:
        with open(log_path, 'r', errors='replace') as f:
            content = f.read()
        redacted = False
        for pattern, replacement in _SENSITIVE_LOG_PATTERNS:
            new_content = pattern.sub(replacement, content)
            if new_content != content:
                redacted = True
                content = new_content
        if redacted:
            with open(log_path, 'w') as f:
                f.write(content)
            logger.warning(f"Sanitized sensitive patterns from {log_path}")
    except Exception as e:
        logger.warning(f"Failed to sanitize log file {log_path}: {e}")


def _diagnose_error_text(text, effective_provider, is_byok=False):
    """Match known error patterns in arbitrary text and return a user-friendly message.

    Args:
        text: Error text to scan (log content or exception message).
        effective_provider: Provider name after BYOK→openai mapping (e.g. 'openai', 'openai-codex').
        is_byok: True if user supplied their own API key / Codex token. Used to
            tailor the error message: BYOK users see "your key invalid", platform
            default users see "platform unavailable".

    Returns a tuple (user_message, error_category) or (None, None) if no known
    pattern is detected.
    """
    if not text:
        return None, None
    lower = text.lower()

    # Rate limit / quota exceeded (OpenAI, Codex, Anthropic, DeepSeek)
    # NOTE: the Codex subscription backend does NOT use any of the OpenAI
    # Platform wordings. It returns
    #   HTTP 429 for https://chatgpt.com/backend-api/codex/responses.
    #   Body: {"error":{"type":"usage_limit_reached",
    #          "message":"The usage limit has been reached","plan_type":"plus",...}}
    # which matched none of the original patterns, so jobs #710-#712
    # (2026-09-05) were logged with error_category=None and billed to the user.
    # Patterns below are copied from that real payload.
    if any(p in lower for p in [
        'rate_limit_exceeded', 'ratelimiterror', 'rate limit reached',
        'too many requests', 'quota exceeded', 'insufficient_quota',
        'you exceeded your current quota',
        'usage_limit_reached', 'usage limit has been reached',
        'http 429', 'error code: 429', 'status 429',
    ]):
        # claude-bridge fronts the platform's own Claude subscription, so its
        # limit is ours, not the user's: the bridge relays it as a 429 whose
        # body carries `claude -p` ("You've hit your 5-hour limit · resets
        # 12:30am"). Seen 2026-11-16 in a replay. Without this it read as a
        # generic, billable rate_limit telling the user to change API keys.
        if 'claude -p' in lower and not is_byok:
            return (
                "The platform's Claude (Opus/Sonnet) usage limit is reached; it resets within "
                "a few hours. This run did not count toward your daily quota. Please try the "
                "default model, or use BYOK with your own API key."
            ), 'bridge_quota_exceeded'
        if effective_provider == 'openai-codex' and not is_byok:
            return (
                "Platform Codex quota temporarily exhausted. "
                "It resets every few hours — please wait and try again, or use BYOK with your own API key."
            ), 'codex_quota_exceeded'
        return (
            "LLM API rate limit or quota exceeded. "
            "Please try again later, or use a different API key / model."
        ), 'rate_limit'

    # Authentication errors
    # Note: avoid bare '401' — it false-matches FAISS similarity scores like 0.401...
    if any(p in lower for p in [
        'authenticationerror', 'invalid api key', 'invalid_api_key',
        'incorrect api key', 'unauthorized', 'http 401', 'status 401',
        'error code: 401', '401 unauthorized', 'token_expired',
        # claude-bridge fronts subscription Claude Code; when its OAuth session
        # dies the bridge reports it as an HTTP 500 whose body carries this
        # text, so it must be matched here (before the 5xx branch below) or it
        # is mistaken for a transient gateway error. Jobs #704/#705/#707.
        'oauth session expired', 'failed to authenticate',
    ]):
        if is_byok:
            # User-provided credential is the problem
            if effective_provider == 'openai-codex':
                return (
                    "Your Codex OAuth token is invalid or expired. "
                    "Codex tokens expire every ~10 days — please re-authenticate and try again, "
                    "or switch to BYOK with a regular API key (OpenAI / Anthropic / DeepSeek)."
                ), 'auth_error_byok'
            return (
                "Your API key is invalid or expired. "
                "Please verify the key in your provider's dashboard and resubmit."
            ), 'auth_error_byok'
        # claude-bridge is platform-side only (never BYOK): a dead `claude -p`
        # OAuth session needs an operator to re-login, so say so explicitly
        # instead of telling the user to "try again later".
        if 'claude -p' in lower or 'oauth session expired' in lower:
            return (
                "The platform's subscription-Claude bridge is not authenticated "
                "(its login session expired). The administrator has been notified. "
                "Please re-run with the default model, or use BYOK with your own API key."
            ), 'bridge_auth_error'

        # Platform default credential is the problem
        return (
            "Platform default model is temporarily unavailable (authentication failed). "
            "The administrator has been notified. "
            "Meanwhile you can use BYOK with your own API key to keep working."
        ), 'auth_error_platform'

    # Upstream 5xx / connection resets from the LLM gateway. Transient and on
    # the provider's side; Foam-Agent classes these as "non-throttling" and
    # kills the whole job without retrying (see docs Foam-Agent-Comments §9).
    # 2 such failures in the 2026-08-14 review — the user should not be charged.
    if any(p in lower for p in [
        'http 500 for', 'http 502 for', 'http 503 for', 'http 504 for',
        'error code: 500', 'error code: 502', 'error code: 503', 'error code: 504',
        'upstream connect error', 'connection termination',
        'bad gateway', 'service unavailable', 'internal server error',
    ]):
        return (
            "The LLM provider's gateway returned a temporary error (5xx) and "
            "Foam-Agent does not retry these, so the run stopped early. "
            "This is not a problem with your prompt — please just resubmit."
        ), 'llm_upstream_error'

    # Empty / truncated streamed responses from the LLM. Same class of problem:
    # transient, platform-side, no retry. 5 such failures in the same review.
    if any(p in lower for p in [
        'empty response; expected json', 'response ended prematurely',
        'incomplete chunked read', 'chunkedencodingerror',
    ]):
        return (
            "The LLM returned an empty or truncated response and Foam-Agent "
            "stopped instead of retrying. This is a transient platform-side "
            "issue, not a problem with your prompt — please just resubmit."
        ), 'llm_response_error'

    return None, None


def _diagnose_subprocess_failure(log_path, effective_provider, is_byok=False):
    """Scan a subprocess log file for known error patterns.

    Thin wrapper around _diagnose_error_text() that loads the file first.
    Returns (user_message, error_category) or (None, None).
    """
    if not log_path or not os.path.isfile(log_path):
        return None, None
    try:
        with open(log_path, 'r', errors='replace') as f:
            content = f.read()
    except Exception:
        return None, None
    return _diagnose_error_text(content, effective_provider, is_byok)


def _check_platform_codex_token():
    """Validate the platform Codex OAuth token at startup.

    Reads ``$CODEX_HOME/auth.json`` (default ``~/.codex/auth.json``), parses
    ``access_token`` as a JWT, and inspects the ``exp`` claim. Catches the
    common failure that caused the 2026-04-09 incident (mass auth_error_platform
    when the platform's ChatGPT Plus codex token silently expired).

    Returns dict {status, detail} where status ∈ {healthy, expiring_soon,
    expired, missing, malformed}.
    """
    codex_home = os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")
    auth_path = os.path.join(codex_home, "auth.json")
    if not os.path.isfile(auth_path):
        return {"status": "missing", "detail": f"no auth.json at {auth_path}"}
    try:
        with open(auth_path) as f:
            data = json.load(f)
    except Exception as e:
        return {"status": "malformed", "detail": f"cannot parse {auth_path}: {e}"}
    token = (data or {}).get("access_token") or ""
    parts = token.split(".")
    if len(parts) != 3:
        return {"status": "malformed", "detail": "access_token is not a JWT"}
    try:
        payload_b64 = parts[1] + "=" * (-len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(payload_b64))
    except Exception as e:
        return {"status": "malformed", "detail": f"cannot decode JWT payload: {e}"}
    exp = payload.get("exp")
    if not exp:
        return {"status": "malformed", "detail": "JWT missing exp claim"}
    expires_at = datetime.fromtimestamp(exp, tz=timezone.utc)
    now = datetime.now(timezone.utc)
    if expires_at < now:
        return {"status": "expired",
                "detail": f"token expired at {expires_at.isoformat()} ({now - expires_at} ago)"}
    delta = expires_at - now
    if delta.total_seconds() < 86400:
        return {"status": "expiring_soon",
                "detail": f"token expires at {expires_at.isoformat()} (in {delta})"}
    return {"status": "healthy",
            "detail": f"token valid until {expires_at.isoformat()}"}



# --- claude-bridge preflight ---
# The bridge's GET handler answers 200 unconditionally without ever invoking
# `claude -p`, so a dead OAuth session still looks healthy there. On 2026-08-31
# that cost three user submissions (#704/#705/#707): every job marched to the
# planner node and died on
#   500 - claude -p rc=1: 'Failed to authenticate: OAuth session expired ...'
# Only a real completion exercises the login, so that is what we probe with.
_BRIDGE_HEALTH_TTL = 300  # seconds; a dead session needs a human, so don't spam
_bridge_health_cache = {"checked_at": 0.0, "result": None}


def _check_claude_bridge(force=False):
    """Probe the claude-bridge sidecar with a minimal real completion.

    Returns dict {status, detail} where status is one of:
      healthy      — bridge answered a completion
      auth_expired — bridge is up but its Claude login is dead (needs operator)
      unreachable  — no bridge listening (sidecar down / wrong URL)
      error        — bridge answered with some other failure
      disabled     — CLAUDE_BRIDGE_URL not configured on this worker

    Cached for _BRIDGE_HEALTH_TTL seconds unless force=True.
    """
    if not CLAUDE_BRIDGE_URL:
        return {"status": "disabled", "detail": "CLAUDE_BRIDGE_URL not set"}

    now = time.time()
    cached = _bridge_health_cache["result"]
    if not force and cached and (now - _bridge_health_cache["checked_at"]) < _BRIDGE_HEALTH_TTL:
        return cached

    url = CLAUDE_BRIDGE_URL.rstrip("/") + "/chat/completions"
    body = json.dumps({
        "model": "haiku",  # cheapest model the bridge will pass through
        "messages": [{"role": "user", "content": "reply with the single word OK"}],
        "max_tokens": 16,
    }).encode()
    req = urllib.request.Request(
        url, data=body, method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {CLAUDE_BRIDGE_TOKEN or 'sk-bridge-local'}",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=90) as resp:
            payload = json.loads(resp.read().decode("utf-8", "replace"))
        content = (payload.get("choices") or [{}])[0].get("message", {}).get("content", "")
        result = {"status": "healthy", "detail": f"bridge answered: {content[:40]!r}"}
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:300]
        lower = detail.lower()
        if "oauth session expired" in lower or "failed to authenticate" in lower:
            result = {"status": "auth_expired", "detail": detail}
        else:
            result = {"status": "error", "detail": f"HTTP {e.code}: {detail}"}
    except urllib.error.URLError as e:
        result = {"status": "unreachable", "detail": f"{url}: {e.reason}"}
    except Exception as e:
        result = {"status": "error", "detail": f"{type(e).__name__}: {str(e)[:200]}"}

    _bridge_health_cache["checked_at"] = now
    _bridge_health_cache["result"] = result
    return result


# --- 2. 辅助函数：文件树构建和上传 ---

def build_file_tree(directory_path):
    """
    递归扫描目录，构建文件树结构。

    返回格式：
    {
        "files": [
            {"path": "prompt.txt", "name": "prompt.txt", "size": 1234, "type": "txt"},
            {"path": "output/Allrun", "name": "Allrun", "size": 5678, "type": "sh"},
            ...
        ],
        "directories": [
            {"path": "output", "name": "output"},
            {"path": "output/0", "name": "0"},
            ...
        ]
    }
    """
    file_tree = {
        "files": [],
        "directories": []
    }

    base_path = Path(directory_path)
    if not base_path.exists():
        logger.warning(f"Directory {directory_path} does not exist")
        return file_tree

    # Directories to exclude from file tree (sensitive or ephemeral)
    excluded_dirs = {'.codex_auth'}

    # 使用os.walk遍历所有文件和目录
    for root, dirs, files in os.walk(directory_path):
        # Skip excluded directories (modifying dirs in-place prunes os.walk)
        dirs[:] = [d for d in dirs if d not in excluded_dirs]

        # 计算相对于base_path的路径
        rel_root = os.path.relpath(root, directory_path)

        # 添加目录信息（排除根目录）
        if rel_root != '.':
            file_tree["directories"].append({
                "path": rel_root.replace('\\', '/'),  # 统一使用正斜杠
                "name": os.path.basename(root)
            })

        # 添加文件信息
        for file in files:
            file_path = os.path.join(root, file)
            rel_file_path = os.path.relpath(file_path, directory_path)

            try:
                file_size = os.path.getsize(file_path)
                # 根据文件扩展名判断文件类型
                _, ext = os.path.splitext(file)
                file_type = ext[1:].lower() if ext else 'unknown'

                file_tree["files"].append({
                    "path": rel_file_path.replace('\\', '/'),  # 统一使用正斜杠
                    "name": file,
                    "size": file_size,
                    "type": file_type
                })
            except Exception as e:
                logger.warning(f"Failed to get info for file {file_path}: {e}")

    # 按路径排序，便于前端显示
    file_tree["files"].sort(key=lambda x: x["path"])
    file_tree["directories"].sort(key=lambda x: x["path"])

    logger.info(f"Built file tree for {directory_path}: {len(file_tree['files'])} files, {len(file_tree['directories'])} directories")
    return file_tree


def get_content_type(file_type):
    """
    根据文件扩展名返回 MIME 类型。
    """
    content_types = {
        'txt': 'text/plain',
        'log': 'text/plain',
        'err': 'text/plain',
        'out': 'text/plain',
        'dict': 'text/plain',
        'boundary': 'text/plain',
        'json': 'application/json',
        'xml': 'application/xml',
        'py': 'text/x-python',
        'sh': 'text/x-shellscript',
        'c': 'text/x-c',
        'cpp': 'text/x-c++',
        'h': 'text/x-c',
        'hpp': 'text/x-c++',
        'csv': 'text/csv',
        'html': 'text/html',
        'md': 'text/markdown',
        'pdf': 'application/pdf',
        'zip': 'application/zip',
        'foam': 'text/plain',  # ParaView文件
        'vtk': 'application/octet-stream',
        'png': 'image/png',
        'jpg': 'image/jpeg',
        'jpeg': 'image/jpeg',
        'gif': 'image/gif',
        'svg': 'image/svg+xml',
    }
    return content_types.get(file_type, 'application/octet-stream')


def upload_directory_to_storage(local_dir, storage_base_path, supabase_client):
    """
    将本地目录中的所有文件上传到 Supabase Storage。

    参数:
        local_dir: 本地目录路径（如 "runs/10"）
        storage_base_path: Storage中的基础路径（如 "public/{user_id}/10"）
        supabase_client: Supabase客户端实例

    返回:
        (uploaded_count, failed_count, total_bytes): 成功/失败的文件数量和总字节数
    """
    uploaded_count = 0
    failed_count = 0
    total_bytes = 0

    base_path = Path(local_dir)
    if not base_path.exists():
        logger.error(f"Local directory {local_dir} does not exist")
        return uploaded_count, failed_count, total_bytes

    # Directories to exclude from upload (sensitive or ephemeral)
    excluded_dirs = {'.codex_auth'}

    # 遍历所有文件
    for root, dirs, files in os.walk(local_dir):
        # Skip excluded directories (modifying dirs in-place prunes os.walk)
        dirs[:] = [d for d in dirs if d not in excluded_dirs]

        for file in files:
            local_file_path = os.path.join(root, file)

            # 计算相对于local_dir的路径
            rel_file_path = os.path.relpath(local_file_path, local_dir)
            storage_file_path = f"{storage_base_path}/{rel_file_path}".replace('\\', '/')

            try:
                # 读取文件内容
                with open(local_file_path, 'rb') as f:
                    file_content = f.read()
                total_bytes += len(file_content)

                # 获取文件类型
                _, ext = os.path.splitext(file)
                file_type = ext[1:].lower() if ext else 'unknown'
                content_type = get_content_type(file_type)

                # 上传到Storage
                # 注意：如果文件已存在，需要先删除或使用upsert
                try:
                    # 尝试删除已存在的文件（如果有）
                    supabase_client.storage.from_("simulation_results").remove([storage_file_path])
                except Exception:
                    pass  # Ignore if file doesn't exist

                # 上传文件
                supabase_client.storage.from_("simulation_results").upload(
                    path=storage_file_path,
                    file=file_content,
                    file_options={"content-type": content_type}
                )

                uploaded_count += 1
                if uploaded_count % 10 == 0:  # 每上传10个文件记录一次
                    logger.info(f"Uploaded {uploaded_count} files...")

            except Exception as e:
                failed_count += 1
                logger.error(f"Failed to upload file {local_file_path} to {storage_file_path}: {e}")
                # 继续上传其他文件，不因单个文件失败而中断

    logger.info(f"Upload complete: {uploaded_count} files uploaded, {failed_count} files failed, {total_bytes} bytes total")
    return uploaded_count, failed_count, total_bytes


# --- 3. Stale job recovery ---

def recover_stale_jobs():
    """
    Recover jobs stuck in 'running' status due to a previous Worker crash.

    Finds ALL 'running' jobs and checks if their created_at is older than
    STALE_JOB_THRESHOLD (default: 2 hours). Uses created_at instead of
    updated_at because the cancel-check polling loop updates updated_at
    continuously, making it unreliable for staleness detection.

    Called once at Worker startup.
    """
    try:
        response = _select_running_jobs()

        if not response.data:
            logger.info("No stale jobs found during startup recovery.")
            return

        now = datetime.now(timezone.utc)
        stale_jobs = []
        for job in response.data:
            if job.get('run_on', 'platform') != 'platform':
                continue  # runs on the owner's computer (runner_api.py), not on a worker
            try:
                created = datetime.fromisoformat(job['created_at'].replace('Z', '+00:00'))
                age_seconds = (now - created).total_seconds()
                if age_seconds > STALE_JOB_THRESHOLD:
                    job['_age_hours'] = age_seconds / 3600
                    stale_jobs.append(job)
            except Exception:
                stale_jobs.append(job)  # Can't parse date → treat as stale

        if not stale_jobs:
            logger.info(f"No stale jobs found ({len(response.data)} running job(s) are within threshold).")
            return

        logger.warning(f"Found {len(stale_jobs)} stale job(s) stuck in 'running' status.")

        for job in stale_jobs:
            job_id = job['id']
            age_h = job.get('_age_hours', '?')
            logger.warning(
                f"Recovering stale job {job_id} "
                f"(created {age_h:.1f}h ago, threshold {STALE_JOB_THRESHOLD/3600:.1f}h). "
                f"Resetting to 'queued'."
            )
            # Clear worker affinity so any available worker can pick it up.
            # Fetch current pipeline_state to remove assigned_worker_id.
            full_job = supabase.table('simulations').select(
                'pipeline_state'
            ).eq('id', job_id).execute()
            update_data = {'status': 'queued'}
            if full_job.data:
                ps = full_job.data[0].get('pipeline_state') or {}
                if ps.pop('assigned_worker_id', None):
                    update_data['pipeline_state'] = ps
                    logger.info(f"Stale job {job_id}: cleared worker affinity.")
            supabase.table('simulations').update(update_data).eq('id', job_id).execute()
            logger.info(f"Stale job {job_id} reset to 'queued' successfully.")

    except Exception as e:
        logger.error(f"Error during stale job recovery: {e}", exc_info=True)


def _select_running_jobs():
    """Running jobs with run_on when the column exists (sql/local_runner.sql);
    before that migration every job is a platform job."""
    try:
        return (supabase.table('simulations').select('id, created_at, run_on')
                .eq('status', 'running').execute())
    except Exception as e:
        if 'run_on' not in str(e):
            raise
        return (supabase.table('simulations').select('id, created_at')
                .eq('status', 'running').execute())


def _release_local_job(job):
    """A platform worker must never run a run_on='local' job (it would use the
    platform's credentials and machine). claim_next_job() filters them out once
    sql/local_runner.sql is applied; this is the safety net if the function
    was not updated. Returns True when the job was handed back."""
    if job.get('run_on', 'platform') == 'platform':
        return False
    logger.error(
        f"[{WORKER_ID}] claim_next_job() returned local-runner job {job['id']} — "
        f"the claim_next_job() function lacks the run_on filter from "
        f"sql/local_runner.sql. Handing the job back."
    )
    supabase.table('simulations').update({'status': 'queued'}) \
        .eq('id', job['id']).eq('status', 'running').execute()
    return True


# --- 3c. Local-runner jobs whose runner went silent ---
# A run_on='local' job runs on the user's computer (runner_api.py). If that
# runner dies mid-job nothing else would ever finish the row, so a job whose
# runner has not been heard from (runners.last_seen_at, refreshed by every
# runner call) for LOCAL_RUNNER_TIMEOUT_MIN is failed. Every worker runs the
# check; the conditional update makes it idempotent.
LOCAL_RUNNER_TIMEOUT = int(os.environ.get('LOCAL_RUNNER_TIMEOUT_MIN', '30')) * 60
ORPHAN_CHECK_INTERVAL = 300
_last_orphan_check = 0.0


def _parse_iso(value):
    try:
        return datetime.fromisoformat(str(value).replace('Z', '+00:00')) if value else None
    except ValueError:
        return None


def expire_orphaned_local_jobs():
    global _last_orphan_check
    now = time.time()
    if now - _last_orphan_check < ORPHAN_CHECK_INTERVAL:
        return
    _last_orphan_check = now
    try:
        jobs = (supabase.table('simulations')
                .select('id, runner_id, updated_at, result_data')
                .eq('status', 'running').eq('run_on', 'local').execute()).data or []
        if not jobs:
            return
        runner_ids = sorted({j['runner_id'] for j in jobs if j.get('runner_id')})
        seen = {}
        if runner_ids:
            rows = (supabase.table('runners').select('id, last_seen_at')
                    .in_('id', runner_ids).execute()).data or []
            seen = {r['id']: _parse_iso(r.get('last_seen_at')) for r in rows}
        cutoff = datetime.now(timezone.utc) - timedelta(seconds=LOCAL_RUNNER_TIMEOUT)
        minutes = LOCAL_RUNNER_TIMEOUT // 60
        for job in jobs:
            stamps = [t for t in (seen.get(job.get('runner_id')), _parse_iso(job.get('updated_at'))) if t]
            if stamps and max(stamps) >= cutoff:
                continue
            rd = dict(job.get('result_data') or {})
            rd.update({
                'error': (f"The runner on your computer stopped responding (nothing heard for over "
                          f"{minutes} minutes), so this task was stopped. Check that Docker and the "
                          f"runner are still running, then submit the task again."),
                'error_category': 'runner_offline',
            })
            done = (supabase.table('simulations')
                    .update({'status': 'failed', 'result_data': rd,
                             'updated_at': datetime.now(timezone.utc).isoformat()})
                    .eq('id', job['id']).eq('status', 'running').eq('run_on', 'local').execute()).data
            if done:
                logger.warning(f"[{WORKER_ID}] Local job {job['id']}: runner silent > {minutes} min, marked failed")
    except Exception as e:
        if 'run_on' in str(e) or 'runners' in str(e):
            return  # sql/local_runner.sql not applied yet: there are no local jobs
        logger.error(f"Orphaned local-job check failed: {e}", exc_info=True)


# --- 4. Purge & TTL auto-expiry ---

# Throttle: run at most once per hour
_last_purge_time = 0.0
PURGE_INTERVAL = 3600       # seconds between purge runs
PURGE_RETENTION_DAYS = 7    # keep soft-deleted rows for 7 days before hard-delete


def _ttl_days(name, default):
    """Days before a finished task is auto-expired; 0 (or less) turns it off.
    Users' own deletions are purged after PURGE_RETENTION_DAYS either way."""
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        logger.warning(f"{name}={os.environ.get(name)!r} is not an integer; using {default}")
        return default


# Owner's call 2026-11-24: Storage use is ~5 GB of 100 GB, so production sets
# both to 0 and keeps every task; the defaults are the old 30/90 days.
TTL_FAILED_DAYS = _ttl_days("TTL_FAILED_DAYS", 30)         # failed/cancelled
TTL_COMPLETED_DAYS = _ttl_days("TTL_COMPLETED_DAYS", 90)   # completed


def run_purge_cycle():
    """
    Single throttled entry point for all purge/TTL work.
    Runs at most once per PURGE_INTERVAL seconds.
    1. Auto-expire old tasks (soft-delete via TTL)
    2. Hard-delete tasks whose deleted_at is older than PURGE_RETENTION_DAYS
    """
    global _last_purge_time
    now = time.time()
    if now - _last_purge_time < PURGE_INTERVAL:
        return
    _last_purge_time = now

    _purge_expired_simulations()
    _purge_deleted_simulations()


def _purge_expired_simulations():
    """
    Auto-expire old simulations by setting deleted_at (soft-delete).
    - failed/cancelled tasks older than TTL_FAILED_DAYS
    - completed tasks older than TTL_COMPLETED_DAYS
    """
    now_utc = datetime.now(timezone.utc)

    try:
        expired_failed = expired_completed = 0
        # 1. Auto-expire failed/cancelled > TTL_FAILED_DAYS (0 = keep forever)
        if TTL_FAILED_DAYS > 0:
            failed_cutoff = (now_utc - timedelta(days=TTL_FAILED_DAYS)).isoformat()
            resp1 = (
                supabase.table('simulations')
                .update({'deleted_at': now_utc.isoformat()})
                .is_('deleted_at', 'null')
                .in_('status', ['failed', 'cancelled'])
                .lt('created_at', failed_cutoff)
                .execute()
            )
            expired_failed = len(resp1.data) if resp1.data else 0

        # 2. Auto-expire completed > TTL_COMPLETED_DAYS (0 = keep forever)
        if TTL_COMPLETED_DAYS > 0:
            completed_cutoff = (now_utc - timedelta(days=TTL_COMPLETED_DAYS)).isoformat()
            resp2 = (
                supabase.table('simulations')
                .update({'deleted_at': now_utc.isoformat()})
                .is_('deleted_at', 'null')
                .eq('status', 'completed')
                .lt('created_at', completed_cutoff)
                .execute()
            )
            expired_completed = len(resp2.data) if resp2.data else 0

        if expired_failed or expired_completed:
            logger.info(f"TTL auto-expire: {expired_failed} failed/cancelled, {expired_completed} completed tasks marked for deletion")

    except Exception as e:
        logger.error(f"TTL auto-expire: error: {e}", exc_info=True)


def _remove_storage_directory(prefix):
    """
    Recursively list and remove all files under a Supabase Storage prefix.
    Supabase list() only returns one level, so we must recurse into subdirectories.
    """
    bucket = supabase.storage.from_('simulation_results')
    listed = bucket.list(prefix)
    if not listed:
        return

    files = []
    for item in listed:
        item_path = f"{prefix}/{item['name']}"
        if item.get('id') is None:
            # Directory entry (no id) — recurse
            _remove_storage_directory(item_path)
        else:
            files.append(item_path)

    if files:
        bucket.remove(files)


_archive_warned = False


def _archive_simulation(row):
    """Write the permanent usage record for a task that is about to be deleted.

    The TTL purge is the last moment a task exists. Until 2026-09-22 nothing ran
    here, so ~90% of all tasks ever submitted (766 created, 76 left) vanished
    with no trace of when they ran, by whom, or in what CFD area — and Supabase
    backups could not help, since they only reach back 7 days.

    Keeps derived shape only (length, language, domain tags): prompts and
    results still expire on schedule, statistics do not. Returns True on
    success; the caller keeps the row for a later retry when this fails, so a
    missing table means data waits rather than disappearing.
    """
    global _archive_warned
    rd = row.get('result_data') or {}
    lc = row.get('llm_config') or {}
    stats = rd.get('upload_stats') or {}
    shape = taxonomy.summarize(row.get('prompt'))
    record = {
        'id': row['id'],
        'user_id': row.get('user_id'),
        'created_at': row.get('created_at'),
        'finished_at': row.get('updated_at'),
        'status': row.get('status'),
        'error_category': rd.get('error_category'),
        'model_provider': lc.get('model_provider'),
        'model_version': lc.get('model_version'),
        'pipeline_mode': row.get('pipeline_mode'),
        'timeout_minutes': row.get('timeout_minutes'),
        'prompt_len': shape['prompt_len'],
        'prompt_lang': shape['prompt_lang'],
        'domain_tags': shape['domain_tags'],
        'is_platform_test': shape['is_platform_test'],
        'files_uploaded': stats.get('uploaded'),
        'bytes_uploaded': stats.get('total_bytes'),
        'user_rating': row.get('user_rating'),
        'archive_source': 'purge',
    }
    try:
        supabase.table('simulation_archive').upsert(record, on_conflict='id').execute()
        return True
    except Exception as e:
        if not _archive_warned:
            logger.error(
                f"Purge: cannot write simulation_archive ({e}). Apply "
                f"sql/simulation_archive.sql in the Supabase SQL editor. Rows stay "
                f"soft-deleted (Storage is still freed) and will be archived on a "
                f"later cycle — nothing is lost, but the table will grow until then."
            )
            _archive_warned = True
        return False


def _purge_deleted_simulations():
    """
    Hard-delete simulations where deleted_at is older than PURGE_RETENTION_DAYS.
    Cleanup order: Supabase Storage files -> local runs/ directory -> DB row.
    """
    cutoff = (datetime.now(timezone.utc) - timedelta(days=PURGE_RETENTION_DAYS)).isoformat()
    try:
        response = (
            supabase.table('simulations')
            .select('id, user_id, result_data, mesh_file, parameters, prompt, status, created_at, '
                    'updated_at, llm_config, pipeline_mode, timeout_minutes, user_rating')
            .not_.is_('deleted_at', 'null')
            .lt('deleted_at', cutoff)
            .execute()
        )
        rows = response.data
        if not rows:
            logger.info("Purge: no expired soft-deleted simulations.")
            return

        logger.info(f"Purge: found {len(rows)} simulation(s) to hard-delete.")

        for row in rows:
            job_id = row['id']
            user_id = row.get('user_id')
            result_data = row.get('result_data') or {}

            # 1. Delete files from Supabase Storage (recursive).
            # Fall back to canonical path for older rows missing storage_base_path
            # (the upload code consistently uses f"public/{user_id}/{job_id}").
            storage_base = result_data.get('storage_base_path')
            if not storage_base and user_id:
                storage_base = f"public/{user_id}/{job_id}"

            storage_clean = True
            if storage_base:
                try:
                    _remove_storage_directory(storage_base)
                    # Verify the directory is actually empty before allowing DB delete.
                    remaining = supabase.storage.from_('simulation_results').list(storage_base)
                    if remaining:
                        storage_clean = False
                        logger.warning(
                            f"Purge: Storage path {storage_base} still has {len(remaining)} entries; "
                            f"keeping DB row {job_id} for retry next cycle"
                        )
                    else:
                        logger.info(f"Purge: removed Storage files for job {job_id}")
                except Exception as e:
                    storage_clean = False
                    logger.warning(
                        f"Purge: failed to remove Storage files for job {job_id}: {e}; "
                        f"keeping DB row for retry next cycle"
                    )
            elif not user_id:
                # No user_id and no storage_base_path — refuse to delete (would orphan Storage).
                storage_clean = False
                logger.warning(f"Purge: job {job_id} has no user_id and no storage_base_path; keeping DB row")

            # 2. Delete uploaded mesh file from Supabase Storage
            mesh_file = row.get('mesh_file') or {}
            mesh_path = mesh_file.get('storage_path')
            mesh_clean = True
            if mesh_path:
                try:
                    supabase.storage.from_('simulation_results').remove([mesh_path])
                    logger.info(f"Purge: removed mesh file {mesh_path} for job {job_id}")
                except Exception as e:
                    mesh_clean = False
                    logger.warning(f"Purge: failed to remove mesh file for job {job_id}: {e}")

            # 2b. Same for an uploaded existing case (.zip) — the user's own
            # upload, so it goes with the task like the mesh does.
            case_path = ((row.get('parameters') or {}).get('case_archive') or {}).get('storage_path')
            if case_path:
                try:
                    supabase.storage.from_('simulation_results').remove([case_path])
                    logger.info(f"Purge: removed case archive {case_path} for job {job_id}")
                except Exception as e:
                    mesh_clean = False
                    logger.warning(f"Purge: failed to remove case archive for job {job_id}: {e}")

            # 3. Delete local runs/ directory (best-effort; not a gate for DB delete)
            local_run_dir = os.path.join(FOAM_AGENT_DIR, "runs", str(job_id))
            if os.path.isdir(local_run_dir):
                try:
                    shutil.rmtree(local_run_dir)
                    logger.info(f"Purge: removed local dir {local_run_dir}")
                except Exception as e:
                    logger.warning(f"Purge: failed to remove local dir {local_run_dir}: {e}")

            # 4. Archive the usage record before the row is gone for good.
            archived = _archive_simulation(row)

            # 5. Delete DB row only if cloud storage cleanup actually succeeded
            # AND the usage record is safely archived. Otherwise leave the
            # soft-deleted row in place; the next purge cycle retries.
            if storage_clean and mesh_clean and archived:
                try:
                    supabase.table('simulations').delete().eq('id', job_id).execute()
                    logger.info(f"Purge: hard-deleted simulation {job_id} from DB")
                except Exception as e:
                    logger.error(f"Purge: failed to delete DB row for job {job_id}: {e}")

    except Exception as e:
        logger.error(f"Purge: error during purge cycle: {e}", exc_info=True)



# --- 5. Cancellation helpers ---

def check_job_cancelled(job_id):
    """Check if a job has been cancelled by the user (status == 'cancelled' in DB)."""
    try:
        response = supabase.table('simulations').select('status').eq('id', job_id).execute()
        if response.data and response.data[0]['status'] == 'cancelled':
            return True
    except Exception as e:
        logger.warning(f"Job {job_id}: failed to check cancel status: {e}")
    return False


def _kill_process_tree(process):
    """
    Kill a subprocess and all its children by sending signals to the process group.
    Uses SIGTERM first (graceful), then SIGKILL (force) if still alive after 10s.
    Requires the process to have been started with start_new_session=True.
    """
    try:
        pgid = os.getpgid(process.pid)
    except ProcessLookupError:
        return  # Already dead
    try:
        os.killpg(pgid, signal.SIGTERM)
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        os.killpg(pgid, signal.SIGKILL)
        process.wait()
    except ProcessLookupError:
        pass  # Already dead


# --- 6. Prompt pre-check ---

import re as _re

# OpenFOAM version patterns: "openfoam 13", "OF13", "openfoam v13", "of 13", etc.
# We detect versions that are NOT v10 (the platform version).
# Must require the full word "openfoam" — bare "of" matches noisy phrases like
# "of 300K" / "Reynolds of 4000" / "molWeight of 28.9" and produces false
# positives that previously hid the lack of platform-note injection in
# controlled mode (see Task 433/434 root-cause analysis).
# Limit to 1-2 digit versions (OF Foundation goes up to v13 currently).
_OF_VERSION_RE = _re.compile(
    r'\bopenfoam[-\s_]*(?:v|version\s*)?(\d{1,2})(?!\d)',
    _re.IGNORECASE
)

# Convergence tolerance pattern: "1e-7", "10^-8", "10的-7次方", "残差.*1e-7"
_CONVERGENCE_RE = _re.compile(
    r'(?:residual|残差|convergence|收敛).*?'
    r'(?:1e-?(\d+)|10\^-?(\d+)|10的-?(\d+)次)',
    _re.IGNORECASE
)

# Platform capabilities note — always appended so Foam-Agent knows constraints.
# v10 syntax + compressible thermal gotchas verified empirically against Tasks
# 433/443/458/459/465 (buoyantFoam). Each line is here because removing it
# caused a real failure on a real user task — keep it terse but don't trim.
_PLATFORM_NOTE = (
    "[PLATFORM CONSTRAINTS] "
    "OpenFOAM v10 — use v10 API and syntax (not v11/v12/v13). "
    "Single-core serial only — no decomposePar / runParallel. "
    "Mesh: warn if > 2M cells. "
    # Upstream Foam-Agent treats any "Failed N mesh checks" as fatal, and
    # -allGeometry flags every snappyHexMesh/hexRef8 refinement boundary as
    # "concave (using face planes)" — a known false positive that ends the
    # workflow at mesh review (replayed user case, 2026-11-15; fix proposed
    # upstream). Plain checkMesh still catches real defects.
    "Check meshes with plain 'checkMesh' — not 'checkMesh -allGeometry', whose "
    "concave-cell test misfires on refined meshes. "
    "snappyHexMesh OK with searchable primitives (Box/Cylinder/Sphere/etc.), "
    "but NO STL generation — if needed, ask user to upload a Gmsh .msh. "
    f"Max output: {{}}" "MB; use purgeWrite. "
    # v10 syntax (always)
    "v10: 'stopAt endTime' (not maxClockTime); 'Gauss upwind' (not 'bounded Gauss'). "
    # Initial conditions: avoid #codeStream (sandboxed root user blocks runtime
    # C++ compilation — see Foam-Agent-Comments.md §6).
    "Non-uniform initial conditions: use setFields + setFieldsDict. "
    "Do NOT use #codeStream — runtime C++ compilation is blocked in this sandbox. "
    # Compressible thermal solvers (buoyantFoam, rhoPimpleFoam, etc.).
    "Compressible thermal solvers (buoyantFoam, rhoPimpleFoam, etc.) require: "
    "(1) wall function patch types with 'compressible::' prefix "
    "(e.g. compressible::alphatJayatillekeWallFunction, NOT alphatWallFunction); "
    "(2) fvSolution.solvers final-iteration entries for PIMPLE "
    "(rhoFinal, pFinal, p_rghFinal, UFinal, hFinal, kFinal, epsilonFinal, TFinal as applicable); "
    "(3) fvSchemes.divSchemes MUST include 'div(phi,K) Gauss linear' and "
    "'div(phi,Ekp) Gauss linear' (kinetic / total energy projection); "
    "(4) the turbulence dissipation div term uses the COMPRESSIBLE form "
    "'div(((rho*nuEff)*dev2(T(grad(U))))) Gauss linear' "
    "(NOT the incompressible 'div((muEff*dev2(T(grad(U)))))')."
)


# Supersonic / shock flows (rhoCentralFoam). Root cause of #870 (Mach 3
# cylinder, 2026-12-13): (1) the whole domain initialised at the freestream
# velocity sucks the leeward side of the body to near-vacuum and the solver
# dies in sqrt() within ~2e-5 s; (2) fvSchemes written rhoPimpleFoam-style
# without reconstruct(...) entries, so the shock hits the body with unlimited
# linear reconstruction. Foam-Agent's repair loop kept editing div(phi,U),
# which rhoCentralFoam never reads. Both fixes together made the case run.
_SUPERSONIC_RE = _re.compile(
    r'rhocentralfoam|supersonic|hypersonic|bow.?shock|超音速|超声速|高超声速|弓形激波|激波',
    _re.IGNORECASE)
_MACH_RE = _re.compile(r'(?:\bmach|马赫数?|\bma\b)\s*(?:number|数)?\s*[-=:≈≥>]?\s*(\d+(?:\.\d+)?)',
                       _re.IGNORECASE)
_SUPERSONIC_NOTE = (
    "Supersonic flow with shocks: if you use rhoCentralFoam, "
    "(1) system/fvSchemes interpolationSchemes MUST contain "
    "'reconstruct(rho) vanLeer; reconstruct(U) vanLeerV; reconstruct(T) vanLeer;' "
    "(as in the v10 forwardStep tutorial) — rhoCentralFoam does not read div(phi,U), and "
    "unlimited linear reconstruction crashes when the shock reaches the body; "
    "(2) for a blunt/bluff body, start from rest: 0/U internalField uniform (0 0 0) with "
    "p and T at freestream values, and let the supersonic inlet carry the flow in. "
    "Initialising the whole domain at the freestream velocity pulls the leeward side "
    "to near-vacuum and the run fails within microseconds (floating point exception in sqrt)."
)
# Step-by-step mode leaves this out: judging initial conditions and schemes at
# setup_review is what the student is meant to learn there.
_STEP_MODE_SKIP_WARNINGS = {'supersonic_hints'}


def _is_supersonic(prompt):
    if _SUPERSONIC_RE.search(prompt):
        return True
    return any(float(m.group(1)) > 1.0 for m in _MACH_RE.finditer(prompt))


def _check_prompt(prompt, job_id):
    """
    Pre-check user prompt for known issues before running Foam-Agent.

    Returns a list of warning dicts: [{'type': str, 'message': str}, ...]
    Each warning is appended to the prompt as [PLATFORM NOTE] and logged.
    The platform capabilities note is always included.
    """
    warnings = []

    # Always include platform capabilities
    limit_mb = TASK_DISK_LIMIT_BYTES // (1024 * 1024)
    warnings.append({
        'type': 'platform_info',
        'message': _PLATFORM_NOTE.format(limit_mb),
    })

    # 1. OpenFOAM version mismatch
    for m in _OF_VERSION_RE.finditer(prompt):
        version = int(m.group(1))
        if version != 10:
            warnings.append({
                'type': 'of_version_mismatch',
                'message': (
                    f"User prompt mentions OpenFOAM {version}, but this "
                    f"platform runs OpenFOAM v10. Use v10-compatible syntax "
                    f"(e.g. 'stopAt endTime' not 'stopAt maxClockTime', "
                    f"'Gauss upwind' not 'bounded Gauss ...', "
                    f"'compressible::alphatJayatillekeWallFunction' with "
                    f"namespace prefix)."
                ),
            })
            break

    # 2. Overly strict convergence criteria
    for m in _CONVERGENCE_RE.finditer(prompt):
        exponent = int(m.group(1) or m.group(2) or m.group(3))
        if exponent >= 6:
            warnings.append({
                'type': 'strict_convergence',
                'message': (
                    f"Convergence target 1e-{exponent} is very strict for "
                    f"RANS simulations. Residuals of 1e-4 ~ 1e-5 are typically "
                    f"sufficient. Overly strict targets may cause timeout."
                ),
            })
            break

    # 2b. Supersonic / shock flows (rhoCentralFoam gotchas)
    if _is_supersonic(prompt):
        warnings.append({'type': 'supersonic_hints', 'message': _SUPERSONIC_NOTE})

    # 3. Complex simulations likely to exceed disk/memory limits
    prompt_lower = prompt.lower()
    _heavy_keywords = [
        ('LES', r'\bles\b|large.eddy.simul'),
        ('DES', r'\bdes\b|detached.eddy'),
        ('DPM', r'\bdpm\b|discrete.phase|lagrangian.particle'),
        ('VOF+3D', None),  # handled specially below
        ('FWH/acoustics', r'\bfwh\b|ffowcs|acoustic|噪声仿真|声压'),
        ('FSI', r'\bfsi\b|fluid.structure|流固耦合|solids4foam'),
        ('reacting flow', r'reactingfoam|反应流|supercritical.*water.*oxidation|scwo'),
        # RSM (Reynolds Stress Model): solves 6 transport equations + e/omega,
        # heavier than k-eps/k-omega and prone to convergence issues. Job 445
        # (Stairmand cyclone with RSM) hit OOM after uploading 195 MB.
        ('RSM (Reynolds Stress)', r'\brsm\b|reynolds.{0,3}stress|雷诺应力|launder.*reynolds'),
        # Cyclone separators: high aspect ratio + swirling flow → typically
        # large cell counts and slow convergence. Stairmand geometry is the
        # canonical example.
        ('cyclone separator', r'cyclone.{0,5}separat|stairmand|旋风分离|cyclonic.{0,5}separat'),
    ]
    heavy_matches = []
    for label, pattern in _heavy_keywords:
        if pattern and _re.search(pattern, prompt, _re.IGNORECASE):
            heavy_matches.append(label)
    # VOF+3D: interFoam in 3D (not 2D) tends to be very large
    if _re.search(r'interfoam', prompt, _re.IGNORECASE) and not _re.search(r'2d|二维|empty.*type|两相.*2', prompt, _re.IGNORECASE):
        heavy_matches.append('VOF+3D')

    if heavy_matches:
        warnings.append({
            'type': 'heavy_simulation',
            'message': (
                f"This simulation involves {', '.join(heavy_matches)} which "
                f"typically requires large mesh and/or high output frequency. "
                f"On this single-core platform with {limit_mb}MB disk limit, "
                f"use a very coarse mesh (< 500K cells), set purgeWrite to "
                f"limit stored timesteps, and use a large writeInterval to "
                f"reduce output size. Keep the geometry and physics as simple "
                f"as possible to avoid disk/memory limits."
            ),
        })

    # 4. Under-specified prompt — the single strongest failure predictor.
    # One-month review (2026-08-14, docs/active/case-review-2026-08-14.md):
    #   <100 chars -> 0% success (n=5), 100-400 -> 20% (n=10),
    #   400-1000 -> 91% (n=22), >1000 -> 84% (n=19).
    # ~72% of all failures traced back to prompts missing the basics. The four
    # built-in example prompts are all 400+ chars and succeed ~90%, so we nudge
    # users toward that shape instead of letting the agent flounder to timeout.
    _spec_elements = [
        ('geometry/mesh', r'mesh|cells?|grid|blockmesh|网格|几何|尺寸|dimension|m\b|mm|cm|直径|长度|radius|diameter'),
        ('boundary conditions', r'boundar|inlet|outlet|wall|velocit|pressure|no.slip|边界|入口|出口|壁面|速度|压力'),
        ('solver/physics', r'foam\b|solver|laminar|turbulen|incompressible|compressible|求解器|层流|湍流|不可压|可压|多相|传热'),
        ('time settings', r'time.?step|deltat|endtime|starttime|steady|transient|iterat|时间步|时长|稳态|瞬态|秒|\bs\b'),
    ]
    missing = [name for name, pat in _spec_elements
               if not _re.search(pat, prompt, _re.IGNORECASE)]
    # A question ("how do I…", "what's the best way…") is not a runnable spec.
    is_question = bool(_re.search(
        r'(怎么|如何|怎样|best way|how (do|to|can|should)|what.{0,20}\?|请问)', prompt, _re.IGNORECASE
    ) or prompt.strip().endswith(('?', '？')))

    if len(prompt) < 400 or missing or is_question:
        parts = []
        if is_question:
            parts.append(
                "The request reads as a QUESTION rather than a simulation spec. "
                "Do not answer it conversationally — infer a concrete, runnable "
                "case and state the assumptions you made."
            )
        if missing:
            parts.append(f"The request does not specify: {', '.join(missing)}.")
        if len(prompt) < 400:
            parts.append(f"The request is short ({len(prompt)} chars); brief prompts historically fail.")
        parts.append(
            "Choose conservative, explicitly-stated defaults for anything missing "
            "(coarse mesh < 100K cells, simple 2D geometry where plausible, "
            "laminar unless turbulence is implied, short end time with few write "
            "intervals), keep the case minimal so it actually runs to completion, "
            "and record every assumption in the case setup. Prefer a simple case "
            "that converges over an ambitious one that times out."
        )
        warnings.append({'type': 'underspecified_prompt', 'message': ' '.join(parts)})

    # Log non-platform warnings
    real_warnings = [w for w in warnings if w['type'] != 'platform_info']
    if real_warnings:
        types = [w['type'] for w in real_warnings]
        logger.info(f"Job {job_id}: prompt pre-check warnings: {types}")
        for w in real_warnings:
            logger.info(f"  [{w['type']}] {w['message']}")

    return warnings


# --- 7. Disk monitoring & subprocess helpers ---

def _get_dir_size_bytes(path):
    """Get total size of a directory in bytes (non-recursive os.scandir for speed)."""
    total = 0
    try:
        for entry in os.scandir(path):
            if entry.is_file(follow_symlinks=False):
                total += entry.stat(follow_symlinks=False).st_size
            elif entry.is_dir(follow_symlinks=False):
                total += _get_dir_size_bytes(entry.path)
    except (OSError, PermissionError):
        pass
    return total


# --- Live progress for auto mode ---
# Foam-Agent prints a marker as each node starts. Auto-mode jobs used to show
# nothing but "running" for 5-40+ minutes; the worker now tails the log and
# writes a coarse stage to `pipeline_stage` (prefixed auto_, which no
# controlled-mode code reads), plus the repair round as auto_repairing:<n>.
_AUTO_PROGRESS_MARKERS = [
    (_re.compile(r'^<case_import>'), 'auto_import'),
    (_re.compile(r'^<mesh_reference>'), 'auto_meshing'),
    (_re.compile(r'^<mesh_static_review>'), 'auto_meshing'),
    (_re.compile(r'^Executing script .*/Allmesh\b'), 'auto_meshing'),
    (_re.compile(r'^<solver_planner>'), 'auto_setup'),
    (_re.compile(r'^<input_writer mode="initial">'), 'auto_setup'),
    (_re.compile(r'^<solver_static_review>'), 'auto_setup'),
    (_re.compile(r'^<runner>'), 'auto_running'),
    (_re.compile(r'^<input_writer mode="rewrite">'), 'auto_repairing'),
    (_re.compile(r'^<visualization>'), 'auto_visualizing'),
]
AUTO_PROGRESS_INTERVAL = int(os.environ.get("AUTO_PROGRESS_INTERVAL", "15"))


class _AutoProgress:
    """Incrementally scan a growing Foam-Agent log for the current stage."""

    def __init__(self, log_path):
        self.log_path = log_path
        self.offset = 0
        self.partial = ''
        self.stage = None
        self.repairs = 0

    def poll(self):
        """Read new log text; return the stage label ('auto_repairing:2' style)."""
        try:
            with open(self.log_path, 'r', errors='replace') as f:
                f.seek(self.offset)
                chunk = f.read()
                self.offset = f.tell()
        except OSError:
            return self.label()
        lines = (self.partial + chunk).split('\n')
        self.partial = lines.pop()          # keep an unfinished last line
        for line in lines:
            for pattern, stage in _AUTO_PROGRESS_MARKERS:
                if pattern.match(line):
                    if stage == 'auto_repairing':
                        self.repairs += 1
                    self.stage = stage
                    break
        return self.label()

    def label(self):
        if self.stage == 'auto_repairing':
            return f'auto_repairing:{self.repairs}'
        return self.stage


def _publish_auto_stage(job_id, stage):
    try:
        supabase.table('simulations').update({'pipeline_stage': stage}).eq('id', job_id).execute()
    except Exception as e:  # progress is cosmetic; never fail a run over it
        logger.warning(f"Job {job_id}: could not publish progress {stage}: {e}")


def _run_subprocess_with_polling(command, cwd, env, log_path, job_id, timeout,
                                 run_dir=None, on_progress=None):
    """
    Run a subprocess with polling for timeout, cancellation, and disk usage.

    Returns:
        (returncode, cancelled, timed_out, disk_exceeded) tuple.
        returncode is None if cancelled, timed_out, or disk_exceeded before
        natural completion.
    """
    with open(log_path, 'w') as log_file:
        process = subprocess.Popen(
            command,
            cwd=cwd,
            env=env,
            stdout=log_file,
            stderr=log_file,
            text=True,
            start_new_session=True,
        )

        start_time = time.time()
        last_disk_check = 0
        progress = _AutoProgress(log_path) if on_progress else None
        last_progress_check, published = 0, None
        cancelled = False
        timed_out = False
        disk_exceeded = False

        while True:
            retcode = process.poll()
            if retcode is not None:
                break

            elapsed = time.time() - start_time
            if elapsed >= timeout:
                timed_out = True
                logger.error(f"Job {job_id} timed out after {timeout} seconds.")
                _kill_process_tree(process)
                break

            if check_job_cancelled(job_id):
                cancelled = True
                logger.info(f"Job {job_id}: cancellation detected, terminating subprocess...")
                _kill_process_tree(process)
                break

            if progress and (elapsed - last_progress_check) >= AUTO_PROGRESS_INTERVAL:
                last_progress_check = elapsed
                stage = progress.poll()
                if stage and stage != published:
                    published = stage
                    on_progress(stage)

            # Periodic disk usage check
            if run_dir and (elapsed - last_disk_check) >= DISK_CHECK_INTERVAL:
                last_disk_check = elapsed
                dir_size = _get_dir_size_bytes(run_dir)
                dir_size_mb = dir_size / (1024 * 1024)
                if dir_size > TASK_DISK_LIMIT_BYTES:
                    disk_exceeded = True
                    limit_mb = TASK_DISK_LIMIT_BYTES // (1024 * 1024)
                    logger.error(
                        f"Job {job_id}: disk usage {dir_size_mb:.0f} MB "
                        f"exceeds limit {limit_mb} MB. Terminating."
                    )
                    _kill_process_tree(process)
                    break
                elif dir_size_mb > 100:
                    limit_mb = TASK_DISK_LIMIT_BYTES // (1024 * 1024)
                    logger.info(
                        f"Job {job_id}: disk usage {dir_size_mb:.0f} MB "
                        f"/ {limit_mb} MB"
                    )

            time.sleep(CANCEL_CHECK_INTERVAL)

    return process.returncode, cancelled, timed_out, disk_exceeded


def _handle_cancelled_or_timeout(job_id, user_id, run_dir, log_path,
                                  cancelled, timed_out, disk_exceeded=False,
                                  output_path=None):
    """Update DB for cancelled, timed-out, or disk-exceeded jobs. Returns True if handled.

    A timeout is not always a failure: see the salvage branch below.
    """
    if cancelled:
        logger.info(f"Job {job_id} was cancelled by user. Subprocess terminated.")
        _upload_and_fail(job_id, user_id, 'Simulation cancelled by user.',
                         run_dir=run_dir,
                         extra_result={'log_path_on_server': log_path})
        # Override status to 'cancelled' (not 'failed')
        supabase.table('simulations').update({'status': 'cancelled'}).eq('id', job_id).execute()
        return True

    if disk_exceeded:
        limit_mb = TASK_DISK_LIMIT_BYTES // (1024 * 1024)
        _upload_and_fail(
            job_id, user_id,
            f'Simulation terminated: output exceeded {limit_mb} MB disk limit. '
            f'This usually means the mesh is too large or write frequency is too high. '
            f'Please simplify the geometry or reduce output frequency.',
            run_dir=run_dir,
            extra_result={
                'log_path_on_server': log_path,
                'error_category': 'disk_exceeded',
                'lint_hints': lint_hints(run_dir),
            },
        )
        return True

    if timed_out:
        timeout_min = SIMULATION_TIMEOUT // 60
        solver = _detect_solver_outcome(run_dir)
        # Tell the user WHERE it got to, not just that the clock ran out.
        # The 2026-08-14 review found 9 timeouts whose only feedback was
        # "timed out" — yet the logs show they reached the reviewer stage and
        # had produced 30-118 files before spinning in the fix loop.
        progress = _summarize_progress(log_path, run_dir)

        # --- salvage: post-processing is not the simulation ---
        # The visualization node retries its LLM call up to max_loop=25 times
        # (Foam-Agent src/config.py; no env override — see Foam-Agent-Comments
        # §11), which can eat a whole 40-minute budget *after* the solver has
        # already converged. Throwing that away marks a finished simulation as
        # failed. If the solver log ends with OpenFOAM's "End" and the only
        # stage still running was visualization, deliver the results and say
        # what is missing. Anything short of a clean solver log still fails —
        # Foam-Agent's own "Allrun executed successfully" is not evidence.
        if solver['status'] == 'completed' and progress['stage'] == 'visualization':
            logger.info(
                f"Job {job_id}: timed out in visualization, but {solver['solver']} "
                f"finished cleanly — completing with a warning instead of failing."
            )
            _upload_and_complete(
                job_id, user_id, run_dir,
                output_path or os.path.join(run_dir, "output"),
                log_path, _run_allrun_audit(run_dir, job_id),
                extra_result={
                    'warning': (
                        f"The {solver['solver']} solver finished successfully, but the "
                        f"{timeout_min}-minute limit was reached while generating plots, so "
                        f"visualization output may be missing or incomplete. The simulation "
                        f"results themselves are complete."
                    ),
                    'warning_category': 'visualization_timeout',
                    'solver_outcome': solver,
                    'timeout_progress': progress,
                },
            )
            return True

        msg = f'Simulation timed out after {timeout_min} minutes.'
        if progress['stage']:
            msg += f" Last stage reached: {progress['stage']}."
        if progress['files']:
            msg += f" {progress['files']} files were generated and uploaded — inspect them to see how far the setup got."
        if progress['fix_attempts']:
            msg += f" The agent was still in its error-correction loop ({progress['fix_attempts']} attempts), which usually means the case setup never became runnable; try a simpler / more fully specified request."
        # The solver log is the only trustworthy record of what happened: job
        # #713 timed out while Foam-Agent reported "Allrun executed successfully
        # without errors", yet SRFSimpleFoam had aborted on a missing field.
        # Surfacing the actual OpenFOAM error beats "the clock ran out".
        if solver['status'] == 'fatal':
            msg += (f" Note: the {solver['solver']} solver itself aborted with an OpenFOAM error"
                    f" before the clock ran out — \"{solver['fatal']}\" — so the time limit is a"
                    f" symptom, not the cause. Fix that error first.")
        elif solver['status'] == 'incomplete' and solver['solver']:
            msg += (f" The {solver['solver']} solver was still running when the limit hit"
                    f" (it had not reached its end time), so the case is simply too heavy for"
                    f" the time budget — coarsen the mesh, shorten endTime, or raise the timeout.")
        _upload_and_fail(
            job_id, user_id, msg,
            run_dir=run_dir,
            extra_result={
                'log_path_on_server': log_path,
                'error_category': 'timeout',
                'timeout_progress': progress,
                'solver_outcome': solver,
                'lint_hints': lint_hints(run_dir),
            },
        )
        return True

    return False



# OpenFOAM writes one `log.<application>` per step. These are meshing/pre/post
# utilities — everything else is treated as a solver, whose log is the only
# trustworthy record of whether the simulation actually ran.
_OF_UTILITY_LOGS = {
    'blockMesh', 'snappyHexMesh', 'checkMesh', 'setFields', 'decomposePar',
    'reconstructPar', 'reconstructParMesh', 'surfaceFeatures', 'surfaceFeatureExtract',
    'topoSet', 'createPatch', 'extrudeMesh', 'transformPoints', 'renumberMesh',
    'mapFields', 'foamToVTK', 'postProcess', 'foamDictionary', 'foamLog',
    'paraFoam', 'moveDynamicMesh', 'splitMeshRegions', 'refineMesh',
}


def _detect_solver_outcome(run_dir):
    """Read the OpenFOAM solver logs and report what actually happened.

    Foam-Agent's own "Allrun executed successfully without errors" is not
    evidence: in job #713 it printed exactly that while SRFSimpleFoam had died
    with `FOAM FATAL ERROR: cannot find file .../0/Urel` (the SRF solvers read
    Urel, not U). A clean OpenFOAM run ends by printing "End"; a fatal one
    aborts before it. So trust the solver log, nothing else.

    Returns {'status', 'solver', 'fatal', 'logs_checked'} with status in:
      completed  — at least one solver log ended with "End", none fatal
      fatal      — a solver log carries FOAM FATAL (message in 'fatal')
      incomplete — solver ran but never reached "End" (killed / still running)
      unknown    — no solver log found
    """
    info = {'status': 'unknown', 'solver': None, 'fatal': None, 'logs_checked': 0}
    try:
        logs = []
        for root, _dirs, files in os.walk(run_dir or ''):
            for fn_ in files:
                # log.<app>[.<variant>] — mesh studies write log.blockMesh.fine,
                # log.checkMesh.coarse, ... The application is the part before
                # the variant; matching the whole tail let a checkMesh log pass
                # for a finished solver.
                if fn_.startswith('log.') and fn_[4:].split('.')[0] not in _OF_UTILITY_LOGS:
                    logs.append(os.path.join(root, fn_))
        info['logs_checked'] = len(logs)
        completed = None
        for path in sorted(logs):
            try:
                size = os.path.getsize(path)
                with open(path, 'r', errors='replace') as f:
                    if size > 65536:
                        f.seek(size - 65536)
                    tail = f.read()
            except Exception:
                continue
            app = os.path.basename(path)[4:]
            m = _re.search(r'-->\s*FOAM FATAL (?:IO )?ERROR:?\s*(.{0,400})', tail, _re.S)
            if m or 'FOAM FATAL' in tail:
                # drop OpenFOAM's "From function ... at line N." stack noise
                detail = ' '.join((m.group(1) if m else '').split())
                detail = detail.split('From function')[0].strip()[:300]
                info.update(status='fatal', solver=app, fatal=detail or 'FOAM FATAL ERROR')
                return info          # a fatal anywhere is decisive
            if tail.rstrip().endswith('End'):
                completed = app
        if completed:
            info.update(status='completed', solver=completed)
        elif logs:
            info.update(status='incomplete', solver=os.path.basename(sorted(logs)[-1])[4:])
    except Exception as e:
        logger.warning(f"_detect_solver_outcome failed (ignored): {e}")
    return info


# Foam-Agent ends every run with one <workflow_end> line, and when it stops
# early the line carries a machine-readable reason (src/main.py). Users only
# ever saw "script failed with return code N"; translate the reasons into
# something they can act on. Reasons that are the platform's fault rather than
# the request's go to a refundable category.
TERMINATION_REASONS = {
    "repair_made_no_progress": ("repair_no_progress",
        "Foam-Agent stopped repairing the case because its last fix changed nothing — "
        "it has hit an error it cannot correct on its own. The workflow report and the "
        "hints below show where it got stuck; a simpler or more fully specified request "
        "(geometry, boundary conditions, solver) usually gets past it."),
    "max_review_loop_reached": ("review_loop_exhausted",
        "The case still failed after the maximum number of automatic review-and-fix "
        "rounds. See the workflow report for the last error; tightening the request "
        "(exact solver, boundary conditions, time step) usually helps."),
    "mesh_review_stopped": ("review_loop_exhausted",
        "Automatic mesh repair stopped without producing a usable mesh. Uploading a "
        "mesh, or describing the geometry more precisely, usually helps."),
    "solver_review_stopped": ("review_loop_exhausted",
        "Automatic solver-setup repair stopped without a runnable case. See the "
        "workflow report for the last error."),
    "static_review_failed": ("static_review_failed",
        "The generated case did not pass Foam-Agent's pre-run review, so it was not "
        "executed. See the workflow report for what the review flagged."),
    "preparation_failed": ("preparation_failed",
        "Foam-Agent could not prepare the case. This is usually a platform-side "
        "problem rather than your request — please try again."),
    "invalid_review_response": ("llm_response_error",
        "The model returned an unusable review and Foam-Agent stopped. This is a "
        "transient model problem, not your request — please just resubmit."),
    "case_import_failed": ("case_import_failed",
        "The uploaded case could not be imported. Make sure the ZIP contains one "
        "OpenFOAM case (system/controlDict, constant/, and the 0/ initial conditions); "
        "the workflow report shows exactly what was rejected."),
    "case_target_mismatch": ("case_target_mismatch",
        "The uploaded case is written for a different OpenFOAM version. This platform "
        "runs OpenFOAM Foundation v10; cases from ESI/OpenCFD (v2xxx) or other "
        "Foundation releases usually need dictionary changes first."),
    "agent_resources_unavailable": ("platform_resources",
        "A platform resource Foam-Agent needs was unavailable. This is on our side — "
        "please try again shortly."),
}


def _read_workflow_outcome(log_path):
    """Parse Foam-Agent's closing lines: verdict, stop reason, report location."""
    out = {"end": None, "partial_success": False, "termination_reason": None,
           "report": None}
    try:
        with open(log_path, "r", errors="replace") as f:
            text = f.read()
    except Exception:
        return out
    ends = _re.findall(r"<workflow_end>(.*?)</workflow_end>", text, _re.S)
    if ends:
        out["end"] = " ".join(ends[-1].split())
        out["partial_success"] = "visualization failed" in out["end"]
        m = _re.search(r"without completing successfully:\s*([a-z_]+)", out["end"])
        if m:
            out["termination_reason"] = m.group(1)
    rep = _re.findall(r"<workflow_report>(.*?)</workflow_report>", text)
    if rep:
        out["report"] = rep[-1].strip()
    return out



def _quota_reset_at(log_path):
    """When the LLM provider says the exhausted quota comes back, if it said.

    The Codex backend's 429 carries "resets_at" (epoch seconds). It is usually
    hours away, but the plan also has a weekly limit: on 2026-11-16 it was
    61.6 hours, while the message told users the quota "resets every few
    hours" and invited them to keep retrying.
    """
    try:
        with open(log_path, "r", errors="replace") as f:
            hits = _re.findall(r'"resets_at"\s*:\s*(\d{9,11})', f.read())
    except Exception:
        return None
    return datetime.fromtimestamp(int(hits[-1]), tz=timezone.utc) if hits else None

def _decide_outcome(returncode, log_path, run_dir, provider, is_byok):
    """Turn a finished Foam-Agent run into (status, error_category, message, extra).

    status is 'completed' or 'failed'. Order matters:
      1. exit 0, or Foam-Agent's partial success confirmed by the solver log
      2. platform-side LLM failures (refundable) — Foam-Agent folds those into a
         generic stop reason, e.g. an expired token shows up as preparation_failed
      3. Foam-Agent's own stop reason
      4. OOM kill
      5. whatever the last <workflow_end> line said
    """
    outcome = _read_workflow_outcome(log_path)
    report_rel = _report_relpath(run_dir, outcome["report"])
    extra = {'workflow_report': report_rel} if report_rel else {}

    partial = (returncode != 0 and outcome["partial_success"]
               and _detect_solver_outcome(run_dir)["status"] == "completed")
    if returncode == 0 or partial:
        if partial:
            extra.update({
                'warning': ("The simulation finished successfully, but Foam-Agent could not "
                            "generate the plots. The results themselves are complete."),
                'warning_category': 'visualization_failed',
            })
        return 'completed', None, None, extra

    extra['termination_reason'] = outcome["termination_reason"]
    user_msg, err_cat = _diagnose_subprocess_failure(log_path, provider, is_byok)
    if user_msg:
        reset = _quota_reset_at(log_path) if err_cat in ('codex_quota_exceeded', 'rate_limit') else None
        if reset and reset > datetime.now(timezone.utc):
            hours = (reset - datetime.now(timezone.utc)).total_seconds() / 3600
            extra['quota_resets_at'] = reset.isoformat()
            if err_cat == 'codex_quota_exceeded':
                user_msg = (f"The platform's shared model quota is used up until "
                            f"{reset:%Y-%m-%d %H:%M} UTC (about {hours:.0f} h from now). "
                            f"This run did not count toward your daily quota. Until then, "
                            f"please use BYOK with your own API key.")
            else:
                user_msg += f" The provider says the limit resets at {reset:%Y-%m-%d %H:%M} UTC."
        return 'failed', err_cat, user_msg, extra
    if outcome["termination_reason"] in TERMINATION_REASONS:
        cat, msg = TERMINATION_REASONS[outcome["termination_reason"]]
        return 'failed', cat, msg, extra
    if returncode in (-9, 137):
        return 'failed', 'oom', ("Simulation was killed due to out-of-memory (OOM). "
                                 "The mesh may be too large for single-core execution."), extra
    msg = (f"Foam-Agent stopped: {outcome['end']}" if outcome["end"]
           else f"Foam-Agent script failed with return code {returncode}.")
    return 'failed', None, msg, extra

def _report_relpath(run_dir, report_abs):
    """Path of the HTML workflow report inside the task's file tree, if any."""
    if not report_abs:
        return None
    try:
        rel = os.path.relpath(report_abs, run_dir)
    except ValueError:
        return None
    if rel.startswith("..") or not os.path.isfile(os.path.join(run_dir, rel)):
        return None
    return rel.replace(os.sep, "/")

# Foam-Agent LangGraph node names, in pipeline order (src/main.py add_node calls).
# Node names after the 2026-11 split of planning/meshing/review. A later match
# in the log wins, so substrings are harmless ('runner' also hits the
# '<runner>' tag; 'static_review' also hits mesh_/solver_static_review).
_PIPELINE_STAGES = ['preparation', 'meshing_planner', 'solver_planner',
                    'standard_meshing', 'gmsh_meshing', 'custom_meshing',
                    'input_writer', 'static_review', 'runner', 'local_runner',
                    'hpc_runner', 'mesh_reviewer', 'solver_reviewer', 'visualization']


def _summarize_progress(log_path, run_dir):
    """Best-effort 'how far did it get' summary for timeout diagnostics.

    Returns {'stage': str|None, 'files': int, 'fix_attempts': int}. Purely
    informational — never raises, so it can be called on any failure path.
    """
    info = {'stage': None, 'files': 0, 'fix_attempts': 0}
    try:
        if log_path and os.path.isfile(log_path):
            with open(log_path, 'r', errors='replace') as f:
                content = f.read()
            last_pos = -1
            for stage in _PIPELINE_STAGES:
                pos = content.rfind(stage)
                if pos > last_pos:
                    last_pos, info['stage'] = pos, stage
            info['fix_attempts'] = len(_re.findall(
                r'fix attempt|Fix attempt|apply_fixes|retrying', content))
    except Exception:
        pass
    try:
        if run_dir and os.path.isdir(run_dir):
            info['files'] = sum(len(fs) for _r, _d, fs in os.walk(run_dir))
    except Exception:
        pass
    return info


def _run_allrun_audit(run_dir, job_id):
    """Run Allrun security audit and log results. Returns audit dict."""
    allrun_audit = audit_allrun_scripts(run_dir)
    if not allrun_audit['is_safe']:
        logger.critical(
            f"SECURITY ALERT: Job {job_id} Allrun contains dangerous commands: "
            f"{allrun_audit['dangerous_summary']}"
        )
    elif allrun_audit['files_scanned'] > 0:
        unknown_count = sum(
            len(r['unknown_commands']) for r in allrun_audit['results']
        )
        if unknown_count > 0:
            logger.warning(
                f"Job {job_id}: Allrun audit found {unknown_count} unknown command(s)"
            )
        else:
            logger.info(
                f"Job {job_id}: Allrun audit passed "
                f"({allrun_audit['files_scanned']} file(s) scanned)"
            )
    return allrun_audit


def _download_mesh_file(job_id, mesh_file_info, run_dir):
    """Download mesh file from Supabase Storage to local run directory.

    Returns local path on success, None on failure.
    """
    storage_path = mesh_file_info.get('storage_path')
    # original_name comes from the API request body. Joined as-is, a name like
    # "../../src/x.msh" wrote outside the run directory — as root, into the
    # bind-mounted Foam-Agent checkout. Keep only the final path component.
    original_name = os.path.basename(mesh_file_info.get('original_name') or '') or 'mesh.msh'
    if not storage_path:
        return None
    local_mesh_path = os.path.join(run_dir, original_name)
    try:
        data = supabase.storage.from_('simulation_results').download(storage_path)
        with open(local_mesh_path, 'wb') as f:
            f.write(data)
        logger.info(
            f"Job {job_id}: downloaded mesh '{original_name}' "
            f"({len(data)} bytes) to {local_mesh_path}"
        )
        return local_mesh_path
    except Exception as e:
        logger.error(f"Job {job_id}: failed to download mesh file: {e}")
        return None



def _download_case_archive(job_id, info, run_dir):
    """Fetch an uploaded OpenFOAM case (.zip) into the run directory.

    Saved under a fixed name, never the client-supplied one. Returns the local
    path, or None on failure.
    """
    storage_path = (info or {}).get('storage_path')
    if not storage_path:
        return None
    local = os.path.join(run_dir, "imported_case.zip")
    try:
        data = supabase.storage.from_('simulation_results').download(storage_path)
        with open(local, 'wb') as f:
            f.write(data)
        logger.info(f"Job {job_id}: downloaded case archive ({len(data)} bytes)")
        return local
    except Exception as e:
        logger.error(f"Job {job_id}: failed to download case archive: {e}")
        return None


def _case_archive_problem(path):
    """Reject archives this platform cannot hold, before Foam-Agent unpacks them.

    Foam-Agent guards against path escapes, links and zip bombs itself, but its
    size ceiling is 10 GiB; ours is the per-task disk limit, which the disk
    monitor only enforces every DISK_CHECK_INTERVAL seconds — too late for an
    extraction. Returns a user-facing reason, or None if the archive is fine.
    """
    import zipfile
    try:
        with zipfile.ZipFile(path) as z:
            entries = z.infolist()
            total = sum(e.file_size for e in entries)
    except zipfile.BadZipFile:
        return "The uploaded file is not a valid ZIP archive."
    if not entries:
        return "The uploaded ZIP archive is empty."
    if total > TASK_DISK_LIMIT_BYTES:
        return (f"The uploaded case unpacks to {total / 2**20:.0f} MB, over this platform's "
                f"{TASK_DISK_LIMIT_BYTES // 2**20} MB per-task limit. Remove result time "
                f"directories and processor*/ folders before zipping — the case only needs "
                f"system/, constant/ and the initial conditions.")
    return None

def _upload_and_fail(job_id, user_id, error_msg, run_dir=None, extra_result=None,
                     extra_fields=None):
    """Upload whatever files exist to Supabase Storage, then mark job as failed.

    This ensures failed tasks also have their files (logs, partial output)
    available in cloud storage for user browsing and storage accounting.

    Args:
        job_id: Simulation task ID.
        user_id: Owner user ID (needed for storage path).
        error_msg: Error description string.
        run_dir: Local run directory. If None or missing, skip upload.
        extra_result: Additional dict entries to merge into result_data.
        extra_fields: Additional DB columns to set (e.g. pipeline_stage).
    """
    # Sanitize simulation.log before uploading to prevent credential leaks
    if run_dir:
        _sanitize_log_file(os.path.join(run_dir, "simulation.log"))
    result_data = {'error': error_msg}
    if extra_result:
        result_data.update(extra_result)

    # Upload files if run_dir exists and has content
    if run_dir and os.path.isdir(run_dir) and os.listdir(run_dir):
        storage_base_path = f"public/{user_id}/{job_id}"
        try:
            file_tree = build_file_tree(run_dir)
            uploaded_count, failed_count, total_bytes = upload_directory_to_storage(
                run_dir, storage_base_path, supabase
            )
            # Create and upload ZIP archive
            zip_storage_path = f"{storage_base_path}/result.zip"
            try:
                zip_path_base = os.path.join(run_dir, "result")
                shutil.make_archive(zip_path_base, 'zip', run_dir)
                zip_file_path = f"{zip_path_base}.zip"
                with open(zip_file_path, 'rb') as f:
                    supabase.storage.from_("simulation_results").upload(
                        path=zip_storage_path, file=f)
                os.remove(zip_file_path)
                result_data['zip_storage_path'] = zip_storage_path
                logger.info(f"Job {job_id} (failed): uploaded ZIP to {zip_storage_path}")
            except Exception as e:
                logger.warning(f"Job {job_id}: failed to create/upload ZIP on failure: {e}")

            result_data['storage_base_path'] = storage_base_path
            result_data['file_tree'] = file_tree
            result_data['upload_stats'] = {
                'uploaded': uploaded_count,
                'failed': failed_count,
                'total_bytes': total_bytes,
            }
            logger.info(f"Job {job_id} (failed): uploaded {uploaded_count} files "
                        f"({total_bytes} bytes) to storage before marking failed")
        except Exception as e:
            logger.warning(f"Job {job_id}: failed to upload files on failure: {e}")

    # Preserve accumulated stage feedback before clearing pipeline_state
    try:
        ps_resp = supabase.table('simulations').select('pipeline_state').eq('id', job_id).execute()
        ps = (ps_resp.data[0].get('pipeline_state') or {}) if ps_resp.data else {}
        if ps.get('stage_feedback'):
            result_data['stage_feedback'] = ps['stage_feedback']
    except Exception as e:
        logger.warning(f"Job {job_id}: failed to read pipeline_state for stage_feedback: {e}")

    update_data = {'status': 'failed', 'result_data': result_data,
                   'updated_at': datetime.now(timezone.utc).isoformat()}
    if extra_fields:
        update_data.update(extra_fields)

    supabase.table('simulations').update(update_data).eq('id', job_id).execute()
    _increment_stat('jobs_processed')
    _increment_stat('jobs_failed')
    _update_stats(current_job_id=None)

    # Clean up local files after successful upload to Supabase Storage
    if run_dir and os.path.isdir(run_dir):
        try:
            shutil.rmtree(run_dir)
            logger.info(f"Job {job_id}: cleaned up local run directory {run_dir}")
        except Exception as e:
            logger.warning(f"Job {job_id}: failed to clean up local dir: {e}")


def _upload_and_complete(job_id, user_id, run_dir, output_path, log_path, allrun_audit,
                         upload_dir=None, extra_result=None, final_fields=None):
    """Upload results to Supabase Storage and update DB status to completed.

    Args:
        upload_dir: Directory to use for file tree + individual file uploads.
                    Defaults to run_dir.  Controlled pipeline passes case_dir
                    here because the generated OpenFOAM files live outside run_dir.
        extra_result: Additional dict entries merged into result_data — used to
                    carry a warning when the run completed with a caveat.
        final_fields: Columns overriding the final update. Step mode (v2) keeps
                    pipeline_state (steps + history are what the user reviews)
                    and sets pipeline_stage='completed' instead of clearing both.
    """
    # Sanitize simulation.log before uploading to prevent credential leaks
    _sanitize_log_file(os.path.join(run_dir, "simulation.log"))

    if upload_dir is None:
        upload_dir = run_dir
    storage_base_path = f"public/{user_id}/{job_id}"

    logger.info(f"Building file tree for run directory: {upload_dir}")
    file_tree = build_file_tree(upload_dir)

    logger.info(f"Uploading ZIP file for job {job_id}...")
    zip_path_base = os.path.join(run_dir, "result")
    shutil.make_archive(zip_path_base, 'zip', output_path)
    zip_file_path = f"{zip_path_base}.zip"

    zip_storage_path = f"{storage_base_path}/result.zip"
    try:
        with open(zip_file_path, 'rb') as f:
            supabase.storage.from_("simulation_results").upload(path=zip_storage_path, file=f)
        os.remove(zip_file_path)
        logger.info(f"Uploaded and removed local zip file: {zip_file_path}")
    except Exception as e:
        logger.error(f"Failed to upload ZIP file: {e}")

    logger.info(f"Uploading all files from {upload_dir} to Storage...")
    uploaded_count, failed_count, total_bytes = upload_directory_to_storage(
        upload_dir,
        storage_base_path,
        supabase
    )

    if failed_count > 0:
        logger.warning(f"Some files failed to upload: {failed_count} files failed")

    # Extract token usage from simulation log
    token_usage = extract_token_usage(log_path)

    final_result = {
        "log_path_on_server": log_path,
        "output_path_on_server": output_path,
        "zip_storage_path": zip_storage_path,
        "storage_base_path": storage_base_path,
        "file_tree": file_tree,
        "upload_stats": {
            "uploaded": uploaded_count,
            "failed": failed_count,
            "total_bytes": total_bytes
        },
        "allrun_audit": allrun_audit,
    }
    if token_usage:
        final_result["token_usage"] = token_usage
    if extra_result:
        final_result.update(extra_result)

    # Preserve accumulated stage feedback before clearing pipeline_state
    try:
        ps_resp = supabase.table('simulations').select('pipeline_state').eq('id', job_id).execute()
        ps = (ps_resp.data[0].get('pipeline_state') or {}) if ps_resp.data else {}
        if ps.get('stage_feedback'):
            final_result['stage_feedback'] = ps['stage_feedback']
    except Exception as e:
        logger.warning(f"Job {job_id}: failed to read pipeline_state for stage_feedback: {e}")

    final_update = {
        'status': 'completed',
        'result_data': final_result,
        'pipeline_stage': None,
        'pipeline_state': None,
        # Stamp the finish time explicitly: nothing else maintains updated_at,
        # so before 2026-09-22 it equalled created_at on most rows and a run's
        # turnaround could not be measured at all.
        'updated_at': datetime.now(timezone.utc).isoformat(),
    }
    if final_fields:
        final_update.update(final_fields)
    supabase.table('simulations').update(final_update).eq('id', job_id).execute()

    logger.info(f"Job {job_id} completed and all files uploaded successfully. "
               f"Total files: {uploaded_count}, Failed: {failed_count}")

    # Clean up local files after successful upload to Supabase Storage
    if run_dir and os.path.isdir(run_dir):
        try:
            shutil.rmtree(run_dir)
            logger.info(f"Job {job_id}: cleaned up local run directory {run_dir}")
        except Exception as e:
            logger.warning(f"Job {job_id}: failed to clean up local dir: {e}")
    _increment_stat('jobs_processed')
    _increment_stat('jobs_succeeded')
    _update_stats(current_job_id=None)


# --- 7. MCP controlled pipeline ---

# MCP server port for controlled pipeline mode
MCP_SERVER_PORT = int(os.environ.get("MCP_SERVER_PORT", "7860"))

# Global MCP server manager (started once, shared across jobs)
_mcp_server_manager = None


def _get_mcp_server_manager():
    """Lazily create and return the global MCPServerManager."""
    global _mcp_server_manager
    if _mcp_server_manager is None:
        from mcp_client import MCPServerManager
        _mcp_server_manager = MCPServerManager(
            foam_agent_dir=FOAM_AGENT_DIR,
            host="localhost",
            port=MCP_SERVER_PORT,
        )
    return _mcp_server_manager


def _build_llm_env(llm_config):
    """Build LLM-specific env vars from a job's llm_config for MCP subprocess.

    Mirrors the env var setup in auto mode (lines ~1903-2023) so the MCP server's
    Foam-Agent Config picks up the correct provider, model, and credentials.
    """
    if not llm_config:
        llm_config = {}

    env = {}
    effective_provider = llm_config.get('model_provider') or 'openai-codex'
    effective_version = llm_config.get('model_version') or DEFAULT_CODEX_MODEL

    # OpenAI-compatible providers: map to 'openai' for Foam-Agent, but first
    # fill in the provider's standard endpoint if the user didn't supply one.
    base_url = llm_config.get('base_url')
    if not base_url and effective_provider in PROVIDER_DEFAULT_BASE_URLS:
        base_url = PROVIDER_DEFAULT_BASE_URLS[effective_provider]
        logger.info(f"MCP env: using default base_url for {effective_provider} → {base_url}")
    if effective_provider == 'claude-bridge':
        # Subscription Claude via the local claude-bridge sidecar (OpenAI-compatible).
        base_url = base_url or CLAUDE_BRIDGE_URL
        if not llm_config.get('model_version'):
            effective_version = 'opus'
        env['OPENAI_API_KEY'] = CLAUDE_BRIDGE_TOKEN or 'sk-bridge-local'
    if base_url:
        env['OPENAI_API_BASE'] = base_url
    if effective_provider in ('deepseek', 'qwen', 'claude-bridge'):
        effective_provider = 'openai'

    env['FOAMAGENT_MODEL_PROVIDER'] = effective_provider
    env['FOAMAGENT_MODEL_VERSION'] = effective_version

    # Inject user-provided API key
    user_api_key = llm_config.get('api_key')
    if user_api_key:
        provider = llm_config.get('model_provider', 'openai')
        if provider == 'anthropic':
            env['ANTHROPIC_API_KEY'] = user_api_key
        else:
            env['OPENAI_API_KEY'] = user_api_key

    # Inject user-provided Codex OAuth token
    codex_token = llm_config.get('codex_token')
    if codex_token:
        temp_codex_dir = os.path.join(FOAM_AGENT_DIR, "runs", ".mcp_codex_auth")
        os.makedirs(temp_codex_dir, exist_ok=True)
        auth_json_path = os.path.join(temp_codex_dir, "auth.json")
        with open(auth_json_path, "w") as f:
            json.dump({"access_token": codex_token}, f)
        env['CODEX_HOME'] = temp_codex_dir

    return env


def _ensure_mcp_server(llm_config=None):
    """Ensure MCP server is running with the correct LLM config.

    If the server is already running with a different LLM config,
    it will be restarted with the new config.
    """
    mgr = _get_mcp_server_manager()
    llm_env = _build_llm_env(llm_config)
    if not mgr.is_running:
        logger.info("Starting MCP server for controlled pipeline...")
    mgr.start(timeout=60.0, llm_env=llm_env)


def _append_mcp_log(job_id, stage, message):
    """Append a timestamped entry to the MCP pipeline simulation.log."""
    run_dir = os.path.join(FOAM_AGENT_DIR, "runs", str(job_id))
    os.makedirs(run_dir, exist_ok=True)
    log_path = os.path.join(run_dir, "simulation.log")
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with open(log_path, 'a') as f:
        f.write(f"[{timestamp}] [{stage}] {message}\n")


def _collect_case_errors(case_dir):
    """Collect OpenFOAM error messages from log files in the case directory.

    Reads log.* files and Allrun.err / Allrun.pre-run.err looking for FOAM FATAL
    ERROR blocks and non-empty stderr output.  Returns a list of error strings
    suitable for passing to MCP review().
    """
    errors = []
    if not case_dir or not os.path.isdir(case_dir):
        return errors

    for entry in os.listdir(case_dir):
        entry_path = os.path.join(case_dir, entry)
        if not os.path.isfile(entry_path):
            continue

        # Check log.* files for FOAM FATAL ERROR
        if entry.startswith("log."):
            try:
                with open(entry_path, 'r') as f:
                    content = f.read()
                if "FOAM FATAL ERROR" in content or "FOAM FATAL IO ERROR" in content:
                    # Extract last 2000 chars for context
                    snippet = content[-2000:] if len(content) > 2000 else content
                    errors.append(f"{entry}: {snippet}")
            except Exception:
                pass

        # Check stderr files
        if entry in ("Allrun.err", "Allrun.pre-run.err"):
            try:
                with open(entry_path, 'r') as f:
                    content = f.read().strip()
                if content:
                    errors.append(f"{entry}: {content[:2000]}")
            except Exception:
                pass

    return errors


def _sanitize_case_dir(case_dir):
    """Rename case directory to remove shell-unsafe characters like ().

    Foam-Agent's utils.run_command() builds an unquoted bash command from the
    directory path.  Characters such as () cause bash syntax errors and are not
    modifiable because Foam-Agent code is read-only.  Sanitizing the directory
    name right after input_writer() returns prevents all downstream failures.
    """
    if not case_dir or not os.path.isdir(case_dir):
        return case_dir
    parent = os.path.dirname(case_dir)
    basename = os.path.basename(case_dir)
    sanitized = re.sub(r'[()&;|`$!]', '', basename)
    sanitized = re.sub(r'_+', '_', sanitized).strip('_')
    if sanitized != basename:
        new_case_dir = os.path.join(parent, sanitized)
        if os.path.exists(new_case_dir):
            # Avoid collision — find a free suffix
            suffix = 1
            while os.path.exists(f"{new_case_dir}_{suffix}"):
                suffix += 1
            new_case_dir = f"{new_case_dir}_{suffix}"
        os.rename(case_dir, new_case_dir)
        logger.info(f"Sanitized case dir: {basename} -> {os.path.basename(new_case_dir)}")
        return new_case_dir
    return case_dir


def _update_pipeline_state(job_id, stage, status, pipeline_state, extra_fields=None):
    """Helper to update pipeline stage, status, and state in DB."""
    update_data = {
        'status': status,
        'pipeline_stage': stage,
        'pipeline_state': pipeline_state,
    }
    if extra_fields:
        update_data.update(extra_fields)
    supabase.table('simulations').update(update_data).eq('id', job_id).execute()


# --- Step-by-step controlled mode (v2) ---
# The state machine lives in step_pipeline.py; this adapter gives it the
# worker's Supabase, storage, MCP and subprocess plumbing. Only jobs with
# pipeline_state.version == 2 use it.

# A BYOK job's credentials are wiped from the DB on first touch, but a v2 job
# comes back to this worker after every checkpoint and still needs them (MCP
# server env, plot-spec translation). Kept in memory only, per bound job.
_step_llm_configs = {}

STEP_LLM_TIMEOUT = int(os.environ.get("STEP_LLM_TIMEOUT", "300"))


class _StepRuntime:
    """Worker-side runtime for step_pipeline.advance()."""

    def __init__(self, llm_config):
        self.llm_config = llm_config or {}
        self.foam_agent_dir = FOAM_AGENT_DIR

    def update(self, job_id, fields):
        supabase.table('simulations').update(fields).eq('id', job_id).execute()

    def read(self, job_id):
        resp = supabase.table('simulations').select('status, pipeline_state').eq('id', job_id).execute()
        return resp.data[0] if resp.data else None

    def job_dir(self, job):
        path = os.path.join(FOAM_AGENT_DIR, "runs", str(job['id']))
        os.makedirs(path, exist_ok=True)
        return path

    def prepare_case(self, job, case_dir):
        """Same post-processing as v1 input_writer: safe dir name, prompt.txt, output link."""
        case_dir = _sanitize_case_dir(case_dir)
        run_dir = self.job_dir(job)
        prompt_path = os.path.join(run_dir, "prompt.txt")
        if not os.path.exists(prompt_path):
            with open(prompt_path, "w") as f:
                f.write((job.get('pipeline_state') or {}).get('augmented_prompt') or job['prompt'])
        output_link = os.path.join(run_dir, "output")
        if case_dir and not os.path.lexists(output_link):
            try:
                os.symlink(case_dir, output_link)
            except OSError:
                pass
        return case_dir

    def upload_file(self, local_path, storage_path, content_type):
        with open(local_path, 'rb') as f:
            content = f.read()
        bucket = supabase.storage.from_("simulation_results")
        try:
            bucket.remove([storage_path])
        except Exception:
            pass
        bucket.upload(path=storage_path, file=content, file_options={"content-type": content_type})

    def upload_case(self, job, case_dir):
        storage_base_path = f"public/{job['user_id']}/{job['id']}"
        file_tree = build_file_tree(case_dir)
        uploaded, failed, total = upload_directory_to_storage(case_dir, storage_base_path, supabase)
        return {'storage_base_path': storage_base_path, 'file_tree': file_tree,
                'upload_stats': {'uploaded': uploaded, 'failed': failed, 'total_bytes': total}}

    def mcp(self, tool, **kwargs):
        import asyncio
        from mcp_client import FoamAgentMCPClient

        async def _call():
            client = FoamAgentMCPClient(_get_mcp_server_manager().url)
            async with client:
                return await getattr(client, tool)(**kwargs)
        return asyncio.run(_call())

    def llm(self, system, user):
        import tempfile
        env = _build_subprocess_env()
        env.update(_build_llm_env(self.llm_config))
        env['FOAM_AGENT_DIR'] = FOAM_AGENT_DIR
        script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "step_llm.py")
        with tempfile.TemporaryDirectory(prefix="step_llm_") as tmp:
            req, res = os.path.join(tmp, "request.json"), os.path.join(tmp, "result.json")
            with open(req, "w") as f:
                json.dump({"system": system, "user": user}, f)
            proc = subprocess.run([sys.executable, script, req, res], cwd=FOAM_AGENT_DIR, env=env,
                                  capture_output=True, text=True, timeout=STEP_LLM_TIMEOUT)
            try:
                with open(res) as f:
                    out = json.load(f)
            except (OSError, ValueError):
                raise RuntimeError(f"model call exited with code {proc.returncode}: "
                                   f"{(proc.stderr or proc.stdout)[-500:]}")
        if not out.get('ok'):
            raise RuntimeError(out.get('error') or 'model call failed')
        return out['text']

    def run_script(self, command, cwd, log_path, job_id, timeout):
        return _run_subprocess_with_polling(["bash", "-c", command], cwd, _build_subprocess_env(),
                                            log_path, job_id, timeout, run_dir=cwd)

    def render(self, command, case, out_dir, spec=None):
        import step_pipeline
        return step_pipeline.render_subprocess(command, case, out_dir, spec, env=_build_subprocess_env())

    def cancel(self, job, case_dir):
        _upload_and_fail(job['id'], job['user_id'], 'Simulation cancelled by user.', run_dir=case_dir)
        supabase.table('simulations').update({'status': 'cancelled'}).eq('id', job['id']).execute()

    def complete(self, job, case_dir, final_state):
        run_dir = self.job_dir(job)
        log_path = os.path.join(run_dir, "simulation.log")
        allrun_audit = _run_allrun_audit(case_dir, job['id'])
        _upload_and_complete(job['id'], job['user_id'], run_dir, case_dir, log_path, allrun_audit,
                             upload_dir=case_dir,
                             final_fields={'pipeline_stage': 'completed', 'pipeline_state': final_state})

    def log(self, job_id, stage, message):
        _append_mcp_log(job_id, stage, message)

    def job_timeout(self, job):
        if job.get('timeout_minutes'):
            return int(job['timeout_minutes']) * 60
        return SIMULATION_TIMEOUT

    def explain_error(self, exc):
        provider = self.llm_config.get('model_provider') or 'openai-codex'
        if provider in ('deepseek', 'qwen', 'claude-bridge'):
            provider = 'openai'
        is_byok = bool(self.llm_config.get('api_key') or self.llm_config.get('codex_token'))
        msg, _cat = _diagnose_error_text(str(exc), provider, is_byok)
        return msg or str(exc)[:500]


def _handle_controlled_pipeline(job):
    """
    Drive the MCP controlled pipeline state machine.

    Pipeline stages:
        None         → plan()          → plan_review (if checkpoint) or generating
        plan_review  → input_writer()  → files_review (if checkpoint) or pre_running
        files_review → pre-run         → pre_run_review (if checkpoint) or running
        pre_run_review → full run()    → completed
        running      → full run done   → completed

    Review+fix loop is in pre-run stage (cheap, 10 timesteps), not full run.

    The stage transitions are driven by the DB pipeline_stage value:
    - None / new job: start from plan
    - Any *_review stage: user confirmed, continue from next stage

    Worker exclusivity: once a worker starts a controlled-pipeline job, it is
    exclusively bound to that job until completion/failure. The binding is
    tracked via the module-level _bound_pipeline_job_id variable and the
    pipeline_state['assigned_worker_id'] field in the DB.
    """
    global _bound_pipeline_job_id, _bound_checkpoint_since
    import asyncio
    from mcp_client import FoamAgentMCPClient

    job_id = job['id']
    pipeline_state = job.get('pipeline_state') or {}
    pipeline_stage = job.get('pipeline_stage')
    active_checkpoints = pipeline_state.get('active_checkpoints', [])
    # Defined here so the exception handler can diagnose auth/quota errors
    # using BYOK status and provider info.
    llm_config = job.get('llm_config') or {}
    # Step mode (v2): separate state machine in step_pipeline.py. v1 is untouched.
    is_step_v2 = pipeline_state.get('version') == 2
    if is_step_v2:
        if any(llm_config.get(k) for k in ('api_key', 'codex_token', 'base_url')):
            _step_llm_configs[job_id] = dict(llm_config)
        else:
            llm_config = _step_llm_configs.get(job_id, llm_config)
    is_byok = bool(llm_config.get('api_key') or llm_config.get('codex_token'))
    effective_provider = llm_config.get('model_provider') or 'openai-codex'
    if effective_provider in ('deepseek', 'qwen', 'claude-bridge'):
        effective_provider = 'openai'

    # Augmented prompt: raw user prompt + [PLATFORM NOTE] constraints.
    # Auto mode does this in _process_job() (line 2143). Controlled mode used
    # to bypass this entirely, leaving the LLM with no v10 / single-core /
    # wall-function-namespace context — which is exactly how Task 433 ended up
    # generating 'alphatWallFunction' instead of the namespace-prefixed v10
    # form. We compute it once on first touch and stash on pipeline_state so
    # subsequent stages (after checkpoints) can reuse it without recomputing.
    augmented_prompt = pipeline_state.get('augmented_prompt')
    if not augmented_prompt:
        prompt_warnings = _check_prompt(job['prompt'], job_id)
        if is_step_v2:
            prompt_warnings = [w for w in prompt_warnings
                               if w['type'] not in _STEP_MODE_SKIP_WARNINGS]
        if prompt_warnings:
            augmented_prompt = job['prompt'] + "\n\n" + "\n".join(
                f"[PLATFORM NOTE] {w['message']}" for w in prompt_warnings
            )
        else:
            augmented_prompt = job['prompt']
        pipeline_state['augmented_prompt'] = augmented_prompt

    logger.info(f"Job {job_id}: controlled pipeline, stage={pipeline_stage}")

    # --- Worker affinity: bind job to this worker on first touch ---
    if not pipeline_state.get('assigned_worker_id'):
        pipeline_state['assigned_worker_id'] = WORKER_ID
        logger.info(f"Job {job_id}: assigned to {WORKER_ID}")

    # --- Exclusive lock: this worker is now reserved for this job ---
    _bound_pipeline_job_id = job_id
    logger.info(f"Job {job_id}: worker {WORKER_ID} exclusively bound")

    # Write task_settings.json and download mesh for new jobs (first stage only)
    if pipeline_stage is None:
        run_dir = os.path.join(FOAM_AGENT_DIR, "runs", str(job_id))
        os.makedirs(run_dir, exist_ok=True)

        # Download custom mesh if provided
        mesh_file_info = job.get('mesh_file')
        if mesh_file_info:
            mesh_path = _download_mesh_file(job_id, mesh_file_info, run_dir)
            if not mesh_path:
                _upload_and_fail(job_id, job['user_id'],
                                 'Failed to download uploaded mesh file.',
                                 run_dir=run_dir,
                                 extra_result={'error_category': 'mesh_download_failed'})
                _bound_pipeline_job_id = None
                return
            # Store in pipeline_state so MCP stages can find it
            pipeline_state['custom_mesh_path'] = mesh_path

        task_settings = {
            'job_id': str(job_id),
            'user_id': job.get('user_id'),
            'created_at': job.get('created_at'),
            'model_provider': llm_config.get('model_provider') or 'openai-codex',
            'model_version': llm_config.get('model_version') or DEFAULT_CODEX_MODEL,
            'has_user_api_key': bool(llm_config.get('api_key')),
            'has_codex_token': bool(llm_config.get('codex_token')),
            'base_url': llm_config.get('base_url'),
            'pipeline_mode': 'controlled',
            'pre_run_end_time': job.get('pre_run_end_time'),
            'checkpoints': active_checkpoints,
            'worker_id': WORKER_ID,
            'has_custom_mesh': bool(mesh_file_info),
            'mesh_original_name': (mesh_file_info or {}).get('original_name'),
        }
        try:
            with open(os.path.join(run_dir, "task_settings.json"), "w") as f:
                json.dump(task_settings, f, indent=2, default=str)
        except Exception as e:
            logger.warning(f"Job {job_id}: failed to write task_settings.json: {e}")

    try:
        # Ensure MCP server is running with the correct LLM config
        # (llm_config defined at function top so exception handler can use it)
        _ensure_mcp_server(llm_config)

        # Clear sensitive tokens from DB (same as auto mode)
        sensitive_keys = {'api_key', 'codex_token', 'base_url'}
        if any(llm_config.get(k) for k in sensitive_keys):
            try:
                safe_config = {k: v for k, v in llm_config.items() if k not in sensitive_keys}
                supabase.table('simulations').update(
                    {'llm_config': safe_config if safe_config else None}
                ).eq('id', job_id).execute()
                logger.info(f"Job {job_id}: cleared sensitive tokens from database")
            except Exception as e:
                logger.warning(f"Job {job_id}: failed to clear tokens from DB: {e}")

        # Determine which stage to execute based on current pipeline_stage
        if is_step_v2:
            import step_pipeline
            step_pipeline.advance(job, pipeline_state, _StepRuntime(llm_config))
        elif pipeline_stage is None:
            # New job — start from plan
            asyncio.run(_mcp_stage_plan(job, pipeline_state, active_checkpoints))
        elif pipeline_stage == 'plan_review':
            # User confirmed plan — continue to input_writer
            asyncio.run(_mcp_stage_input_writer(job, pipeline_state, active_checkpoints))
        elif pipeline_stage == 'files_review':
            # User confirmed files — continue to pre-run or full run
            asyncio.run(_mcp_stage_pre_run(job, pipeline_state, active_checkpoints))
        elif pipeline_stage == 'pre_run_review':
            # User confirmed pre-run — continue to full run
            asyncio.run(_mcp_stage_full_run(job, pipeline_state))
        else:
            logger.error(f"Job {job_id}: unknown pipeline_stage '{pipeline_stage}'")
            run_dir = pipeline_state.get('case_dir') or os.path.join(FOAM_AGENT_DIR, "runs", str(job_id))
            _upload_and_fail(job_id, job['user_id'],
                             f"Unknown pipeline_stage: {pipeline_stage}",
                             run_dir=run_dir)

    except Exception as e:
        logger.error(f"Job {job_id}: controlled pipeline error: {e}", exc_info=True)
        run_dir = pipeline_state.get('case_dir') or os.path.join(FOAM_AGENT_DIR, "runs", str(job_id))
        # Diagnose known LLM auth/quota errors so users get an actionable message
        # instead of a raw stack trace.
        diagnosed_msg, diagnosed_cat = _diagnose_error_text(str(e), effective_provider, is_byok)
        if diagnosed_msg:
            logger.info(f"Job {job_id}: diagnosed controlled-mode failure as '{diagnosed_cat}'")
            error_msg = diagnosed_msg
            extra_result = {'error_category': diagnosed_cat}
        elif is_step_v2:
            # step_pipeline keeps job['pipeline_stage'] current; the local
            # pipeline_stage is the stage this call started from (None for a new job).
            import step_pipeline
            error_msg = step_pipeline.failure_message(job.get('pipeline_stage'), pipeline_state, e)
            extra_result = None
        else:
            error_msg = f"Pipeline error at stage '{pipeline_stage}': {str(e)}"
            extra_result = None
        if is_step_v2:
            extra_result = {**(extra_result or {}), 'failed_stage': job.get('pipeline_stage') or 'starting'}
        # v2 keeps whatever stage the step pipeline last wrote (it may have
        # advanced several stages since this call started).
        _upload_and_fail(job_id, job['user_id'], error_msg,
                         run_dir=run_dir,
                         extra_result=extra_result,
                         extra_fields=None if is_step_v2 else {'pipeline_stage': pipeline_stage})

    # --- Check if job reached a terminal state → release the lock ---
    # Terminal states: completed, failed, cancelled (no more stages to run).
    # Checkpoint state: worker stays bound, waiting for user confirm.
    try:
        final = supabase.table('simulations').select('status').eq('id', job_id).execute()
        final_status = final.data[0]['status'] if final.data else 'unknown'
    except Exception:
        final_status = 'unknown'

    if final_status in ('completed', 'failed', 'cancelled'):
        _bound_pipeline_job_id = None
        _bound_checkpoint_since = None
        _step_llm_configs.pop(job_id, None)
        logger.info(f"Job {job_id}: final status={final_status}, worker lock released")
    elif final_status == 'checkpoint':
        # Record when the checkpoint wait started
        _bound_checkpoint_since = datetime.now(timezone.utc)
        logger.info(f"Job {job_id}: entered checkpoint, timeout in {CHECKPOINT_TIMEOUT}s")
    else:
        _bound_checkpoint_since = None
        logger.info(f"Job {job_id}: status={final_status}, worker stays bound")


async def _mcp_stage_plan(job, pipeline_state, active_checkpoints):
    """Execute plan() and decide whether to checkpoint."""
    job_id = job['id']
    mgr = _get_mcp_server_manager()

    from mcp_client import FoamAgentMCPClient
    client = FoamAgentMCPClient(mgr.url)

    _update_pipeline_state(job_id, 'planning', 'running', pipeline_state)

    _append_mcp_log(job_id, 'plan', 'Starting plan() ...')

    # Use augmented prompt (raw + [PLATFORM NOTE]) computed in
    # _handle_controlled_pipeline so the LLM sees v10 / namespace constraints.
    user_prompt = pipeline_state.get('augmented_prompt') or job['prompt']

    async with client:
        plan_result = await client.plan(user_prompt)

    # Save plan result into pipeline_state
    pipeline_state.update({
        'subtasks': plan_result.get('subtasks', []),
        'case_name': plan_result.get('case_name', ''),
        'case_solver': plan_result.get('case_solver', ''),
        'case_domain': plan_result.get('case_domain', ''),
        'case_category': plan_result.get('case_category', ''),
    })

    _append_mcp_log(job_id, 'plan',
                    f"Completed: case={pipeline_state['case_name']}, "
                    f"solver={pipeline_state['case_solver']}, "
                    f"{len(pipeline_state['subtasks'])} subtasks")

    logger.info(
        f"Job {job_id}: plan() completed — case={pipeline_state['case_name']}, "
        f"solver={pipeline_state['case_solver']}, {len(pipeline_state['subtasks'])} subtasks"
    )

    if 'plan_review' in active_checkpoints:
        # Pause for user review
        _update_pipeline_state(job_id, 'plan_review', 'checkpoint', pipeline_state)
        logger.info(f"Job {job_id}: paused at plan_review checkpoint")
    else:
        # Auto-continue to input_writer
        await _mcp_stage_input_writer(job, pipeline_state, active_checkpoints)


async def _mcp_stage_input_writer(job, pipeline_state, active_checkpoints):
    """Execute input_writer() and decide whether to checkpoint."""
    job_id = job['id']
    mgr = _get_mcp_server_manager()

    from mcp_client import FoamAgentMCPClient
    client = FoamAgentMCPClient(mgr.url)

    _update_pipeline_state(job_id, 'generating', 'running', pipeline_state)
    _append_mcp_log(job_id, 'input_writer', 'Starting input_writer() ...')

    user_prompt = pipeline_state.get('augmented_prompt') or job['prompt']

    async with client:
        files_result = await client.input_writer(
            case_name=pipeline_state['case_name'],
            subtasks=pipeline_state['subtasks'],
            user_requirement=user_prompt,
            case_solver=pipeline_state['case_solver'],
            case_domain=pipeline_state['case_domain'],
            case_category=pipeline_state['case_category'],
        )

    # Save file generation result (sanitize directory name for bash safety)
    case_dir = files_result.get('case_dir', '')
    case_dir = _sanitize_case_dir(case_dir)
    pipeline_state['case_dir'] = case_dir
    pipeline_state['allrun_script'] = files_result.get('allrun_script', '')

    _append_mcp_log(job_id, 'input_writer', f"Completed: case_dir={case_dir}")
    logger.info(f"Job {job_id}: input_writer() completed — case_dir={case_dir}")

    # Upload generated files so user can browse them
    run_dir = os.path.join(FOAM_AGENT_DIR, "runs", str(job_id))
    os.makedirs(run_dir, exist_ok=True)

    # Write prompt file to run_dir for consistency (use augmented prompt so
    # debugging matches what the LLM actually saw, mirroring auto mode behavior)
    prompt_path = os.path.join(run_dir, "prompt.txt")
    if not os.path.exists(prompt_path):
        with open(prompt_path, "w") as f:
            f.write(user_prompt)

    # Create symlink: runs/{job_id}/output -> case_dir (if not already)
    output_link = os.path.join(run_dir, "output")
    if not os.path.exists(output_link) and case_dir:
        try:
            os.symlink(case_dir, output_link)
        except OSError:
            # Fallback: just record the path
            pass

    if 'files_review' in active_checkpoints:
        # Upload generated OpenFOAM files (from case_dir) for browsing
        storage_base_path = f"public/{job['user_id']}/{job_id}"
        upload_src = case_dir if case_dir else run_dir
        file_tree = build_file_tree(upload_src)
        uploaded_count, failed_count, total_bytes = upload_directory_to_storage(
            upload_src, storage_base_path, supabase
        )
        _update_pipeline_state(job_id, 'files_review', 'checkpoint', pipeline_state,
                               extra_fields={
                                   'result_data': {
                                       'storage_base_path': storage_base_path,
                                       'file_tree': file_tree,
                                       'upload_stats': {'uploaded': uploaded_count, 'failed': failed_count, 'total_bytes': total_bytes},
                                   }
                               })
        logger.info(f"Job {job_id}: paused at files_review checkpoint ({uploaded_count} files uploaded)")
    else:
        # Auto-continue to pre-run
        await _mcp_stage_pre_run(job, pipeline_state, active_checkpoints)


async def _mcp_stage_pre_run(job, pipeline_state, active_checkpoints):
    """Execute pre-run (short simulation) using middleware, then checkpoint or continue."""
    job_id = job['id']
    case_dir = pipeline_state.get('case_dir', '')

    pre_run_end_time = job.get('pre_run_end_time')
    if pre_run_end_time is None:
        pre_run_end_time = 10  # Default

    if pre_run_end_time == -1 or not MIDDLEWARE_DIR:
        # Pre-run disabled — skip directly to full run
        if pre_run_end_time == -1:
            logger.info(f"Job {job_id}: pre-run disabled, skipping to full run")
        else:
            logger.info(f"Job {job_id}: MIDDLEWARE_DIR not set, skipping pre-run")
        await _mcp_stage_full_run(job, pipeline_state)
        return

    _update_pipeline_state(job_id, 'pre_running', 'running', pipeline_state)

    try:
        from pre_run_executor import PreRunExecutor
    except ImportError:
        logger.error(f"Job {job_id}: cannot import PreRunExecutor, skipping pre-run")
        await _mcp_stage_full_run(job, pipeline_state)
        return

    logger.info(f"Job {job_id}: starting pre-run (endTime={pre_run_end_time})")
    _append_mcp_log(job_id, 'pre_run', f"Starting pre-run (endTime={pre_run_end_time})")

    max_pre_run_fix_loops = PRE_RUN_MAX_FIX_ATTEMPTS
    pre_run_fix_count = 0
    prev_errors_signature = None  # used to detect "no progress" loops
    no_progress_streak = 0        # consecutive identical-error iterations
    NO_PROGRESS_BAIL = 2          # bail after this many identical iterations in a row
    no_progress_aborted = False
    executor = PreRunExecutor(case_dir, pre_run_end_time)
    checkpoint_data = executor.run(timeout=PRE_RUN_TIMEOUT)

    # Review+fix loop: if pre-run fails, use MCP review/apply_fixes and retry
    while (not checkpoint_data.get('execution_result', {}).get('success', False)
           and pre_run_fix_count < max_pre_run_fix_loops):
        errors = _collect_case_errors(case_dir)
        if not errors:
            _append_mcp_log(job_id, 'pre_run',
                            f"Pre-run failed but no parseable errors found, cannot auto-fix")
            break

        # Early abort if errors stay identical for NO_PROGRESS_BAIL consecutive
        # iterations — fix loop has stalled, more attempts just waste tokens.
        # Signature: hash of error contents (whitespace-normalized).
        # We allow 1 "no change" before bailing on the 2nd, so the LLM gets 2
        # tries to fix the same error before we give up. Job 458 (buoyantFoam
        # missing div(phi,K)) showed that 1 attempt is not enough — apply_fixes
        # may target the wrong file the first time.
        import hashlib
        normalized_errors = '\n'.join(' '.join(e.split()) for e in errors)
        errors_signature = hashlib.md5(normalized_errors.encode()).hexdigest()
        if prev_errors_signature and errors_signature == prev_errors_signature:
            no_progress_streak += 1
            if no_progress_streak >= NO_PROGRESS_BAIL:
                _append_mcp_log(job_id, 'pre_run',
                                f"Errors unchanged for {no_progress_streak + 1} consecutive iterations "
                                f"(after {pre_run_fix_count} fix attempts) — stopping fix loop")
                logger.warning(
                    f"Job {job_id}: pre-run fix loop stalled "
                    f"({no_progress_streak + 1} identical iterations), aborting"
                )
                no_progress_aborted = True
                break
        else:
            no_progress_streak = 0
        prev_errors_signature = errors_signature

        pre_run_fix_count += 1
        logger.info(f"Job {job_id}: pre-run failed with {len(errors)} errors, "
                    f"review+fix {pre_run_fix_count}/{max_pre_run_fix_loops}")
        _append_mcp_log(job_id, 'pre_run',
                        f"FAILED — review+fix loop {pre_run_fix_count}/{max_pre_run_fix_loops} "
                        f"({len(errors)} errors)")
        _update_pipeline_state(job_id, 'reviewing', 'running', pipeline_state)

        mgr = _get_mcp_server_manager()
        from mcp_client import FoamAgentMCPClient
        client = FoamAgentMCPClient(mgr.url)

        user_prompt = pipeline_state.get('augmented_prompt') or job['prompt']
        async with client:
            review_result = await client.review(
                case_dir=case_dir,
                errors=errors,
                user_requirement=user_prompt,
            )
            analysis = review_result.get('analysis', '')

            fix_result = await client.apply_fixes(
                case_dir=case_dir,
                error_logs=errors,
                review_analysis=analysis,
                user_requirement=user_prompt,
            )
            _append_mcp_log(job_id, 'pre_run',
                            f"Applied fixes ({fix_result.get('status')}), retrying pre-run")
            logger.info(f"Job {job_id}: applied fixes ({fix_result.get('status')}), "
                        f"retrying pre-run")

        # Foam-Agent reports 'no_changes' when the repair rewrote nothing. The
        # case is byte-identical to the one that just failed, so another pre-run
        # can only reproduce the same error — stop now instead of waiting for
        # the identical-errors streak above to notice two rounds later.
        if fix_result.get('status') == 'no_changes':
            logger.warning(f"Job {job_id}: apply_fixes made no changes — stopping fix loop")
            _append_mcp_log(job_id, 'pre_run', "Fix made no changes — stopping")
            no_progress_aborted = True
            break

        _update_pipeline_state(job_id, 'pre_running', 'running', pipeline_state)
        executor = PreRunExecutor(case_dir, pre_run_end_time)
        checkpoint_data = executor.run(timeout=PRE_RUN_TIMEOUT)

    pipeline_state['pre_run_fix_count'] = pre_run_fix_count

    if not checkpoint_data.get('execution_result', {}).get('success', False):
        if no_progress_aborted:
            err_label = (
                f"Pre-run simulation failed: the auto-fix loop made no progress "
                f"after {pre_run_fix_count} attempts (same errors recurred). "
                f"Manual intervention needed — please refine your prompt or simplify the case."
            )
        else:
            err_label = (
                f"Pre-run simulation failed after {pre_run_fix_count} fix attempts. "
                f"Try a simpler prompt or different solver."
            )
        _append_mcp_log(job_id, 'pre_run',
                        f'Pre-run FAILED after {pre_run_fix_count} fix attempts'
                        + (' (no progress)' if no_progress_aborted else ''))
        logger.error(f"Job {job_id}: pre-run failed after {pre_run_fix_count} fix attempts"
                     + (' (early abort: no progress)' if no_progress_aborted else ''))
        _upload_and_fail(
            job_id, job['user_id'],
            err_label,
            run_dir=case_dir or os.path.join(FOAM_AGENT_DIR, "runs", str(job_id)),
            extra_result={
                'checkpoint_data': checkpoint_data,
                'error_category': 'pre_run_no_progress' if no_progress_aborted else 'pre_run_exhausted',
            },
            extra_fields={'pipeline_stage': 'pre_running'},
        )
        return

    pipeline_state['checkpoint_data'] = checkpoint_data
    pipeline_state['original_end_time'] = checkpoint_data.get('original_end_time')

    _append_mcp_log(job_id, 'pre_run',
                    f"Completed: original_endTime={checkpoint_data.get('original_end_time')}")

    # Write detailed diagnostics to simulation.log for engineer review
    diag = checkpoint_data.get('diagnostics') or {}

    solver_log = diag.get('solver_log')
    if solver_log:
        lines = [f"--- Solver Log Summary ({solver_log.get('log_file', '?')}) ---"]
        if solver_log.get('last_time'):
            lines.append(f"  Last timestep: {solver_log['last_time']}")
        if solver_log.get('courant'):
            co = solver_log['courant']
            lines.append(f"  Courant Number — mean: {co.get('mean')}, max: {co.get('max')}")
        for field, vals in solver_log.get('residuals', {}).items():
            lines.append(f"  Residual {field}: initial={vals['initial']:.6e}, final={vals['final']:.6e}")
        if solver_log.get('continuity'):
            ct = solver_log['continuity']
            lines.append(f"  Continuity errors — local: {ct.get('local'):.6e}, "
                         f"global: {ct.get('global'):.6e}, cumulative: {ct.get('cumulative'):.6e}")
        _append_mcp_log(job_id, 'pre_run', '\n'.join(lines))

    field_mm = diag.get('field_min_max')
    if field_mm and isinstance(field_mm, dict):
        lines = ["--- Field Min/Max ---"]
        # Structure: {cellMax: {time_dir: {fname: content}}, cellMin: {...}}
        for func_name, func_data in field_mm.items():
            if isinstance(func_data, dict):
                for time_dir, files in func_data.items():
                    if isinstance(files, dict):
                        for fname, content in files.items():
                            preview = content.strip()[:500] if isinstance(content, str) else str(content)[:500]
                            lines.append(f"  [{func_name}/{time_dir}/{fname}] {preview}")
        _append_mcp_log(job_id, 'pre_run', '\n'.join(lines))

    field_avg = diag.get('field_average')
    if field_avg and isinstance(field_avg, dict):
        lines = ["--- Field Average ---"]
        for time_dir, files in field_avg.items():
            for fname, content in files.items():
                preview = content.strip()[:500] if isinstance(content, str) else str(content)[:500]
                lines.append(f"  [{time_dir}/{fname}] {preview}")
        _append_mcp_log(job_id, 'pre_run', '\n'.join(lines))

    if 'pre_run_review' in active_checkpoints:
        # Upload pre-run results (from case_dir) and pause
        run_dir = os.path.join(FOAM_AGENT_DIR, "runs", str(job_id))
        storage_base_path = f"public/{job['user_id']}/{job_id}"
        upload_src = case_dir if case_dir else run_dir
        file_tree = build_file_tree(upload_src)
        uploaded_count, failed_count, total_bytes = upload_directory_to_storage(
            upload_src, storage_base_path, supabase
        )
        _update_pipeline_state(job_id, 'pre_run_review', 'checkpoint', pipeline_state,
                               extra_fields={
                                   'result_data': {
                                       'checkpoint_data': checkpoint_data,
                                       'checkpoint_phase': 'pre-run',
                                       'storage_base_path': storage_base_path,
                                       'file_tree': file_tree,
                                       'upload_stats': {'uploaded': uploaded_count, 'failed': failed_count, 'total_bytes': total_bytes},
                                   }
                               })
        logger.info(f"Job {job_id}: paused at pre_run_review checkpoint")
    else:
        # Auto-continue to full run
        await _mcp_stage_full_run(job, pipeline_state)


async def _mcp_stage_full_run(job, pipeline_state):
    """Execute full simulation via MCP run().

    No review+fix loop here — errors are caught and fixed during pre-run
    (which is cheap at 10 timesteps).  Full run just executes the final
    simulation with the already-validated configuration.
    """
    job_id = job['id']
    case_dir = pipeline_state.get('case_dir', '')

    # If coming from pre-run, restore original endTime first.
    # Try pipeline_state first; fall back to backup file if pipeline_state lost.
    original_end_time = pipeline_state.get('original_end_time')
    backup_path = os.path.join(case_dir, 'system', 'controlDict.pre-run-backup') if case_dir else ''

    if not original_end_time and backup_path and os.path.exists(backup_path):
        # Recover original_end_time from backup file
        try:
            from controldict_manager import ControlDictManager
            mgr = ControlDictManager(case_dir)
            # Read endTime from the backup (which has the original value)
            import re
            with open(backup_path, 'r') as f:
                backup_content = f.read()
            match = re.search(r'endTime\s+([^;]+?)\s*;', backup_content)
            if match:
                original_end_time = match.group(1).strip()
                logger.warning(f"Job {job_id}: original_end_time recovered from backup: {original_end_time}")
        except Exception as e:
            logger.warning(f"Job {job_id}: failed to recover original_end_time from backup: {e}")

    if original_end_time:
        try:
            from normal_run_preparer import NormalRunPreparer
            preparer = NormalRunPreparer(case_dir, original_end_time)
            preparer.prepare()
            logger.info(f"Job {job_id}: restored endTime={original_end_time} for full run")
        except Exception as e:
            logger.error(f"Job {job_id}: failed to prepare normal-run: {e}", exc_info=True)
            _upload_and_fail(
                job_id, job['user_id'],
                f'Normal-run preparation failed: {str(e)}',
                run_dir=case_dir or os.path.join(FOAM_AGENT_DIR, "runs", str(job_id)),
                extra_fields={'pipeline_stage': 'running'},
            )
            return
    elif backup_path and os.path.exists(backup_path):
        # Backup exists but couldn't extract endTime — restore the whole file
        import shutil
        controldict_path = os.path.join(case_dir, 'system', 'controlDict')
        shutil.copy2(backup_path, controldict_path)
        os.remove(backup_path)
        logger.warning(f"Job {job_id}: restored controlDict from backup (full file copy)")

    _update_pipeline_state(job_id, 'running', 'running', pipeline_state)
    _append_mcp_log(job_id, 'run', f"Starting full simulation run (timeout={SIMULATION_TIMEOUT}s)")

    mgr = _get_mcp_server_manager()
    from mcp_client import FoamAgentMCPClient
    client = FoamAgentMCPClient(mgr.url)

    # Run simulation — no review+fix loop; errors already fixed during pre-run
    async with client:
        run_result = await client.run(case_dir, timeout=SIMULATION_TIMEOUT)

        errors = run_result.get('errors', [])
        _append_mcp_log(job_id, 'run',
                        f"Completed: status={run_result.get('status')}, errors={len(errors)}")

        if errors:
            _append_mcp_log(job_id, 'run',
                            f"WARNING: {len(errors)} errors in full run")
            logger.warning(f"Job {job_id}: full run had {len(errors)} errors")

    # Upload results and complete
    run_dir = os.path.join(FOAM_AGENT_DIR, "runs", str(job_id))
    os.makedirs(run_dir, exist_ok=True)
    output_path = case_dir
    log_path = os.path.join(run_dir, "simulation.log")

    # Append final summary to the MCP pipeline log
    _append_mcp_log(job_id, 'summary',
                    f"Case={pipeline_state.get('case_name')}, "
                    f"Solver={pipeline_state.get('case_solver')}, "
                    f"PreRunFixLoops={pipeline_state.get('pre_run_fix_count', 0)}, "
                    f"FinalStatus={run_result.get('status')}, "
                    f"RemainingErrors={len(errors)}")

    allrun_audit = _run_allrun_audit(run_dir, job_id)
    _upload_and_complete(job_id, job['user_id'], run_dir, output_path, log_path, allrun_audit,
                         upload_dir=case_dir)


# --- 8. 核心工作逻辑 ---

def _poll_bound_pipeline_job():
    """Check if the exclusively-bound controlled-pipeline job is ready to resume.

    Returns the job dict if it has been re-queued (user confirmed a checkpoint),
    or None if still waiting / terminal / no binding.
    """
    global _bound_pipeline_job_id, _bound_checkpoint_since
    if _bound_pipeline_job_id is None:
        return None

    job_id = _bound_pipeline_job_id
    try:
        resp = supabase.table('simulations').select('*').eq('id', job_id).execute()
        if not resp.data:
            logger.warning(f"Bound job {job_id} not found in DB — releasing lock")
            _bound_pipeline_job_id = None
            _bound_checkpoint_since = None
            return None

        job = resp.data[0]
        status = job.get('status')

        # --- Checkpoint timeout: auto-fail if user doesn't confirm in time ---
        if status == 'checkpoint' and _bound_checkpoint_since is not None:
            elapsed = (datetime.now(timezone.utc) - _bound_checkpoint_since).total_seconds()
            if elapsed > CHECKPOINT_TIMEOUT:
                pipeline_stage = job.get('pipeline_stage', 'unknown')
                logger.warning(
                    f"Bound job {job_id}: checkpoint '{pipeline_stage}' timed out "
                    f"after {int(elapsed)}s (limit={CHECKPOINT_TIMEOUT}s). Auto-failing."
                )
                run_dir = (job.get('pipeline_state') or {}).get('case_dir') or \
                          os.path.join(FOAM_AGENT_DIR, "runs", str(job_id))
                _upload_and_fail(
                    job_id, job['user_id'],
                    f"Checkpoint '{pipeline_stage}' timed out: no confirmation "
                    f"received within {CHECKPOINT_TIMEOUT // 60} minutes.",
                    run_dir=run_dir,
                    extra_fields={'pipeline_stage': pipeline_stage},
                )
                _bound_pipeline_job_id = None
                _bound_checkpoint_since = None
                return None

        # Check if user confirmed the checkpoint (flag in pipeline_state).
        # The confirm API sets pipeline_state.confirmed=True while keeping
        # status='checkpoint', so claim_next_job() cannot steal this job.
        pipeline_state = job.get('pipeline_state') or {}
        # Step mode (v2): a revise request uses the same wake-up mechanism as
        # confirm (status stays 'checkpoint', only the bound worker sees it).
        # pending_action is left in place for step_pipeline to consume.
        if (status == 'checkpoint' and pipeline_state.get('version') == 2
                and pipeline_state.get('pending_action') and not pipeline_state.get('confirmed')):
            supabase.table('simulations').update({
                'status': 'running',
                'pipeline_state': pipeline_state,
            }).eq('id', job_id).execute()
            job['pipeline_state'] = pipeline_state
            job['status'] = 'running'
            _bound_checkpoint_since = None
            logger.info(f"Bound job {job_id}: revise requested at '{job.get('pipeline_stage')}', resuming")
            return job

        if status == 'checkpoint' and pipeline_state.get('confirmed'):
            # Clear the confirmed flag and set status to running
            pipeline_state.pop('confirmed', None)
            pipeline_state.pop('confirmed_at', None)
            supabase.table('simulations').update({
                'status': 'running',
                'pipeline_state': pipeline_state,
            }).eq('id', job_id).execute()
            # Update job dict with latest pipeline_state for downstream use
            job['pipeline_state'] = pipeline_state
            job['status'] = 'running'
            _bound_checkpoint_since = None
            logger.info(f"Bound job {job_id}: checkpoint confirmed, resuming")
            return job

        # Legacy support: if confirm endpoint set status='queued' (old behavior)
        if status == 'queued':
            supabase.table('simulations').update(
                {'status': 'running'}
            ).eq('id', job_id).eq('status', 'queued').execute()
            _bound_checkpoint_since = None
            logger.info(f"Bound job {job_id}: checkpoint confirmed (legacy queued), resuming")
            return job

        if status in ('completed', 'failed', 'cancelled'):
            logger.info(f"Bound job {job_id}: reached terminal status={status}, releasing lock")
            _bound_pipeline_job_id = None
            _bound_checkpoint_since = None
            _step_llm_configs.pop(job_id, None)
            return None

        # Still at checkpoint (not confirmed) or running — keep waiting
        return None

    except Exception as e:
        logger.error(f"Error polling bound job {job_id}: {e}", exc_info=True)
        return None


def find_and_process_job():
    """
    查找一个'queued'状态的任务并处理它。
    如果没有任务，则返回 False。如果处理了任务，则返回 True。

    Uses the claim_next_job() PostgreSQL RPC function which atomically
    selects and locks the next queued job using FOR UPDATE SKIP LOCKED,
    preventing multiple Workers from claiming the same job.

    Worker exclusivity: if this worker is bound to a controlled-pipeline job
    (waiting at a checkpoint), it will ONLY poll that job and refuse to claim
    any other work until the bound job completes or fails.

    Routes based on pipeline_mode:
    - 'controlled': MCP stage-by-stage pipeline with optional checkpoints
    - 'auto' (default): Foam-Agent subprocess one-shot execution
    """
    # --- Exclusive binding: if we're waiting on a checkpoint job, only poll that ---
    if _bound_pipeline_job_id is not None:
        bound_job = _poll_bound_pipeline_job()
        if bound_job is not None:
            logger.info(f"Job {bound_job['id']}: resuming bound controlled pipeline")
            _handle_controlled_pipeline(bound_job)
            return True
        # Still waiting on bound job — do NOT claim other work
        return False

    # --- Normal path: claim the next available queued job ---
    # Atomically claim the next queued job via RPC.
    response = supabase.rpc('claim_next_job').execute()

    if not response.data:
        return False

    job = response.data[0]
    job_id = job['id']
    if _release_local_job(job):
        time.sleep(30)  # damp the claim/release loop until the SQL function is fixed
        return False
    _update_stats(current_job_id=job_id)
    logger.info(f"[{WORKER_ID}] Claimed job {job_id} via claim_next_job() RPC. Processing...")

    # --- claude-bridge affinity: only bridge-equipped workers may run these jobs ---
    wants_bridge = (job.get('llm_config') or {}).get('model_provider') == 'claude-bridge'
    if wants_bridge and not CLAUDE_BRIDGE_URL:
        logger.info(
            f"Job {job_id}: requires claude-bridge but CLAUDE_BRIDGE_URL is not set "
            f"on {WORKER_ID}. Re-queuing for a bridge-equipped worker."
        )
        supabase.table('simulations').update({'status': 'queued'}).eq('id', job_id).execute()
        _update_stats(current_job_id=None)
        time.sleep(10)  # damp requeue ping-pong while no bridge-equipped worker is online
        return False

    # --- claude-bridge preflight: don't send a job into a dead login ---
    # Without this the job runs all the way to the planner node and fails there
    # (#704/#705/#707, 2026-08-31). An expired login needs an operator to
    # re-authenticate, so fail fast with an actionable message; a bridge that is
    # merely down or flaky is transient, so re-queue instead.
    if wants_bridge:
        bridge_health = _check_claude_bridge()
        if bridge_health["status"] == "auth_expired":
            logger.error(
                f"[{WORKER_ID}] claude-bridge login expired — failing job {job_id} early. "
                f"Re-authenticate with `claude` on the bridge host. Detail: {bridge_health['detail']}"
            )
            msg, cat = _diagnose_error_text(
                bridge_health["detail"], 'claude-bridge', is_byok=False
            )
            _upload_and_fail(
                job_id, job.get('user_id'),
                msg or "The platform's subscription-Claude bridge is not authenticated.",
                extra_result={'error_category': cat or 'bridge_auth_error'},
            )
            _update_stats(current_job_id=None)
            return True
        if bridge_health["status"] in ("unreachable", "error"):
            logger.warning(
                f"[{WORKER_ID}] claude-bridge {bridge_health['status']} "
                f"({bridge_health['detail']}) — re-queuing job {job_id}."
            )
            supabase.table('simulations').update({'status': 'queued'}).eq('id', job_id).execute()
            _update_stats(current_job_id=None)
            time.sleep(10)
            return False

    # --- Controlled pipeline mode: MCP stage-by-stage ---
    pipeline_mode = job.get('pipeline_mode', 'auto')
    if pipeline_mode == 'controlled':
        # --- Worker affinity check for checkpoint-resumed jobs ---
        pipeline_state = job.get('pipeline_state') or {}
        assigned_worker = pipeline_state.get('assigned_worker_id')
        if assigned_worker and assigned_worker != WORKER_ID:
            # This job belongs to a different worker. Re-queue it so the
            # correct worker (with access to the same filesystem / MCP state)
            # can pick it up, preventing cross-machine path mismatches.
            logger.warning(
                f"Job {job_id}: worker affinity mismatch — assigned to "
                f"{assigned_worker}, but claimed by {WORKER_ID}. Re-queuing."
            )
            supabase.table('simulations').update(
                {'status': 'queued'}
            ).eq('id', job_id).execute()
            return False

        logger.info(f"Job {job_id}: controlled pipeline mode")
        _handle_controlled_pipeline(job)
        return True

    # --- Auto mode: standard flow → Foam-Agent subprocess ---

    # Read user LLM config and build subprocess environment
    llm_config = job.get('llm_config') or {}
    child_env = _build_subprocess_env()
    temp_codex_dir = None  # Track temp dir for cleanup

    # Inject user-provided API key
    user_api_key = llm_config.get('api_key')
    if user_api_key:
        provider = llm_config.get('model_provider', 'openai')
        if provider == 'anthropic':
            child_env['ANTHROPIC_API_KEY'] = user_api_key
        else:
            child_env['OPENAI_API_KEY'] = user_api_key
        logger.info(f"Job {job_id}: using user-provided API key for provider={provider}")

    # Inject user-provided Codex OAuth token
    codex_token = llm_config.get('codex_token')
    if codex_token:
        # Write token to a temp auth.json and set CODEX_HOME so
        # Foam-Agent's _load_codex_oauth() finds it automatically
        temp_codex_dir = os.path.join(FOAM_AGENT_DIR, "runs", str(job_id), ".codex_auth")
        os.makedirs(temp_codex_dir, exist_ok=True)
        auth_json_path = os.path.join(temp_codex_dir, "auth.json")
        with open(auth_json_path, "w") as f:
            json.dump({"access_token": codex_token}, f)
        child_env['CODEX_HOME'] = temp_codex_dir
        logger.info(f"Job {job_id}: wrote Codex OAuth token to {auth_json_path}")

    # Immediately clear sensitive tokens from DB (privacy)
    sensitive_keys = {'api_key', 'codex_token', 'base_url'}
    if any(llm_config.get(k) for k in sensitive_keys):
        try:
            safe_config = {k: v for k, v in llm_config.items() if k not in sensitive_keys}
            supabase.table('simulations').update(
                {'llm_config': safe_config if safe_config else None}
            ).eq('id', job_id).execute()
            logger.info(f"Job {job_id}: cleared sensitive tokens from database")
        except Exception as e:
            logger.warning(f"Job {job_id}: failed to clear tokens from DB: {e}")

    # Prepare run directory and files
    run_dir = os.path.join(FOAM_AGENT_DIR, "runs", str(job_id))
    os.makedirs(run_dir, exist_ok=True)

    prompt_text = job['prompt']
    prompt_warnings = _check_prompt(prompt_text, job_id)
    case_archive_info = (job.get('parameters') or {}).get('case_archive')
    if case_archive_info:
        # An uploaded case carries its own specification; a short request
        # ("just run it", or nothing at all) is the normal way to use it.
        prompt_warnings = [w for w in prompt_warnings if w['type'] != 'underspecified_prompt']
        if not prompt_text.strip():
            # Foam-Agent substitutes this wording itself for an empty request,
            # but the platform notes appended below would make the request
            # non-empty and leave those notes as the only "requirement".
            prompt_text = ("Run the supplied OpenFOAM case while preserving its existing "
                           "physical definition. Diagnose and repair technical problems "
                           "only when execution requires it.")

    # Append platform context to prompt so Foam-Agent is aware of constraints
    if prompt_warnings:
        prompt_text = prompt_text + "\n\n" + "\n".join(
            f"[PLATFORM NOTE] {w['message']}" for w in prompt_warnings
        )

    prompt_path = os.path.join(run_dir, "prompt.txt")
    with open(prompt_path, "w") as f:
        f.write(prompt_text)

    output_path = os.path.join(run_dir, "output")
    log_path = os.path.join(run_dir, "simulation.log")

    # Download custom mesh file if provided
    custom_mesh_path = None
    mesh_file_info = job.get('mesh_file')
    if mesh_file_info:
        custom_mesh_path = _download_mesh_file(job_id, mesh_file_info, run_dir)
        if not custom_mesh_path:
            _upload_and_fail(job_id, job['user_id'],
                             'Failed to download uploaded mesh file.',
                             run_dir=run_dir,
                             extra_result={'error_category': 'mesh_download_failed'})
            return True

    # Download and vet an uploaded existing case, if any
    case_archive_path = None
    if case_archive_info:
        case_archive_path = _download_case_archive(job_id, case_archive_info, run_dir)
        if not case_archive_path:
            _upload_and_fail(job_id, job['user_id'],
                             'Failed to download the uploaded case archive.',
                             run_dir=run_dir,
                             extra_result={'error_category': 'case_archive_download_failed'})
            return True
        problem = _case_archive_problem(case_archive_path)
        if problem:
            _upload_and_fail(job_id, job['user_id'], problem, run_dir=run_dir,
                             extra_result={'error_category': 'case_archive_rejected'})
            return True

    # Write task_settings.json — records all non-secret settings for post-hoc analysis.
    # Uploaded to Supabase Storage alongside other run files.
    task_settings = {
        'job_id': str(job_id),
        'user_id': job.get('user_id'),
        'created_at': job.get('created_at'),
        'model_provider': llm_config.get('model_provider') or 'openai-codex',
        'model_version': llm_config.get('model_version') or DEFAULT_CODEX_MODEL,
        'has_user_api_key': bool(llm_config.get('api_key')),
        'has_codex_token': bool(llm_config.get('codex_token')),
        'base_url': llm_config.get('base_url'),
        'pipeline_mode': job.get('pipeline_mode', 'auto'),
        'pre_run_end_time': job.get('pre_run_end_time'),
        'checkpoints': (job.get('pipeline_state') or {}).get('active_checkpoints'),
        'worker_id': WORKER_ID,
        'prompt_warnings': prompt_warnings if prompt_warnings else None,
        'has_custom_mesh': bool(custom_mesh_path),
        'mesh_original_name': (mesh_file_info or {}).get('original_name'),
        'imported_case': (case_archive_info or {}).get('original_name'),
    }
    try:
        with open(os.path.join(run_dir, "task_settings.json"), "w") as f:
            json.dump(task_settings, f, indent=2, default=str)
    except Exception as e:
        logger.warning(f"Job {job_id}: failed to write task_settings.json: {e}")

    try:
        # Set env vars for Foam-Agent's Config.__post_init__() to read natively
        effective_provider = llm_config.get('model_provider') or 'openai-codex'
        effective_version = llm_config.get('model_version') or DEFAULT_CODEX_MODEL

        # OpenAI-compatible providers (DeepSeek, Qwen): map to 'openai' for Foam-Agent
        # and set OPENAI_API_BASE so LangChain's ChatOpenAI routes to the correct endpoint.
        # If user picked qwen/deepseek but didn't supply base_url, fall back to the
        # provider's standard endpoint — otherwise the request goes to api.openai.com
        # and gets rejected with "Incorrect API key" (2026-05-21 incident).
        base_url = llm_config.get('base_url')
        if not base_url and effective_provider in PROVIDER_DEFAULT_BASE_URLS:
            base_url = PROVIDER_DEFAULT_BASE_URLS[effective_provider]
            logger.info(f"Job {job_id}: using default base_url for {effective_provider} → {base_url}")
        if effective_provider == 'claude-bridge':
            # Subscription Claude via the local claude-bridge sidecar (OpenAI-compatible).
            base_url = base_url or CLAUDE_BRIDGE_URL
            if not llm_config.get('model_version'):
                effective_version = 'opus'
            child_env['OPENAI_API_KEY'] = CLAUDE_BRIDGE_TOKEN or 'sk-bridge-local'
            logger.info(f"Job {job_id}: claude-bridge → {base_url} (claude model: {effective_version})")
        if base_url:
            child_env['OPENAI_API_BASE'] = base_url
            logger.info(f"Job {job_id}: OPENAI_API_BASE={base_url}")
        if effective_provider in ('deepseek', 'qwen', 'claude-bridge'):
            logger.info(f"Job {job_id}: mapping provider '{effective_provider}' → 'openai' (OpenAI-compatible)")
            effective_provider = 'openai'

        child_env['FOAMAGENT_MODEL_PROVIDER'] = effective_provider
        child_env['FOAMAGENT_MODEL_VERSION'] = effective_version
        child_env['FOAM_OUTPUT_DIR'] = os.path.abspath(output_path)
        child_env['FOAM_PROMPT_PATH'] = os.path.abspath(prompt_path)
        if custom_mesh_path:
            child_env['FOAM_CUSTOM_MESH_PATH'] = os.path.abspath(custom_mesh_path)
        logger.info(f"Job {job_id}: using provider={effective_provider}, model={effective_version}")
        if custom_mesh_path:
            logger.info(f"Job {job_id}: custom mesh → {custom_mesh_path}")

        # Run Foam-Agent through its own CLI rather than importing its internals.
        # Until 2026-11 this was `python -c "from main import main; main(...)"`,
        # which broke silently on the upstream refactor: main() now *returns* a
        # failed state instead of raising, so the import wrapper exited 0 for
        # every failed workflow and the worker would have recorded each one as
        # completed. The CLI turns the final state into an exit status itself
        # (0 ok, 2 failed / partial, 1 crash) and is the interface upstream
        # keeps stable. Config still reads FOAMAGENT_MODEL_PROVIDER/VERSION.
        command = [
            "python", "src/main.py",
            "--prompt_path", os.path.abspath(prompt_path),
            "--output_dir", os.path.abspath(output_path),
        ]
        if custom_mesh_path:
            command += ["--custom_mesh_path", os.path.abspath(custom_mesh_path)]
        if case_archive_path:
            # Foam-Agent imports the archive: a read-only original, a work tree
            # it runs and repairs, and its report under output/.
            command += ["--case_path", os.path.abspath(case_archive_path)]

        logger.info(f"Executing command for job {job_id}: {' '.join(command)}")
        logger.info(f"Log file for this run will be at: {log_path}")

        # Per-job timeout (user-configurable) or global default
        job_timeout = SIMULATION_TIMEOUT
        if job.get('timeout_minutes'):
            job_timeout = int(job['timeout_minutes']) * 60
            logger.info(f"Job {job_id}: using custom timeout {job['timeout_minutes']} min")

        # Run Foam-Agent subprocess with polling
        returncode, cancelled, timed_out, disk_exceeded = _run_subprocess_with_polling(
            on_progress=lambda stage: _publish_auto_stage(job_id, stage),
            command=command,
            cwd=FOAM_AGENT_DIR,
            env=child_env,
            log_path=log_path,
            job_id=job_id,
            timeout=job_timeout,
            run_dir=run_dir,
        )

        if _handle_cancelled_or_timeout(job_id, job['user_id'], run_dir, log_path,
                                        cancelled, timed_out, disk_exceeded,
                                        output_path=output_path):
            return True

        # Post-execution Allrun security audit
        allrun_audit = _run_allrun_audit(run_dir, job_id)

        # Handle completion based on return code
        is_byok = bool(llm_config.get('api_key') or llm_config.get('codex_token'))
        status, err_cat, error_msg, extra = _decide_outcome(
            returncode, log_path, run_dir, effective_provider, is_byok)

        if status == 'completed':
            logger.info(f"Job {job_id} Foam-Agent completed successfully"
                        f"{' (visualization failed)' if extra.get('warning') else ''}.")
            _upload_and_complete(
                job_id, job['user_id'], run_dir, output_path, log_path, allrun_audit,
                extra_result=extra or None,
            )
        else:
            logger.error(f"Job {job_id} failed (rc={returncode}, cat={err_cat}, "
                         f"reason={extra.get('termination_reason')}). Log: {log_path}")
            _upload_and_fail(
                job_id, job['user_id'],
                error_msg,
                run_dir=run_dir,
                extra_result={
                    'log_path_on_server': log_path,
                    'allrun_audit': allrun_audit,
                    'error_category': err_cat,
                    'solver_outcome': _detect_solver_outcome(run_dir),
                    # 失败后案例体检(case_lint):把死因附近的可行动线索给到用户(warning-only)
                    'lint_hints': lint_hints(run_dir),
                    **extra,
                },
            )

    except Exception as e:
        logger.error(f"A critical error occurred while processing job {job_id}: {e}", exc_info=True)
        _upload_and_fail(
            job_id, job['user_id'],
            f"Worker script encountered an exception: {str(e)}",
            run_dir=run_dir,
        )

    finally:
        # Clean up temp Codex auth directory (contains OAuth token)
        if temp_codex_dir and os.path.isdir(temp_codex_dir):
            try:
                shutil.rmtree(temp_codex_dir)
                logger.info(f"Job {job_id}: cleaned up temp Codex auth dir")
            except Exception as e:
                logger.warning(f"Job {job_id}: failed to clean up Codex auth dir: {e}")

    return True


# --- 8. Health check HTTP server ---

_worker_stats = {
    'start_time': datetime.now(timezone.utc).isoformat(),
    'jobs_processed': 0,
    'jobs_succeeded': 0,
    'jobs_failed': 0,
    'current_job_id': None,
}
_stats_lock = threading.Lock()


def _update_stats(**kwargs):
    with _stats_lock:
        _worker_stats.update(kwargs)


def _increment_stat(key):
    with _stats_lock:
        _worker_stats[key] = _worker_stats.get(key, 0) + 1


class _HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != '/health':
            self.send_response(404)
            self.end_headers()
            return
        with _stats_lock:
            stats = dict(_worker_stats)
        stats['worker_id'] = WORKER_ID
        stats['bound_pipeline_job_id'] = _bound_pipeline_job_id
        stats['status'] = 'busy' if stats.get('current_job_id') or _bound_pipeline_job_id else 'idle'
        start = datetime.fromisoformat(stats['start_time'])
        uptime = datetime.now(timezone.utc) - start
        stats['uptime_seconds'] = int(uptime.total_seconds())
        body = json.dumps(stats).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        pass  # Suppress default access logs


def _start_health_server():
    """Start health check HTTP server in a daemon thread."""
    if HEALTH_CHECK_PORT == 0:
        logger.info("Health check server disabled (HEALTH_CHECK_PORT=0)")
        return
    try:
        server = HTTPServer(('0.0.0.0', HEALTH_CHECK_PORT), _HealthHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        logger.info(f"[{WORKER_ID}] Health check server listening on port {HEALTH_CHECK_PORT}")
    except OSError as e:
        logger.warning(f"Failed to start health check server on port {HEALTH_CHECK_PORT}: {e}")


# --- 9. 主循环 ---

def _warmup_mcp_server():
    """Pre-start MCP server at Worker boot to avoid cold-start latency on first job."""
    try:
        _ensure_mcp_server()
        logger.info("MCP server pre-warmed successfully")
    except Exception as e:
        logger.warning(f"MCP server pre-warm failed (will retry on first job): {e}")


def main_loop():
    """
    无限循环，不断地寻找并处理任务。
    """
    # Start health check HTTP server (daemon thread)
    _start_health_server()

    # Validate the platform Codex OAuth token before claiming any jobs.
    # A stale/missing token caused the 2026-04-09 mass-failure incident.
    # Best-effort: log loud errors but don't refuse to start — non-codex
    # BYOK jobs (anthropic, deepseek, qwen, openai-with-key) can still run.
    codex_health = _check_platform_codex_token()
    if codex_health["status"] == "healthy":
        logger.info(f"[{WORKER_ID}] Platform Codex token: {codex_health['detail']}")
    elif codex_health["status"] == "expiring_soon":
        logger.warning(f"[{WORKER_ID}] Platform Codex token EXPIRING SOON: {codex_health['detail']}")
    else:
        logger.error(
            f"[{WORKER_ID}] Platform Codex token UNHEALTHY ({codex_health['status']}): "
            f"{codex_health['detail']}. Non-BYOK codex jobs will fail until refreshed via "
            f"`codex login` on the host."
        )

    # Same idea for the claude-bridge sidecar, when this worker has one.
    if CLAUDE_BRIDGE_URL:
        bridge_health = _check_claude_bridge(force=True)
        if bridge_health["status"] == "healthy":
            logger.info(f"[{WORKER_ID}] claude-bridge: {bridge_health['detail']}")
        else:
            logger.error(
                f"[{WORKER_ID}] claude-bridge UNHEALTHY ({bridge_health['status']}): "
                f"{bridge_health['detail']}. claude-bridge jobs will be re-queued or "
                f"failed until `claude` is re-authenticated on the bridge host."
            )

    # Recover any stale jobs from previous Worker crashes
    recover_stale_jobs()

    # MCP server pre-warm (controlled-pipeline cold-start optimization).
    # Disabled by default since 2026-05-23: controlled mode usage is < 8% of
    # jobs but the warmed-up MCP server holds ~2-3 GB resident for the entire
    # worker lifetime — that plus a new auto-mode subprocess (~3 GB) exceeds
    # the 5 GB cgroup limit and triggers OOM. Set MCP_PREWARM=true to re-enable
    # if controlled-mode latency becomes a complaint.
    if os.environ.get("MCP_PREWARM", "false").lower() in ("1", "true", "yes"):
        _warmup_mcp_server()
    else:
        logger.info(
            f"[{WORKER_ID}] MCP server pre-warm disabled (MCP_PREWARM != true). "
            f"First controlled-pipeline job will cold-start (~30-60s)."
        )

    logger.info(f"[{WORKER_ID}] Worker started. Looking for jobs...")
    while True:
        try:
            # Purge cycle: auto-expire old tasks + hard-delete expired soft-deleted (throttled internally)
            run_purge_cycle()
            expire_orphaned_local_jobs()

            processed_a_job = find_and_process_job()
            if not processed_a_job:
                # 如果没有任务，就休息一下
                time.sleep(2)  # 等待 2 秒（缩短以降低 checkpoint 确认后的延迟）
        except Exception as e:
            logger.error(f"An error occurred in the main loop: {e}", exc_info=True)
            time.sleep(30) # 如果主循环出错，等待更长时间再重试


# --- 9. 脚本入口 ---
if __name__ == "__main__":
    main_loop()
