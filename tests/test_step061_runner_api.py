"""
Step 061: local runner API (runner_api.py, sql/local_runner.sql).

A user's own computer ("runner") runs that user's run_on='local' jobs. It
authenticates with a runner token obtained once through a pairing code and
never holds the service key. Covered here:

  pairing: expiry, single use, token stored as sha256 only
  revocation: token rejected afterwards, running job failed
  isolation: no runner endpoint reaches another user's job, a platform job, or
             a job another runner claimed
  atomic claim, upload path restriction, progress/result_data whitelists
  create endpoint: run_on='local' is quota-exempt, keeps no credentials,
                   refuses step/controlled mode, tolerates a missing column
  worker: never runs a local job; stale recovery leaves local jobs alone

Supabase is an in-memory fake (below) and JWT is overridden; nothing leaves
the process.
"""

import hashlib
import os
import sys
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
USER_A = "aaaaaaaa-0000-0000-0000-000000000001"
USER_B = "bbbbbbbb-0000-0000-0000-000000000002"


# --- in-memory Supabase fake ------------------------------------------------------

def _ts(value):
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def _get(row, col):
    if "->>" in col:  # JSON path, e.g. result_data->>error_category
        outer, inner = col.split("->>", 1)
        val = (row.get(outer) or {}).get(inner)
        return None if val is None else str(val)
    return row.get(col)


class _Query:
    def __init__(self, db, table):
        self.db, self.table = db, table
        self.op, self.payload, self.cols, self.count = "select", None, "*", None
        self.filters, self.order_by, self.limit_n = [], None, None

    def _check_col(self, col):
        base = col.split("->>")[0]
        if self.table == "simulations" and base in self.db.missing_columns:
            raise Exception(f"column simulations.{base} does not exist")

    # builders
    def select(self, cols="*", count=None):
        self.op, self.cols, self.count = "select", cols, count
        for c in cols.split(","):
            if c.strip() != "*":
                self._check_col(c.strip())
        return self

    def insert(self, data):
        self.op, self.payload = "insert", data
        for c in data:
            self._check_col(c)
        return self

    def update(self, data):
        self.op, self.payload = "update", data
        return self

    def _f(self, col, fn):
        self._check_col(col)
        self.filters.append((col, fn))
        return self

    def eq(self, col, val):
        return self._f(col, lambda v: v == val)

    def neq(self, col, val):
        return self._f(col, lambda v: v != val)

    def is_(self, col, val):
        assert val in (None, "null")
        return self._f(col, lambda v: v is None)

    def gt(self, col, val):
        return self._f(col, lambda v: v is not None and _ts(v) > _ts(val))

    def gte(self, col, val):
        return self._f(col, lambda v: v is not None and _ts(v) >= _ts(val))

    def in_(self, col, vals):
        return self._f(col, lambda v: v in vals)

    def order(self, col, desc=False):
        self.order_by = (col, desc)
        return self

    def limit(self, n):
        self.limit_n = n
        return self

    # execution
    def _matches(self):
        rows = self.db.tables.setdefault(self.table, [])
        return [r for r in rows if all(fn(_get(r, c)) for c, fn in self.filters)]

    def _project(self, row):
        if self.cols.strip() == "*":
            return dict(row)
        return {c.strip(): row.get(c.strip()) for c in self.cols.split(",")}

    def execute(self):
        if self.op == "insert":
            rows = self.payload if isinstance(self.payload, list) else [self.payload]
            out = [self.db.add(self.table, **r) for r in rows]
            return SimpleNamespace(data=[dict(r) for r in out], count=None)
        if self.op == "update":
            hook = self.db.before_update.pop(self.table, None)
            if hook:
                hook()
            hit = self._matches()
            for r in hit:
                r.update(self.payload)
            self.db.updates.append((self.table, dict(self.payload), [r.get("id") for r in hit]))
            return SimpleNamespace(data=[dict(r) for r in hit], count=None)
        rows = self._matches()
        if self.order_by:
            col, desc = self.order_by
            rows = sorted(rows, key=lambda r: r.get(col) or "", reverse=desc)
        if self.limit_n is not None:
            rows = rows[: self.limit_n]
        return SimpleNamespace(data=[self._project(r) for r in rows], count=len(rows))


