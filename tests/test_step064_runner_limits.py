"""
Step 064: limits around the local runner and classes (owner's decisions 2026-12-14).

  storage: a local job keeps at most TASK_DISK_LIMIT_MB in Storage, measured
           by listing the job folder; upload URLs stop at the limit; complete
           records the measured size and fails + removes an over-limit job
  liveness: every runner call refreshes last_seen_at; the worker fails a local
           job whose runner has been silent for LOCAL_RUNNER_TIMEOUT_MIN
  rate limits: per user (valid JWT), not per IP, so a class behind one campus
           NAT does not share a single bucket

Uses the in-memory Supabase fake from test_step061; nothing leaves the process.
"""

import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import jwt  # noqa: E402

from test_step061_runner_api import FakeSupabase, USER_A, USER_B, _Base  # noqa: E402

MB = 1024 * 1024


def _storage(db, folders):
    """folders: {prefix: [(name, size_or_None_for_folder), ...]} -> bucket.list/remove fakes."""
    bucket = db.storage.from_.return_value
    removed = []

    def _list(path, options=None):
        opts = options or {}
        items = [{"name": n, "id": None if size is None else f"id-{n}",
                  "metadata": None if size is None else {"size": size}}
                 for n, size in folders.get(path, [])]
        off, lim = opts.get("offset", 0), opts.get("limit", 100)
        return items[off:off + lim]
    bucket.list.side_effect = _list
    bucket.remove.side_effect = lambda paths: removed.extend(paths)
    return removed


class TestStorageCap(_Base):
    def setUp(self):
        super().setUp()
        self.runner, self.h = self.make_runner()
        self.job = self.running_job(self.runner)
        self.base = f"public/{USER_A}/{self.job['id']}"

    def _upload(self):
        return self.client.post(f"/api/v1/runner/jobs/{self.job['id']}/upload-urls",
                                json={"paths": ["output/log.icoFoam"]}, headers=self.h)

    def _complete(self, reported=1):
        return self.client.post(f"/api/v1/runner/jobs/{self.job['id']}/complete", headers=self.h,
                                json={"status": "completed",
                                      "result_data": {"upload_stats": {"total_bytes": reported, "files": 3}}})

    def test_usage_is_recursive_and_paged(self):
        files = [(f"f{i}", 1) for i in range(2500)]
        _storage(self.db, {self.base: [("0.1", None), ("a", 10)], f"{self.base}/0.1": files})
        self.assertEqual(self.rapi.storage_usage(self.base), 2510)

    def test_upload_urls_refused_at_the_limit(self):
        _storage(self.db, {self.base: [("big", self.rapi.JOB_STORAGE_LIMIT_BYTES)]})
        resp = self._upload()
        self.assertEqual(resp.status_code, 413, resp.text)
        self.db.storage.from_.return_value.create_signed_upload_url.assert_not_called()

    def test_upload_urls_allowed_below_the_limit(self):
        _storage(self.db, {self.base: [("small", 5 * MB)]})
        self.assertEqual(self._upload().status_code, 200)

    def test_complete_records_the_measured_size(self):
        _storage(self.db, {self.base: [("output", None)], f"{self.base}/output": [("a", 7 * MB)]})
        resp = self._complete(reported=1)
        self.assertEqual(resp.json()["status"], "completed", resp.text)
        rd = self.db.row("simulations", self.job["id"])["result_data"]
        self.assertEqual(rd["upload_stats"], {"total_bytes": 7 * MB, "files": 3})

    def test_complete_over_the_limit_fails_and_removes_uploads(self):
        removed = _storage(self.db, {self.base: [("output", None)],
                                     f"{self.base}/output": [("a", self.rapi.JOB_STORAGE_LIMIT_BYTES), ("b", 1)]})
        resp = self._complete()
        self.assertEqual(resp.json()["status"], "failed", resp.text)
        row = self.db.row("simulations", self.job["id"])
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["result_data"]["error_category"], "disk_exceeded")
        self.assertEqual(row["result_data"]["upload_stats"], {"total_bytes": 0})
        self.assertEqual(sorted(removed), [f"{self.base}/output/a", f"{self.base}/output/b"])

    def test_storage_outage_does_not_block_the_runner(self):
        self.db.storage.from_.return_value.list.side_effect = RuntimeError("storage down")
        self.assertEqual(self._upload().status_code, 200)
        self.assertEqual(self._complete(reported=42).json()["status"], "completed")
        rd = self.db.row("simulations", self.job["id"])["result_data"]
        self.assertEqual(rd["upload_stats"]["total_bytes"], 42)


