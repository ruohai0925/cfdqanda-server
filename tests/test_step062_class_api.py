"""
Step 062: classes and the teacher view (class_api.py, sql/class_view.sql).

  - non-members and students cannot read a class; a teacher sees only their class's jobs
  - joining needs consent and a valid, live code
  - a new job gets the class only for a current student, and not when submitted as personal
  - file access: only paths inside a job of the class, no traversal

Supabase is an in-memory fake (FakeSupabase below) and JWT is overridden;
nothing leaves the process.
"""

import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from itertools import count
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


# ---------------------------------------------------------------- fake Supabase

class _Resp:
    def __init__(self, data):
        self.data = data


class _Query:
    def __init__(self, db, table):
        self.db, self.table = db, table
        self.op, self.payload, self.filters = "select", None, []
        self._order, self._limit = None, None

    def select(self, *_a, **_k):
        self.op = "select"
        return self

    def insert(self, row):
        self.op, self.payload = "insert", row
        return self

    def update(self, fields):
        self.op, self.payload = "update", fields
        return self

    def eq(self, k, v):
        self.filters.append(lambda r: r.get(k) == v)
        return self

    def in_(self, k, values):
        values = list(values)
        self.filters.append(lambda r: r.get(k) in values)
        return self

    def order(self, k, desc=False):
        self._order = (k, desc)
        return self

    def limit(self, n):
        self._limit = n
        return self

    def execute(self):
        if self.db.fail_tables and self.table in self.db.fail_tables:
            raise RuntimeError(f"relation {self.table} does not exist")
        rows = self.db.tables.setdefault(self.table, [])
        if self.op == "insert":
            row = dict(self.payload)
            if self.table in ("classes", "simulations"):
                row.setdefault("id", next(self.db.ids))
                row.setdefault("created_at", _iso(datetime.now(timezone.utc)))
            if self.table == "classes":
                row.setdefault("archived_at", None)
            rows.append(row)
            return _Resp([dict(row)])
        hits = [r for r in rows if all(f(r) for f in self.filters)]
        if self.op == "update":
            for r in hits:
                r.update(self.payload)
            return _Resp([dict(r) for r in hits])
        if self._order:
            k, desc = self._order
            hits.sort(key=lambda r: r.get(k) or "", reverse=desc)
        if self._limit is not None:
            hits = hits[:self._limit]
        return _Resp([dict(r) for r in hits])


class _Bucket:
    def __init__(self, db):
        self.db = db

    def create_signed_url(self, path, seconds):
        self.db.signed.append((path, seconds))
        return {"signedURL": f"https://storage.test/sign/{path}?token=t", "signedUrl": "x"}


class _Storage:
    def __init__(self, db):
        self.db = db

    def from_(self, bucket):
        assert bucket == "simulation_results"
        return _Bucket(self.db)


class _User:
    def __init__(self, uid, email):
        self.id, self.email = uid, email


class _Admin:
    def __init__(self, db):
        self.db = db

    def list_users(self, page=1, per_page=50):
        users = self.db.auth_users[(page - 1) * per_page: page * per_page]
        return [_User(u, e) for u, e in users]


class _Auth:
    def __init__(self, db):
        self.admin = _Admin(db)


class FakeSupabase:
    def __init__(self):
        self.tables = {}
        self.ids = count(100)
        self.signed = []
        self.fail_tables = set()
        self.auth_users = []
        self.storage = _Storage(self)
        self.auth = _Auth(self)

    def table(self, name):
        return _Query(self, name)


def _iso(t):
    return t.isoformat()


NOW = datetime.now(timezone.utc)


def _ago(**kw):
    return _iso(NOW - timedelta(**kw))


# ---------------------------------------------------------------- fixtures