class FakeSupabase:
    def __init__(self, missing_columns=()):
        self.tables = {}
        self.updates = []
        self.before_update = {}
        self.missing_columns = set(missing_columns)
        self._next_id = 100
        self.storage = MagicMock()
        bucket = self.storage.from_.return_value
        bucket.create_signed_upload_url.side_effect = \
            lambda path, options=None: {"signed_url": f"https://storage.test/upload/{path}?token=t",
                                        "token": "t", "path": path}
        bucket.create_signed_url.side_effect = \
            lambda path, expires: {"signedURL": f"https://storage.test/sign/{path}"}
        self.rpc = MagicMock()

    def table(self, name):
        return _Query(self, name)

    def add(self, table, **row):
        now = datetime.now(timezone.utc).isoformat()
        if table == "simulations":
            self._next_id += 1
            base = {"id": self._next_id, "status": "queued", "created_at": now, "deleted_at": None,
                    "runner_id": None, "pipeline_mode": "auto", "pipeline_state": None,
                    "pipeline_stage": None, "result_data": None, "llm_config": None}
            if "run_on" not in self.missing_columns:
                base["run_on"] = "platform"
        elif table == "runners":
            base = {"id": str(uuid.uuid4()), "created_at": now, "last_seen_at": None, "revoked_at": None}
        else:
            base = {"id": str(uuid.uuid4()), "created_at": now, "used_at": None, "runner_id": None}
        base.update(row)
        self.tables.setdefault(table, []).append(base)
        return base

    def row(self, table, id_):
        return next(r for r in self.tables[table] if r["id"] == id_)


# --- harness -------------------------------------------------------------------------

def _sha(s):
    return hashlib.sha256(s.encode()).hexdigest()


class _Base(unittest.TestCase):
    missing_columns = ()

    def setUp(self):
        import api_server
        self.api = api_server
        self.rapi = api_server.runner_api
        self.db = FakeSupabase(self.missing_columns)
        self.patcher = patch.object(api_server, "supabase", self.db)
        self.patcher.start()
        try:
            api_server.limiter.reset()
        except Exception:
            pass

        async def _user(request: api_server.Request):
            return request.headers.get("x-test-user", USER_A)
        api_server.app.dependency_overrides[api_server.verify_jwt] = _user
        from fastapi.testclient import TestClient
        self.client = TestClient(api_server.app)

    def tearDown(self):
        self.patcher.stop()
        self.api.app.dependency_overrides.clear()

    # helpers
    def as_user(self, user):
        return {"x-test-user": user}

    def make_runner(self, user=USER_A, name="laptop", revoked=False):
        token = "far_" + uuid.uuid4().hex
        row = self.db.add("runners", user_id=user, name=name, token_hash=_sha(token),
                          revoked_at=datetime.now(timezone.utc).isoformat() if revoked else None)
        return row, {"Authorization": f"Bearer {token}"}

    def make_job(self, user=USER_A, run_on="local", status="queued", runner_id=None, **kw):
        return self.db.add("simulations", user_id=user, run_on=run_on, status=status,
                           runner_id=runner_id, prompt=kw.pop("prompt", "cavity"), **kw)

    def running_job(self, runner, **kw):
        return self.make_job(user=runner["user_id"], status="running", runner_id=runner["id"], **kw)


# --- pairing -------------------------------------------------------------------------