class TestLastSeen(_Base):
    def test_any_runner_call_refreshes_last_seen(self):
        runner, h = self.make_runner()
        job = self.running_job(runner)
        _storage(self.db, {})
        self.client.post(f"/api/v1/runner/jobs/{job['id']}/progress",
                         json={"pipeline_stage": "running"}, headers=h)
        self.assertIsNotNone(self.db.row("runners", runner["id"])["last_seen_at"])

    def test_recent_touch_is_not_rewritten(self):
        recent = (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat()
        runner, h = self.make_runner()
        self.db.row("runners", runner["id"])["last_seen_at"] = recent
        job = self.running_job(runner)
        self.client.post(f"/api/v1/runner/jobs/{job['id']}/progress",
                         json={"pipeline_stage": "running"}, headers=h)
        self.assertEqual(self.db.row("runners", runner["id"])["last_seen_at"], recent)


class TestOrphanedLocalJobs(unittest.TestCase):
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

    def _ago(self, minutes):
        return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()

    def _run(self, db):
        self.worker._last_orphan_check = 0.0
        with patch.object(self.worker, "supabase", db):
            self.worker.expire_orphaned_local_jobs()

    def test_silent_runner_job_is_failed(self):
        db = FakeSupabase()
        r = db.add("runners", user_id=USER_A, name="pc", token_hash="h", last_seen_at=self._ago(45))
        job = db.add("simulations", user_id=USER_A, run_on="local", status="running",
                     runner_id=r["id"], updated_at=self._ago(45), result_data={"file_tree": []})
        self._run(db)
        row = db.row("simulations", job["id"])
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["result_data"]["error_category"], "runner_offline")
        self.assertEqual(row["result_data"]["file_tree"], [])

    def test_live_runner_and_platform_jobs_are_left_alone(self):
        db = FakeSupabase()
        live = db.add("runners", user_id=USER_A, name="pc", token_hash="h", last_seen_at=self._ago(2))
        old = db.add("runners", user_id=USER_B, name="pc", token_hash="h2", last_seen_at=self._ago(90))
        j_live = db.add("simulations", user_id=USER_A, run_on="local", status="running",
                        runner_id=live["id"], updated_at=self._ago(90))
        j_recent = db.add("simulations", user_id=USER_B, run_on="local", status="running",
                          runner_id=old["id"], updated_at=self._ago(3))   # job itself just updated
        j_plat = db.add("simulations", user_id=USER_A, run_on="platform", status="running",
                        updated_at=self._ago(300))
        self._run(db)
        for j in (j_live, j_recent, j_plat):
            self.assertEqual(db.row("simulations", j["id"])["status"], "running")

    def test_throttled(self):
        db = MagicMock()
        self.worker._last_orphan_check = __import__("time").time()
        with patch.object(self.worker, "supabase", db):
            self.worker.expire_orphaned_local_jobs()
        db.table.assert_not_called()

    def test_before_migration_is_silent(self):
        db = FakeSupabase(missing_columns=("run_on",))
        db.add("simulations", user_id=USER_A, status="running")
        with patch.object(self.worker.logger, "error") as err:
            self._run(db)
        err.assert_not_called()


class TestRateKey(unittest.TestCase):
    def setUp(self):
        import api_server
        self.api = api_server

    def _req(self, auth=None, ip="10.0.0.1"):
        req = MagicMock()
        req.headers = {"authorization": auth} if auth else {}
        req.client.host = ip
        return req

    def _token(self, sub, secret):
        return jwt.encode({"sub": sub, "aud": "authenticated",
                           "exp": datetime.now(timezone.utc) + timedelta(minutes=5)}, secret, algorithm="HS256")

    def test_valid_jwt_keys_by_user_not_ip(self):
        with patch.object(self.api, "SUPABASE_JWT_SECRET", "s3cret"):
            a = self.api._rate_key(self._req("Bearer " + self._token(USER_A, "s3cret")))
            b = self.api._rate_key(self._req("Bearer " + self._token(USER_B, "s3cret")))
        self.assertEqual((a, b), ("user:" + USER_A, "user:" + USER_B))

    def test_forged_or_missing_token_falls_back_to_ip(self):
        with patch.object(self.api, "SUPABASE_JWT_SECRET", "s3cret"):
            forged = self.api._rate_key(self._req("Bearer " + self._token(USER_A, "wrong")))
            anon = self.api._rate_key(self._req())
        self.assertEqual((forged, anon), ("10.0.0.1", "10.0.0.1"))


if __name__ == "__main__":
    unittest.main()