TEACHER = {"id": "teacher-a", "email": "teacher-a@example.com"}
TEACHER_B = {"id": "teacher-b", "email": "teacher-b@example.com"}
STUDENT = {"id": "stu-1", "email": "stu1@example.com"}
STUDENT_2 = {"id": "stu-2", "email": "stu2@example.com"}
STUDENT_B = {"id": "stu-b", "email": "stub@example.com"}
OUTSIDER = {"id": "outsider", "email": "out@example.com"}
ADMIN = {"id": "admin-1", "email": "admin@example.com"}


class _Base(unittest.TestCase):
    def setUp(self):
        import api_server
        import class_api
        self.api, self.ca = api_server, class_api
        self.db = FakeSupabase()
        self.patcher = patch.object(api_server, "supabase", self.db)
        self.patcher.start()
        self.env = patch.dict(os.environ, {"CLASS_ADMIN_EMAILS": "Admin@Example.com"})
        self.env.start()
        for lim in (api_server.limiter, class_api.limiter):
            try:
                lim.reset()
            except Exception:
                pass
        self.user = None
        api_server.app.dependency_overrides[class_api.current_user] = lambda: self.user
        api_server.app.dependency_overrides[api_server.verify_jwt] = lambda: self.user["id"]
        from fastapi.testclient import TestClient
        self.client = TestClient(api_server.app)
        self._seed()

    def tearDown(self):
        self.patcher.stop()
        self.env.stop()
        self.api.app.dependency_overrides.clear()

    def _seed(self):
        t = self.db.tables
        t["classes"] = [
            {"id": 1, "name": "Class A", "join_code": "AAAA2222", "created_by": "admin-1",
             "created_at": _ago(days=30), "archived_at": None},
            {"id": 2, "name": "Class B", "join_code": "BBBB3333", "created_by": "admin-1",
             "created_at": _ago(days=30), "archived_at": None},
            {"id": 3, "name": "Old class", "join_code": "OLD44444", "created_by": "admin-1",
             "created_at": _ago(days=300), "archived_at": _ago(days=100)},
        ]
        t["class_members"] = [
            {"class_id": 1, "user_id": "teacher-a", "role": "teacher", "email": TEACHER["email"],
             "joined_at": _ago(days=30), "consent_at": None, "left_at": None},
            {"class_id": 2, "user_id": "teacher-b", "role": "teacher", "email": TEACHER_B["email"],
             "joined_at": _ago(days=30), "consent_at": None, "left_at": None},
            {"class_id": 1, "user_id": "stu-1", "role": "student", "email": STUDENT["email"],
             "joined_at": _ago(days=10), "consent_at": _ago(days=10), "left_at": None},
            {"class_id": 1, "user_id": "stu-2", "role": "student", "email": STUDENT_2["email"],
             "joined_at": _ago(days=10), "consent_at": _ago(days=10), "left_at": _ago(days=5)},
            {"class_id": 2, "user_id": "stu-b", "role": "student", "email": STUDENT_B["email"],
             "joined_at": _ago(days=10), "consent_at": _ago(days=10), "left_at": None},
        ]
        t["user_profiles"] = [{"id": "stu-1", "display_name": "Student One"}]
        step_state = {"version": 2, "steps": {"mesh": {"iteration": 2}},
                      "history": [{"step": "mesh", "iteration": 1, "action": "generated"},
                                  {"step": "mesh", "iteration": 2, "action": "revise", "comment": "refine"}],
                      "case_dir": "/srv/runs/11", "assigned_worker_id": "w1",
                      "pending_action": None}
        t["simulations"] = [
            self._job(11, "stu-1", 1, _ago(days=2), pipeline_mode="controlled", pipeline_stage="mesh_review",
                      status="checkpoint", pipeline_state=step_state,
                      llm_config={"model_provider": "openai", "model_version": "gpt-x", "api_key": "sk-secret"}),
            self._job(12, "stu-1", 1, _ago(days=1), deleted_at=_ago(hours=1)),
            self._job(13, "stu-1", 1, _ago(days=20)),            # before joining: never shown
            self._job(14, "outsider", 1, _ago(days=1)),          # class_id set but not a member
            self._job(15, "stu-2", 1, _ago(days=7)),             # while a member (left later)
            self._job(16, "stu-2", 1, _ago(days=2)),             # after leaving
            self._job(21, "stu-b", 2, _ago(days=1)),             # other class
            self._job(31, "stu-1", None, _ago(days=1)),          # personal task
        ]

    @staticmethod
    def _job(job_id, owner, class_id, created_at, **over):
        job = {"id": job_id, "user_id": owner, "class_id": class_id, "prompt": f"prompt {job_id}",
               "status": "completed", "created_at": created_at, "deleted_at": None,
               "pipeline_mode": "auto", "pipeline_stage": None, "pipeline_state": None,
               "result_data": {"storage_base_path": f"public/{owner}/{job_id}",
                               "file_tree": {"files": [{"path": "system/controlDict", "size": 10}]},
                               "workflow_report": "report.html"},
               "user_rating": None, "user_comment": None, "stage_ratings": None,
               "timeout_minutes": 60, "llm_config": None}
        job.update(over)
        return job

    def as_(self, user):
        self.user = user
        return self.client

    def members(self, class_id=None, user_id=None):
        return [m for m in self.db.tables["class_members"]
                if (class_id is None or m["class_id"] == class_id) and (user_id is None or m["user_id"] == user_id)]