class TestPairing(_Base):
    def _code(self, user=USER_A):
        resp = self.client.post("/api/v1/runners/pairing-codes", headers=self.as_user(user))
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()

    def _pair(self, code, name="lab pc"):
        return self.client.post("/api/v1/runner/pair", json={"code": code, "name": name})

    def test_code_stored_hashed_and_expires_in_ten_minutes(self):
        body = self._code()
        code = body["code"]
        self.assertRegex(code, r"^[A-Z2-9]{4}-[A-Z2-9]{4}$")
        row = self.db.tables["runner_pairing_codes"][0]
        self.assertEqual(row["code_hash"], _sha(code.replace("-", "")))
        self.assertNotIn(code.replace("-", ""), str(row))
        ttl = _ts(row["expires_at"]) - datetime.now(timezone.utc)
        self.assertTrue(timedelta(minutes=9) < ttl <= timedelta(minutes=10))
        self.assertEqual(row["user_id"], USER_A)

    def test_pair_returns_token_once_and_stores_only_hash(self):
        code = self._code()["code"]
        resp = self._pair(code.lower().replace("-", " "))  # normalised: case, separators
        self.assertEqual(resp.status_code, 200, resp.text)
        token = resp.json()["token"]
        self.assertTrue(token.startswith("far_"))
        runner = self.db.tables["runners"][0]
        self.assertEqual(runner["token_hash"], _sha(token))
        self.assertNotIn(token, str(self.db.tables))
        self.assertEqual(runner["user_id"], USER_A)
        self.assertEqual(runner["name"], "lab pc")
        # the token works
        hb = self.client.post("/api/v1/runner/heartbeat", headers={"Authorization": f"Bearer {token}"})
        self.assertEqual(hb.status_code, 200, hb.text)
        self.assertIsNotNone(self.db.row("runners", runner["id"])["last_seen_at"])

    def test_code_is_single_use(self):
        code = self._code()["code"]
        self.assertEqual(self._pair(code).status_code, 200)
        resp = self._pair(code)
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(len(self.db.tables["runners"]), 1)

    def test_concurrent_use_of_one_code_pairs_once(self):
        # Both requests passed the read check; only the conditional update decides.
        code = self._code()["code"]
        row = self.db.tables["runner_pairing_codes"][0]

        def other_request_won():
            row["used_at"] = datetime.now(timezone.utc).isoformat()
        self.db.before_update["runner_pairing_codes"] = other_request_won
        self.assertEqual(self._pair(code).status_code, 400)
        self.assertNotIn("runners", {t for t, rows in self.db.tables.items() if rows})

    def test_expired_code_rejected(self):
        code = self._code()["code"]
        self.db.tables["runner_pairing_codes"][0]["expires_at"] = \
            (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        self.assertEqual(self._pair(code).status_code, 400)
        self.assertFalse(self.db.tables.get("runners"))

    def test_unknown_code_and_bad_name(self):
        self.assertEqual(self._pair("ABCD-EFGH").status_code, 400)
        code = self._code()["code"]
        self.assertEqual(self._pair(code, name="  ").status_code, 400)
        self.assertEqual(self._pair(code, name="x" * 65).status_code, 400)
        # a rejected name does not burn the code
        self.assertEqual(self._pair(code).status_code, 200)

    def test_runner_limit_per_user(self):
        for i in range(self.rapi.MAX_ACTIVE_RUNNERS):
            self.make_runner(name=f"r{i}")
        code = self._code()["code"]
        self.assertEqual(self._pair(code).status_code, 409)

    def test_jwt_is_not_a_runner_token(self):
        resp = self.client.post("/api/v1/runner/heartbeat",
                                headers={"Authorization": "Bearer eyJhbGciOiJIUzI1NiJ9.e30.x"})
        self.assertEqual(resp.status_code, 401)
        self.assertIn(self.client.post("/api/v1/runner/heartbeat").status_code, (401, 403))  # no header


# --- runner management (user side) ------------------------------------------------------

class TestRunnerManagement(_Base):
    def test_list_shows_only_own_runners_without_hash(self):
        self.make_runner(USER_A, "mine")
        self.make_runner(USER_B, "theirs")
        resp = self.client.get("/api/v1/runners", headers=self.as_user(USER_A))
        self.assertEqual(resp.status_code, 200, resp.text)
        runners = resp.json()["runners"]
        self.assertEqual([r["name"] for r in runners], ["mine"])
        self.assertNotIn("token_hash", runners[0])

    def test_revoke_blocks_token_and_fails_running_job(self):
        runner, auth = self.make_runner(USER_A)
        job = self.running_job(runner)
        other_job = self.make_job(USER_A, status="queued")
        resp = self.client.post(f"/api/v1/runners/{runner['id']}/revoke", headers=self.as_user(USER_A))
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertIsNotNone(self.db.row("runners", runner["id"])["revoked_at"])
        self.assertEqual(self.client.post("/api/v1/runner/heartbeat", headers=auth).status_code, 401)
        self.assertEqual(self.client.post("/api/v1/runner/jobs/claim", headers=auth).status_code, 401)
        self.assertEqual(self.db.row("simulations", job["id"])["status"], "failed")
        self.assertEqual(self.db.row("simulations", job["id"])["result_data"]["error_category"],
                         "runner_revoked")
        self.assertEqual(self.db.row("simulations", other_job["id"])["status"], "queued")
        # revoking twice: 404
        again = self.client.post(f"/api/v1/runners/{runner['id']}/revoke", headers=self.as_user(USER_A))
        self.assertEqual(again.status_code, 404)

    def test_cannot_revoke_someone_elses_runner(self):
        runner, auth = self.make_runner(USER_B)
        job = self.running_job(runner)
        resp = self.client.post(f"/api/v1/runners/{runner['id']}/revoke", headers=self.as_user(USER_A))
        self.assertEqual(resp.status_code, 404)
        self.assertIsNone(self.db.row("runners", runner["id"])["revoked_at"])
        self.assertEqual(self.db.row("simulations", job["id"])["status"], "running")
        self.assertEqual(self.client.post("/api/v1/runner/heartbeat", headers=auth).status_code, 200)
        self.assertEqual(self.client.post("/api/v1/runners/not-a-uuid/revoke").status_code, 404)


# --- claim ----------------------------------------------------------------------------

class TestClaim(_Base):
    def _claim(self, auth):
        resp = self.client.post("/api/v1/runner/jobs/claim", headers=auth)
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()["job"]

    def test_claims_only_own_queued_local_jobs(self):
        runner, auth = self.make_runner(USER_A)
        self.make_job(USER_B, run_on="local")                          # someone else's
        self.make_job(USER_A, run_on="platform")                       # platform job
        self.make_job(USER_A, run_on="local", status="cancelled")      # not queued
        self.make_job(USER_A, run_on="local", deleted_at="2026-12-01T00:00:00+00:00")
        self.assertIsNone(self._claim(auth))
        mine = self.make_job(USER_A, run_on="local")
        job = self._claim(auth)
        self.assertEqual(job["id"], mine["id"])
        row = self.db.row("simulations", mine["id"])
        self.assertEqual((row["status"], row["runner_id"]), ("running", runner["id"]))
        self.assertIsNone(self._claim(auth))

    def test_payload_has_no_secrets_and_signed_inputs(self):
        runner, auth = self.make_runner(USER_A)
        self.make_job(USER_A, llm_config={"model_provider": "openai-codex", "model_version": "gpt-5.5",
                                          "api_key": "sk-secret", "codex_token": "tok", "base_url": "u"},
                      mesh_file={"storage_path": f"mesh_uploads/{USER_A}/m.msh", "original_name": "m.msh",
                                 "size_bytes": 10},
                      parameters={"case_archive": {"storage_path": f"case_uploads/{USER_B}/c.zip",
                                                   "original_name": "c.zip", "size_bytes": 5}},
                      timeout_minutes=40, user_rating=3)
        job = self._claim(auth)
        self.assertEqual(job["llm_config"], {"model_provider": "openai-codex", "model_version": "gpt-5.5"})
        self.assertNotIn("sk-secret", str(job))
        self.assertNotIn("user_id", job)
        self.assertNotIn("user_rating", job)
        self.assertEqual(job["timeout_minutes"], 40)
        self.assertEqual(job["pipeline_mode"], "auto")
        self.assertEqual(job["storage_base_path"], f"public/{USER_A}/{job['id']}")
        self.assertIn(f"mesh_uploads/{USER_A}/m.msh", job["mesh_file"]["download_url"])
        # an input outside the owner's own upload folder is never signed
        self.assertIsNone(job["case_archive"]["download_url"])

    def test_claim_is_atomic(self):
        # Runner A reads the candidate, runner B flips it to running first:
        # A's conditional update matches nothing and A gets no job.
        ra, auth_a = self.make_runner(USER_A, "a")
        rb, _ = self.make_runner(USER_A, "b")
        job = self.make_job(USER_A)

        def runner_b_wins():
            row = self.db.row("simulations", job["id"])
            row.update(status="running", runner_id=rb["id"])
        self.db.before_update["simulations"] = runner_b_wins
        self.assertIsNone(self._claim(auth_a))
        self.assertEqual(self.db.row("simulations", job["id"])["runner_id"], rb["id"])
        claim_updates = [u for u in self.db.updates if u[0] == "simulations"]
        self.assertEqual(claim_updates[-1][2], [])  # A's update hit no row

    def test_two_runners_get_different_jobs(self):
        _, auth_a = self.make_runner(USER_A, "a")
        _, auth_b = self.make_runner(USER_A, "b")
        j1, j2 = self.make_job(USER_A), self.make_job(USER_A)
        got = {self._claim(auth_a)["id"], self._claim(auth_b)["id"]}
        self.assertEqual(got, {j1["id"], j2["id"]})


# --- per-job endpoints: isolation ---------------------------------------------------

class TestJobIsolation(_Base):
    """Every per-job runner endpoint refuses jobs the runner does not own."""

    def _calls(self, job_id):
        return [
            ("progress", f"/api/v1/runner/jobs/{job_id}/progress", {"pipeline_stage": "auto_meshing"}),
            ("upload-urls", f"/api/v1/runner/jobs/{job_id}/upload-urls", {"paths": ["system/controlDict"]}),
            ("complete", f"/api/v1/runner/jobs/{job_id}/complete", {"status": "completed", "result_data": {}}),
        ]

    def _assert_refused(self, auth, job):
        before = dict(self.db.row("simulations", job["id"]))
        for name, url, body in self._calls(job["id"]):
            resp = self.client.post(url, json=body, headers=auth)
            self.assertEqual(resp.status_code, 404, f"{name}: {resp.text}")
        self.assertEqual(self.db.row("simulations", job["id"]), before)
        self.db.storage.from_.return_value.create_signed_upload_url.assert_not_called()

    def test_other_users_job(self):
        _, auth = self.make_runner(USER_A)
        rb, _ = self.make_runner(USER_B)
        self._assert_refused(auth, self.running_job(rb))

    def test_other_users_job_even_if_runner_id_matches(self):
        # Defence in depth: ownership is checked on its own, not only via runner_id.
        runner, auth = self.make_runner(USER_A)
        self._assert_refused(auth, self.make_job(USER_B, status="running", runner_id=runner["id"]))

    def test_platform_job_of_same_user(self):
        runner, auth = self.make_runner(USER_A)
        self._assert_refused(auth, self.make_job(USER_A, run_on="platform", status="running",
                                                 runner_id=runner["id"]))

    def test_job_claimed_by_another_runner_of_same_user(self):
        _, auth = self.make_runner(USER_A, "a")
        rb, _ = self.make_runner(USER_A, "b")
        self._assert_refused(auth, self.running_job(rb))

    def test_unknown_job(self):
        _, auth = self.make_runner(USER_A)
        for name, url, body in self._calls(999999):
            self.assertEqual(self.client.post(url, json=body, headers=auth).status_code, 404, name)

    def test_cancelled_job_tells_runner_to_stop(self):
        runner, auth = self.make_runner(USER_A)
        job = self.running_job(runner)
        self.db.row("simulations", job["id"])["status"] = "cancelled"
        for name, url, body in self._calls(job["id"]):
            resp = self.client.post(url, json=body, headers=auth)
            self.assertEqual(resp.status_code, 409, name)
            self.assertEqual(resp.json()["detail"]["status"], "cancelled")
        self.assertEqual(self.db.row("simulations", job["id"])["status"], "cancelled")

    def test_cancel_between_check_and_write_wins(self):
        runner, auth = self.make_runner(USER_A)
        job = self.running_job(runner)
        self.db.before_update["simulations"] = \
            lambda: self.db.row("simulations", job["id"]).update(status="cancelled")
        resp = self.client.post(f"/api/v1/runner/jobs/{job['id']}/complete",
                                json={"status": "completed", "result_data": {}}, headers=auth)
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(self.db.row("simulations", job["id"])["status"], "cancelled")


# --- progress / complete whitelists -------------------------------------------------

class TestWhitelists(_Base):
    def setUp(self):
        super().setUp()
        self.runner, self.auth = self.make_runner(USER_A)
        self.job = self.running_job(self.runner, llm_config={"model_provider": "openai-codex"})
        self.url = f"/api/v1/runner/jobs/{self.job['id']}"

    def test_progress_only_sets_pipeline_stage(self):
        resp = self.client.post(f"{self.url}/progress", headers=self.auth, json={
            "pipeline_stage": "auto_repairing:2", "status": "completed", "user_id": USER_B,
            "llm_config": {"api_key": "x"}, "run_on": "platform", "result_data": {"x": 1}})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["ignored"], ["llm_config", "result_data", "run_on", "status", "user_id"])
        row = self.db.row("simulations", self.job["id"])
        self.assertEqual(row["pipeline_stage"], "auto_repairing:2")
        self.assertEqual((row["status"], row["user_id"], row["run_on"]), ("running", USER_A, "local"))
        self.assertEqual(self.db.updates[-1][1], {"pipeline_stage": "auto_repairing:2"})

    def test_progress_rejects_bad_stage(self):
        for stage in ("Auto Meshing", "x" * 80, 5, "a;drop"):
            resp = self.client.post(f"{self.url}/progress", headers=self.auth, json={"pipeline_stage": stage})
            self.assertEqual(resp.status_code, 400, stage)

    def test_complete_keeps_only_whitelisted_keys(self):
        base = f"public/{USER_A}/{self.job['id']}"
        resp = self.client.post(f"{self.url}/complete", headers=self.auth, json={
            "status": "completed",
            "result_data": {
                "file_tree": {"system": {}}, "upload_stats": {"uploaded": 3, "failed": 0, "total_bytes": 9},
                "zip_storage_path": f"{base}/result.zip", "workflow_report": "output/report.html",
                "warning": "w", "warning_category": "visualization_failed",
                "storage_base_path": f"public/{USER_B}/1",   # server decides this
                "is_platform_test": True, "user_id": USER_B,
            }})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["ignored"], ["is_platform_test", "storage_base_path", "user_id"])
        row = self.db.row("simulations", self.job["id"])
        self.assertEqual(row["status"], "completed")
        rd = row["result_data"]
        self.assertEqual(rd["storage_base_path"], base)
        self.assertEqual(set(rd), {"file_tree", "upload_stats", "zip_storage_path", "workflow_report",
                                   "warning", "warning_category", "storage_base_path"})
        self.assertEqual(row["llm_config"], {"model_provider": "openai-codex"})  # untouched
        self.assertIsNone(row["pipeline_state"])
        self.assertEqual(set(self.db.updates[-1][1]),
                         {"status", "result_data", "updated_at", "pipeline_stage", "pipeline_state"})

    def test_complete_status_only_completed_or_failed(self):
        for status in ("running", "queued", "cancelled", "checkpoint", None):
            resp = self.client.post(f"{self.url}/complete", headers=self.auth,
                                    json={"status": status, "result_data": {}})
            self.assertEqual(resp.status_code, 400, status)
        self.assertEqual(self.db.row("simulations", self.job["id"])["status"], "running")

    def test_failed_gets_an_error_message(self):
        resp = self.client.post(f"{self.url}/complete", headers=self.auth,
                                json={"status": "failed", "result_data": {"error_category": "oom"}})
        self.assertEqual(resp.status_code, 200, resp.text)
        rd = self.db.row("simulations", self.job["id"])["result_data"]
        self.assertEqual(rd["error_category"], "oom")
        self.assertTrue(rd["error"])

    def test_complete_validates_values(self):
        bad = [
            {"zip_storage_path": f"public/{USER_B}/{self.job['id']}/result.zip"},
            {"zip_storage_path": f"public/{USER_A}/{self.job['id']}/../1/result.zip"},
            {"workflow_report": "../../etc/passwd"},
            {"file_tree": "not a tree"},
            {"error_category": "Bad Category!"},
            {"error": "x" * 20000},
        ]
        for rd in bad:
            resp = self.client.post(f"{self.url}/complete", headers=self.auth,
                                    json={"status": "completed", "result_data": rd})
            self.assertEqual(resp.status_code, 400, rd)
        self.assertEqual(self.db.row("simulations", self.job["id"])["status"], "running")
        resp = self.client.post(f"{self.url}/complete", headers=self.auth,
                                json={"status": "completed", "result_data": []})
        self.assertEqual(resp.status_code, 400)


