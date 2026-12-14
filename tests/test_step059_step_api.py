"""
Step 059: API for step-by-step controlled mode (v2).

  POST /api/v1/simulations          step_mode=true -> pipeline_state version 2 (contract §1)
  POST /api/v1/simulations/{id}/stage/revise   new endpoint (contract §4)
  POST /api/v1/simulations/{id}/stage/confirm  refuses while a revision is pending (v2 only)

Supabase is a MagicMock and JWT is overridden; nothing leaves the process.
"""

import os
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _client():
    from api_server import app, verify_jwt
    from fastapi.testclient import TestClient

    async def _user():
        return "user-001"
    app.dependency_overrides[verify_jwt] = _user
    return TestClient(app)


def _job(**over):
    job = {"id": 9, "user_id": "user-001", "status": "checkpoint", "pipeline_mode": "controlled",
           "pipeline_stage": "mesh_review",
           "pipeline_state": {"version": 2, "steps": {}, "history": [], "case_dir": "/x"}}
    job.update(over)
    return job


class _Base(unittest.TestCase):
    def setUp(self):
        import api_server
        self.api = api_server
        self.sb = MagicMock()
        self.patcher = patch.object(api_server, "supabase", self.sb)
        self.patcher.start()
        # Each test gets a fresh rate-limit window.
        try:
            api_server.limiter.reset()
        except Exception:
            pass

    def tearDown(self):
        self.patcher.stop()
        self.api.app.dependency_overrides.clear()

    def _select_returns(self, job):
        self.sb.table.return_value.select.return_value.eq.return_value.execute.return_value.data = \
            [job] if job else []

    def _last_update(self):
        return self.sb.table.return_value.update.call_args[0][0]


class TestCreateStepMode(_Base):
    def _post_create(self, body, open_to_all=True):
        self.sb.table.return_value.insert.return_value.execute.return_value.data = [{"id": 1}]
        with patch.object(self.api, "_count_today_billable",
                          return_value={"billable": 0, "total": 0, "refunded": 0}), \
                patch.object(self.api, "_get_user_storage_bytes", return_value=0), \
                patch.object(self.api, "STEP_MODE_ALL_USERS", open_to_all):
            return _client().post("/api/v1/simulations", json=body)

    def _create(self, body):
        resp = self._post_create(body)
        self.assertEqual(resp.status_code, 200, resp.text)
        return self.sb.table.return_value.insert.call_args[0][0]

    def test_step_mode_gated_to_exempt_accounts(self):
        # Rollout gate: without STEP_MODE_ALL_USERS a non-exempt account gets 403
        # and nothing is inserted; plain controlled mode is unaffected.
        resp = self._post_create({"prompt": "p", "pipeline_mode": "controlled", "step_mode": True},
                                 open_to_all=False)
        self.assertEqual(resp.status_code, 403, resp.text)
        self.sb.table.return_value.insert.assert_not_called()
        resp = self._post_create({"prompt": "p", "pipeline_mode": "controlled"}, open_to_all=False)
        self.assertEqual(resp.status_code, 200, resp.text)

    def test_daily_usage_reports_step_mode(self):
        with patch.object(self.api, "_count_today_billable",
                          return_value={"billable": 0, "total": 0, "refunded": 0}):
            for flag in (False, True):
                with patch.object(self.api, "STEP_MODE_ALL_USERS", flag):
                    resp = _client().get("/api/v1/user/daily-usage")
                self.assertEqual(resp.status_code, 200, resp.text)
                self.assertIs(resp.json()["step_mode"], flag)

    def test_step_mode_writes_v2_state(self):
        row = self._create({"prompt": "Mach 3 cylinder", "pipeline_mode": "controlled", "step_mode": True,
                            "checkpoints": ["plan_review"]})
        self.assertEqual(row["pipeline_mode"], "controlled")
        self.assertEqual(row["pipeline_state"], {
            "version": 2, "active_checkpoints": ["mesh_review", "setup_review", "viz_review"],
            "steps": {}, "history": []})

    def test_controlled_without_step_mode_is_v1(self):
        row = self._create({"prompt": "p", "pipeline_mode": "controlled", "checkpoints": ["files_review"]})
        self.assertEqual(row["pipeline_state"], {"active_checkpoints": ["files_review"]})

    def test_step_mode_ignored_in_auto(self):
        row = self._create({"prompt": "p", "step_mode": True})
        self.assertNotIn("pipeline_state", row)
        self.assertNotIn("pipeline_mode", row)