# ---------------------------------------------------------------- access control

class TestTeacherAccess(_Base):
    TEACHER_URLS = ["/api/v1/classes/1/jobs", "/api/v1/classes/1/members", "/api/v1/classes/1/jobs/11",
                    "/api/v1/classes/1/jobs/11/files",
                    "/api/v1/classes/1/jobs/11/file-url?path=public/stu-1/11/system/controlDict"]

    def test_non_members_and_students_cannot_read_the_class(self):
        for user in (OUTSIDER, STUDENT, STUDENT_B, TEACHER_B, ADMIN):
            for url in self.TEACHER_URLS:
                r = self.as_(user).get(url)
                self.assertEqual(r.status_code, 403, f"{user['id']} {url}: {r.text}")
        self.assertEqual(self.db.signed, [])

    def test_unknown_class_looks_the_same_as_forbidden(self):
        self.assertEqual(self.as_(TEACHER).get("/api/v1/classes/999/jobs").status_code, 403)

    def test_teacher_sees_only_their_class_jobs(self):
        r = self.as_(TEACHER).get("/api/v1/classes/1/jobs")
        self.assertEqual(r.status_code, 200, r.text)
        jobs = r.json()["jobs"]
        self.assertEqual([j["id"] for j in jobs], [12, 11, 15])  # newest first
        by_id = {j["id"]: j for j in jobs}
        self.assertTrue(by_id[12]["deleted_by_student"])
        self.assertEqual(by_id[11]["student"], {"user_id": "stu-1", "email": "stu1@example.com",
                                                "display_name": "Student One", "left": False})
        self.assertTrue(by_id[15]["student"]["left"])
        self.assertTrue(by_id[11]["step_mode"])
        self.assertEqual(by_id[11]["model"], {"provider": "openai", "version": "gpt-x"})
        self.assertNotIn("sk-secret", r.text)

        r = self.as_(TEACHER_B).get("/api/v1/classes/2/jobs")
        self.assertEqual([j["id"] for j in r.json()["jobs"]], [21])

    def test_teacher_cannot_open_jobs_outside_the_class(self):
        c = self.as_(TEACHER)
        for job_id in (21, 31, 13, 14, 16, 999):
            for suffix in ("", "/files", f"/file-url?path=public/stu-1/{job_id}/x"):
                r = c.get(f"/api/v1/classes/1/jobs/{job_id}{suffix}")
                self.assertEqual(r.status_code, 404, f"{job_id}{suffix}: {r.text}")
        # a teacher of class A asking through class B's id is not a teacher there
        self.assertEqual(c.get("/api/v1/classes/2/jobs/21").status_code, 403)
        self.assertEqual(self.db.signed, [])

    def test_job_detail_has_history_and_no_secrets(self):
        r = self.as_(TEACHER).get("/api/v1/classes/1/jobs/11")
        self.assertEqual(r.status_code, 200, r.text)
        d = r.json()
        self.assertEqual(d["prompt"], "prompt 11")
        self.assertEqual(d["pipeline_stage"], "mesh_review")
        self.assertEqual([h["action"] for h in d["pipeline_state"]["history"]], ["generated", "revise"])
        for k in ("case_dir", "assigned_worker_id", "pending_action"):
            self.assertNotIn(k, d["pipeline_state"])
        self.assertEqual(d["result_data"]["storage_base_path"], "public/stu-1/11")
        self.assertNotIn("llm_config", d)
        self.assertNotIn("sk-secret", r.text)

    def test_members_roster(self):
        r = self.as_(TEACHER).get("/api/v1/classes/1/members")
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["class"]["join_code"], "AAAA2222")
        self.assertEqual([m["user_id"] for m in body["members"]], ["teacher-a", "stu-1", "stu-2"])

    def test_files_tree(self):
        r = self.as_(TEACHER).get("/api/v1/classes/1/jobs/11/files")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["storage_base_path"], "public/stu-1/11")
        self.assertEqual(r.json()["file_tree"]["files"][0]["path"], "system/controlDict")