# --- upload URLs -----------------------------------------------------------------------

class TestUploadUrls(_Base):
    def setUp(self):
        super().setUp()
        self.runner, self.auth = self.make_runner(USER_A)
        self.job = self.running_job(self.runner)
        self.url = f"/api/v1/runner/jobs/{self.job['id']}/upload-urls"
        self.sign = self.db.storage.from_.return_value.create_signed_upload_url

    def test_paths_are_confined_to_the_job_folder(self):
        resp = self.client.post(self.url, headers=self.auth,
                                json={"paths": ["output/system/controlDict", "result.zip", "0.5/U"]})
        self.assertEqual(resp.status_code, 200, resp.text)
        base = f"public/{USER_A}/{self.job['id']}"
        body = resp.json()
        self.assertEqual(body["storage_base_path"], base)
        self.assertEqual([u["storage_path"] for u in body["uploads"]],
                         [f"{base}/output/system/controlDict", f"{base}/result.zip", f"{base}/0.5/U"])
        self.db.storage.from_.assert_called_with("simulation_results")
        signed_paths = [c.args[0] for c in self.sign.call_args_list]
        self.assertTrue(all(p.startswith(base + "/") for p in signed_paths))
        self.assertEqual(self.sign.call_args_list[0].args[1].upsert, "true")

    def test_traversal_and_foreign_paths_rejected(self):
        bad = ["../x", "a/../../b", f"../../{USER_B}/1/x", "/etc/passwd", f"/public/{USER_B}/1/x",
               "a//b", "./a", "a/./b", "a\\..\\b", "a\x00b", "", ".codex_auth/auth.json",
               "run/.claude/creds.json", "x" * 600, "/".join(["d"] * 30)]
        for p in bad:
            resp = self.client.post(self.url, headers=self.auth, json={"paths": ["ok.txt", p]})
            self.assertEqual(resp.status_code, 400, repr(p))
        self.sign.assert_not_called()

    def test_batch_size_limited(self):
        self.assertEqual(self.client.post(self.url, headers=self.auth, json={"paths": []}).status_code, 400)
        too_many = [f"f{i}" for i in range(self.rapi.UPLOAD_URLS_PER_CALL + 1)]
        self.assertEqual(self.client.post(self.url, headers=self.auth, json={"paths": too_many}).status_code, 400)

    def test_validator_accepts_openfoam_names(self):
        for p in ("constant/polyMesh/boundary", "0.orig/p_rgh", "log.simpleFoam",
                  "postProcessing/forces/0/coefficient.dat", "processor0/0/U", "plots/Ma (zoom).png"):
            self.assertEqual(self.rapi.validate_relative_path(p), p)