class TestRevise(_Base):
    def _post(self, body, job_id=9):
        return _client().post(f"/api/v1/simulations/{job_id}/stage/revise", json=body)

    def test_revise_sets_pending_action_and_feedback(self):
        self._select_returns(_job())
        resp = self._post({"comment": "  圆柱附近径向加密一倍  "})
        self.assertEqual(resp.status_code, 200, resp.text)
        ps = self._last_update()["pipeline_state"]
        self.assertNotIn("status", self._last_update())  # stays 'checkpoint' (bound worker wakes up)
        self.assertEqual(ps["pending_action"]["type"], "revise")
        self.assertEqual(ps["pending_action"]["comment"], "圆柱附近径向加密一倍")
        self.assertIn("at", ps["pending_action"])
        fb = ps["stage_feedback"]
        self.assertEqual(len(fb), 1)
        self.assertEqual(set(fb[0]), {"stage", "action", "comment", "timestamp"})  # same shape as v1
        self.assertEqual((fb[0]["stage"], fb[0]["action"]), ("mesh_review", "revise"))
        self.assertEqual(ps["history"], [])  # history is the worker's job

    def test_revise_allowed_at_every_review_stage(self):
        for stage in ("mesh_review", "setup_review", "run_failed", "viz_review"):
            self._select_returns(_job(pipeline_stage=stage))
            self.assertEqual(self._post({"comment": "x"}).status_code, 200, stage)

    def test_comment_validation(self):
        self._select_returns(_job())
        for body in ({}, {"comment": ""}, {"comment": "   "}, {"comment": 5}, {"comment": "x" * 2001}):
            resp = self._post(body)
            self.assertEqual(resp.status_code, 400, body)
        self.assertEqual(self._post({"comment": "x" * 2000}).status_code, 200)

    def test_not_found_and_not_owner(self):
        self._select_returns(None)
        self.assertEqual(self._post({"comment": "x"}).status_code, 404)
        self._select_returns(_job(user_id="someone-else"))
        self.assertEqual(self._post({"comment": "x"}).status_code, 403)
        self.sb.table.return_value.update.assert_not_called()

    def test_wrong_state_is_409(self):
        cases = [
            _job(status="running"),
            _job(pipeline_state={"active_checkpoints": ["files_review"]}, pipeline_stage="files_review"),
            _job(pipeline_mode="auto"),
            _job(pipeline_stage="step_meshing"),
            _job(pipeline_state={"version": 2, "pending_action": {"type": "revise", "comment": "a"}}),
            _job(pipeline_state={"version": 2, "confirmed": True}),
        ]
        for job in cases:
            self._select_returns(job)
            self.assertEqual(self._post({"comment": "x"}).status_code, 409, job)
        self.sb.table.return_value.update.assert_not_called()


class TestConfirmGuard(_Base):
    def test_confirm_refused_while_revision_pending(self):
        self._select_returns(_job(pipeline_state={"version": 2, "pending_action": {"type": "revise"}}))
        resp = _client().post("/api/v1/simulations/9/stage/confirm", json={"comment": ""})
        self.assertEqual(resp.status_code, 409)

    def test_confirm_v2_sets_confirmed(self):
        self._select_returns(_job(pipeline_stage="setup_review"))
        resp = _client().post("/api/v1/simulations/9/stage/confirm", json={"comment": "ok"})
        self.assertEqual(resp.status_code, 200)
        ps = self._last_update()["pipeline_state"]
        self.assertTrue(ps["confirmed"])
        self.assertEqual(ps["stage_feedback"][-1]["comment"], "ok")


if __name__ == "__main__":
    unittest.main()