class TestFilePaths(_Base):
    def _get(self, path, job_id=11):
        return self.as_(TEACHER).get(f"/api/v1/classes/1/jobs/{job_id}/file-url", params={"path": path})

    def test_valid_paths_are_signed(self):
        for path in ("public/stu-1/11/system/controlDict", "public/stu-1/11/result.zip",
                     "public/stu-1/11/step/mesh/2/mesh_overview.png", "public/stu-1/11/report.html"):
            r = self._get(path)
            self.assertEqual(r.status_code, 200, f"{path}: {r.text}")
            self.assertEqual(r.json()["url"], f"https://storage.test/sign/{path}?token=t")
        self.assertEqual([p for p, _ in self.db.signed][-1], "public/stu-1/11/report.html")
        self.assertTrue(all(s == self.ca.SIGNED_URL_SECONDS for _, s in self.db.signed))

    def test_traversal_and_foreign_paths_are_refused(self):
        bad = {
            "public/stu-1/11/../12/system/controlDict": 400,
            "public/stu-1/11/./x": 400,
            "public/stu-1/11//x": 400,
            "/public/stu-1/11/x": 400,
            "public/stu-1/11/%2e%2e/12/x": 400,
            "public\\stu-1\\11\\x": 400,
            "public/stu-1/11/x\x00": 400,
            "public/stu-1/11": 403,                    # the folder itself
            "public/stu-1/11/": 400,
            "public/stu-1/12/system/controlDict": 403,  # another job of the same student
            "public/stu-1/31/system/controlDict": 403,  # the student's personal task
            "public/stu-b/21/system/controlDict": 403,  # another class
            "public/stu-1/110/x": 403,
            "mesh_uploads/stu-1/a.msh": 403,
            "": 400,
            "x" * 2000: 422,
        }
        for path, code in bad.items():
            r = self._get(path)
            self.assertEqual(r.status_code, code, f"{path[:60]!r}: {r.text}")
        self.assertEqual(self.db.signed, [])

    def test_path_check_helper(self):
        ok = self.ca.job_storage_path("public/u/5/a/b.txt", "u", 5)
        self.assertEqual(ok, "public/u/5/a/b.txt")


# ---------------------------------------------------------------- join / leave / me