# --- create endpoint ---------------------------------------------------------------------

class TestCreateLocal(_Base):
    def _create(self, body, billable=0):
        count = MagicMock(return_value={"billable": billable, "total": billable, "refunded": 0})
        with patch.object(self.api, "_count_today_billable", count), \
                patch.object(self.api, "_get_user_storage_bytes", return_value=0), \
                patch.object(self.api, "STEP_MODE_ALL_USERS", True):
            resp = self.client.post("/api/v1/simulations", json=body)
        return resp, count

    def test_local_is_exempt_from_daily_quota(self):
        limit = self.api.USER_DAILY_TASK_LIMIT
        resp, _ = self._create({"prompt": "p"}, billable=limit)
        self.assertEqual(resp.status_code, 429)
        resp, count = self._create({"prompt": "p", "run_on": "local"}, billable=limit)
        self.assertEqual(resp.status_code, 200, resp.text)
        count.assert_not_called()
        self.assertEqual(resp.json()["task"]["run_on"], "local")

    def test_local_skips_platform_claude_limit(self):
        with patch.object(self.api, "CLAUDE_OPUS_DAILY_LIMIT", 0):
            resp, _ = self._create({"prompt": "p", "llm_config": {"model_provider": "claude-bridge"}})
            self.assertEqual(resp.status_code, 429)
            resp, _ = self._create({"prompt": "p", "run_on": "local",
                                    "llm_config": {"model_provider": "claude-bridge"}})
            self.assertEqual(resp.status_code, 200, resp.text)

    def test_local_keeps_rate_limit(self):
        codes = [self._create({"prompt": "p", "run_on": "local"})[0].status_code for _ in range(6)]
        self.assertEqual(codes[:5], [200] * 5)
        self.assertEqual(codes[5], 429)

    def test_local_job_stores_no_credentials(self):
        resp, _ = self._create({"prompt": "p", "run_on": "local", "llm_config": {
            "model_provider": "openai-codex", "model_version": "gpt-5.5",
            "api_key": "sk-x", "codex_token": "t", "base_url": "https://x"}})
        self.assertEqual(resp.status_code, 200, resp.text)
        row = self.db.tables["simulations"][-1]
        self.assertEqual(row["llm_config"], {"model_provider": "openai-codex", "model_version": "gpt-5.5"})
        resp, _ = self._create({"prompt": "p", "run_on": "local", "llm_config": {"api_key": "sk-x"}})
        self.assertIsNone(self.db.tables["simulations"][-1]["llm_config"])

    def test_platform_job_unchanged(self):
        resp, count = self._create({"prompt": "p"})
        self.assertEqual(resp.status_code, 200, resp.text)
        count.assert_called_once()
        self.assertEqual(self.db.tables["simulations"][-1]["run_on"], "platform")

    def test_local_auto_only(self):
        for body in ({"pipeline_mode": "controlled", "step_mode": True},
                     {"pipeline_mode": "controlled"},
                     {"step_mode": True}):
            resp, _ = self._create({"prompt": "p", "run_on": "local", **body})
            self.assertEqual(resp.status_code, 400, body)
            self.assertIn("auto mode only", resp.json()["detail"])
        self.assertFalse(self.db.tables.get("simulations"))

    def test_bad_run_on(self):
        resp, _ = self._create({"prompt": "p", "run_on": "gpu-cluster"})
        self.assertEqual(resp.status_code, 400)

    def test_daily_count_excludes_local_jobs(self):
        self.make_job(USER_A, run_on="platform")
        self.make_job(USER_A, run_on="local")
        self.make_job(USER_A, run_on="local")
        self.make_job(USER_A, run_on="platform",
                      result_data={"error_category": "auth_error_platform"})
        self.assertEqual(self.api._count_today_billable(USER_A),
                         {"total": 2, "refunded": 1, "billable": 1})

    def test_queue_status_lists_platform_jobs_only(self):
        p = self.make_job(USER_A, run_on="platform")
        self.make_job(USER_B, run_on="local")
        self.make_job(USER_B, run_on="local", status="running")
        body = self.client.get("/api/v1/queue-status").json()
        self.assertEqual(body, {"queued_count": 1, "running_count": 0, "queued_ids": [str(p["id"])]})