class TestJoin(_Base):
    def _join(self, user, code, consent=True):
        return self.as_(user).post("/api/v1/classes/join", json={"code": code, "consent": consent})

    def test_join_requires_consent(self):
        for body in ({"code": "BBBB3333"}, {"code": "BBBB3333", "consent": False}):
            r = self.as_(OUTSIDER).post("/api/v1/classes/join", json=body)
            self.assertEqual(r.status_code, 400, r.text)
        self.assertEqual(self.members(user_id="outsider"), [])

    def test_join_requires_a_valid_live_code(self):
        for code, status in (("NOPE7777", 404), ("OLD44444", 404), ("a!", 400), ("", 400), ("x" * 40, 400)):
            r = self._join(OUTSIDER, code)
            self.assertEqual(r.status_code, status, f"{code}: {r.text}")
        self.assertEqual(self.members(user_id="outsider"), [])

    def test_join_records_consent_and_email(self):
        r = self._join(OUTSIDER, " bbbb-3333 ")  # case, spaces and dashes are forgiven
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["status"], "joined")
        (m,) = self.members(user_id="outsider")
        self.assertEqual((m["class_id"], m["role"], m["email"]), (2, "student", "out@example.com"))
        self.assertIsNotNone(m["consent_at"])
        self.assertIsNone(m["left_at"])
        again = self._join(OUTSIDER, "BBBB3333")
        self.assertEqual(again.json()["status"], "already_member")
        self.assertEqual(len(self.members(user_id="outsider")), 1)

    def test_one_class_at_a_time_and_teachers_cannot_join_as_students(self):
        self.assertEqual(self._join(STUDENT, "BBBB3333").status_code, 409)
        self.assertEqual(self._join(TEACHER, "AAAA2222").status_code, 409)
        self.assertEqual(self.members(class_id=1, user_id="teacher-a")[0]["role"], "teacher")

    def test_join_is_rate_limited(self):
        codes = [self._join(OUTSIDER, f"WRONG{i:03d}").status_code for i in range(12)]
        self.assertEqual(codes[:10], [404] * 10)
        self.assertEqual(codes[10:], [429, 429])

    def test_leave_then_rejoin_starts_a_new_window(self):
        r = self.as_(STUDENT).post("/api/v1/classes/1/leave")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIsNotNone(self.members(1, "stu-1")[0]["left_at"])
        # tasks submitted before leaving stay visible to the teacher
        jobs = self.as_(TEACHER).get("/api/v1/classes/1/jobs").json()["jobs"]
        self.assertIn(11, [j["id"] for j in jobs])
        self.assertEqual(self.as_(STUDENT).post("/api/v1/classes/1/leave").status_code, 404)
        self.assertEqual(self.as_(TEACHER).post("/api/v1/classes/1/leave").status_code, 404)
        r = self._join(STUDENT, "AAAA2222")
        self.assertEqual(r.json()["status"], "joined")
        m = self.members(1, "stu-1")[0]
        self.assertIsNone(m["left_at"])
        self.assertGreater(m["joined_at"], _ago(minutes=1))

    def test_my_classes(self):
        empty = self.as_(OUTSIDER).get("/api/v1/classes/me").json()
        self.assertEqual(empty, {"is_admin": False, "classes": []})
        stu = self.as_(STUDENT).get("/api/v1/classes/me").json()["classes"]
        self.assertEqual([(c["class_id"], c["role"]) for c in stu], [(1, "student")])
        self.assertNotIn("join_code", stu[0])
        self.assertEqual(self.as_(STUDENT_2).get("/api/v1/classes/me").json()["classes"], [])  # left
        tea = self.as_(TEACHER).get("/api/v1/classes/me").json()["classes"]
        self.assertEqual(tea[0]["join_code"], "AAAA2222")