class TestBeforeMigration(_Base):
    """Code deployed before sql/local_runner.sql: no run_on column yet."""
    missing_columns = ("run_on", "runner_id")

    def test_platform_flow_still_works(self):
        with patch.object(self.api, "_get_user_storage_bytes", return_value=0):
            resp = self.client.post("/api/v1/simulations", json={"prompt": "p"})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(self.api._count_today_billable(USER_A)["total"], 1)
        self.assertEqual(self.client.get("/api/v1/queue-status").json()["queued_count"], 1)

    def test_local_job_refused_with_503(self):
        with patch.object(self.api, "_get_user_storage_bytes", return_value=0):
            resp = self.client.post("/api/v1/simulations", json={"prompt": "p", "run_on": "local"})
        self.assertEqual(resp.status_code, 503, resp.text)
        self.assertFalse(self.db.tables.get("simulations"))


# --- migration + worker -------------------------------------------------------------------

class TestMigrationFile(unittest.TestCase):
    def setUp(self):
        with open(os.path.join(ROOT, "sql", "local_runner.sql")) as f:
            self.sql = f.read()
        self.code = "\n".join(l.split("--")[0] for l in self.sql.splitlines())

    def test_claim_next_job_filters_platform_in_same_transaction(self):
        begin, commit = self.code.index("BEGIN;"), self.code.index("COMMIT;")
        col = self.code.index("ADD COLUMN IF NOT EXISTS run_on")
        fn = self.code.index("CREATE OR REPLACE FUNCTION public.claim_next_job()")
        self.assertTrue(begin < col < commit and begin < fn < commit)
        body = self.code[fn:self.code.index("$$ LANGUAGE sql", fn)]
        self.assertIn("run_on = 'platform'", body)
        self.assertIn("FOR UPDATE SKIP LOCKED", body)
        # Kept from the live definition (checked 2026-12-14): never claim soft-deleted jobs.
        self.assertIn("status = 'queued' AND deleted_at IS NULL", body)

    def test_schema(self):
        self.assertIn("token_hash   text        NOT NULL UNIQUE", self.code)
        self.assertNotRegex(self.code, r"\btoken\s+text")  # never the plain token
        self.assertIn("CHECK (run_on IN ('platform', 'local'))", self.code)
        self.assertIn("USING (user_id = auth.uid())", self.code)
        self.assertIn("ALTER TABLE public.runner_pairing_codes ENABLE ROW LEVEL SECURITY", self.code)
        grant = self.code[self.code.index("GRANT SELECT ("):]
        self.assertNotIn("token_hash", grant.split(";")[0])