class TestAdmin(_Base):
    def test_only_admins_create_classes_and_add_teachers(self):
        for user in (TEACHER, STUDENT, OUTSIDER):
            self.assertEqual(self.as_(user).post("/api/v1/classes", json={"name": "X"}).status_code, 403)
            self.assertEqual(self.as_(user).post("/api/v1/classes/1/teachers",
                                                 json={"email": "a@b.c"}).status_code, 403)

    def test_admin_creates_class_and_adds_teacher(self):
        c = self.as_(ADMIN)
        r = c.post("/api/v1/classes", json={"name": "  New class  "})
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["name"], "New class")
        self.assertRegex(body["join_code"], r"^[A-HJ-NP-Z2-9]{8}$")
        self.assertEqual(c.post("/api/v1/classes", json={"name": " "}).status_code, 400)

        self.db.auth_users = [(f"u{i}", f"user{i}@example.com") for i in range(450)] + \
                             [("prof-9", "Prof@Example.com")]
        r = c.post(f"/api/v1/classes/{body['class_id']}/teachers", json={"email": "prof@example.com"})
        self.assertEqual(r.status_code, 200, r.text)
        (m,) = self.members(class_id=body["class_id"])
        self.assertEqual((m["user_id"], m["role"]), ("prof-9", "teacher"))
        r = c.post(f"/api/v1/classes/{body['class_id']}/teachers", json={"email": "nobody@example.com"})
        self.assertEqual(r.status_code, 404)
        self.assertEqual(c.post("/api/v1/classes/999/teachers", json={"email": "prof@example.com"}).status_code, 404)

        me = c.get("/api/v1/classes/me").json()
        self.assertTrue(me["is_admin"])
        self.assertIn(body["class_id"], [x["class_id"] for x in me["all_classes"]])


# ---------------------------------------------------------------- attaching new jobs

class TestAttachJobs(_Base):
    def _create(self, user, **extra):
        with patch.object(self.api, "_count_today_billable",
                          return_value={"billable": 0, "total": 0, "refunded": 0}), \
                patch.object(self.api, "_get_user_storage_bytes", return_value=0):
            r = self.as_(user).post("/api/v1/simulations", json={"prompt": "cavity", **extra})
        self.assertEqual(r.status_code, 200, r.text)
        return self.db.tables["simulations"][-1]

    def test_student_job_gets_the_class(self):
        row = self._create(STUDENT)
        self.assertEqual(row["class_id"], 1)
        jobs = self.as_(TEACHER).get("/api/v1/classes/1/jobs").json()["jobs"]
        self.assertEqual(jobs[0]["id"], row["id"])

    def test_personal_task_is_not_attached(self):
        row = self._create(STUDENT, personal_task=True)
        self.assertNotIn("class_id", row)
        self.assertEqual(self._create(STUDENT, personal_task=False)["class_id"], 1)

    def test_only_current_students_of_live_classes(self):
        self.assertNotIn("class_id", self._create(OUTSIDER))
        self.assertNotIn("class_id", self._create(STUDENT_2))   # left the class
        self.assertNotIn("class_id", self._create(TEACHER))     # teachers' own tasks stay theirs
        self.db.tables["classes"][1]["archived_at"] = _ago(minutes=1)
        self.assertNotIn("class_id", self._create(STUDENT_B))   # class archived

    def test_class_lookup_failure_never_blocks_a_job(self):
        self.db.fail_tables = {"class_members"}
        row = self._create(STUDENT)
        self.assertNotIn("class_id", row)

    def test_helper_picks_latest_live_membership(self):
        self.db.tables["class_members"].append(
            {"class_id": 3, "user_id": "stu-1", "role": "student", "email": "x", "joined_at": _ago(days=1),
             "consent_at": _ago(days=1), "left_at": None})  # newer, but archived
        self.assertEqual(self.ca.class_for_new_job("stu-1"), 1)
        self.assertIsNone(self.ca.class_for_new_job("stu-1", personal=True))
        self.db.tables["class_members"][2]["consent_at"] = None  # no consent recorded -> never attach
        self.assertIsNone(self.ca.class_for_new_job("stu-1"))


if __name__ == "__main__":
    unittest.main()