class TestWorkerClaimFilter(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        env = {"FOAM_AGENT_DIR": "/tmp/test-foam-agent", "SUPABASE_URL": "https://t.supabase.co",
               "SUPABASE_SERVICE_KEY": "k"}
        os.makedirs("/tmp/test-foam-agent", exist_ok=True)
        sys.modules.setdefault("allrun_validator", MagicMock())
        sys.modules.setdefault("token_extractor", MagicMock())
        with patch.dict(os.environ, env, clear=False), \
                patch("supabase.create_client", return_value=MagicMock()):
            sys.modules.pop("worker", None)
            import worker
            cls.worker = worker
        sys.modules.pop("worker", None)

    def _with_db(self, db):
        return patch.object(self.worker, "supabase", db)

    def test_worker_hands_back_a_local_job(self):
        db = FakeSupabase()
        job = db.add("simulations", user_id=USER_A, run_on="local", status="running", prompt="p")
        db.rpc.return_value.execute.return_value = SimpleNamespace(data=[dict(job)])
        with self._with_db(db), patch.object(self.worker.time, "sleep") as sleep, \
                patch.object(self.worker, "_handle_controlled_pipeline") as ctl, \
                patch.object(self.worker, "_build_subprocess_env") as env:
            self.assertFalse(self.worker.find_and_process_job())
        self.assertEqual(db.row("simulations", job["id"])["status"], "queued")
        ctl.assert_not_called()
        env.assert_not_called()
        sleep.assert_called()

    def test_platform_job_is_not_handed_back(self):
        self.assertFalse(self.worker._release_local_job({"id": 1, "run_on": "platform"}))
        self.assertFalse(self.worker._release_local_job({"id": 1}))  # before the migration

    def _stale_db(self, missing=()):
        db = FakeSupabase(missing)
        old = (datetime.now(timezone.utc) - timedelta(hours=30)).isoformat()
        plat = db.add("simulations", user_id=USER_A, status="running", created_at=old,
                      **({} if "run_on" in missing else {"run_on": "platform"}))
        local = None if "run_on" in missing else \
            db.add("simulations", user_id=USER_A, status="running", created_at=old, run_on="local")
        return db, plat, local

    def test_stale_recovery_leaves_local_jobs_alone(self):
        db, plat, local = self._stale_db()
        with self._with_db(db):
            self.worker.recover_stale_jobs()
        self.assertEqual(db.row("simulations", plat["id"])["status"], "queued")
        self.assertEqual(db.row("simulations", local["id"])["status"], "running")

    def test_stale_recovery_before_migration(self):
        db, plat, _ = self._stale_db(missing=("run_on",))
        with self._with_db(db):
            self.worker.recover_stale_jobs()
        self.assertEqual(db.row("simulations", plat["id"])["status"], "queued")


if __name__ == "__main__":
    unittest.main()
