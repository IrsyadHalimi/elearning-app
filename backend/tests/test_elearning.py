import os
import tempfile

_tmp = tempfile.mkdtemp()
os.environ.update({"DATABASE_URL": f"sqlite:///{_tmp}/elearn.db", "UPLOAD_DIR": f"{_tmp}/uploads", "APP_ENV": "test"})

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.db import seed  # noqa: E402
from app.main import app  # noqa: E402

MECHANIC_COURSE = "Dasar Sistem Hidrolik Alat Berat"
HSE_COURSE = "Induksi K3 Dasar Tambang"
GENERAL_COURSE = "Pengenalan Platform & Cara Belajar"


@pytest.fixture(scope="module")
def client():
    seed.run()
    with TestClient(app) as c:
        yield c


def login(client, email):
    res = client.post("/api/v1/auth/login", json={"email": email, "password": "password123"})
    assert res.status_code == 200, res.text
    return {"Authorization": f"Bearer {res.json()['access_token']}"}


def course_by_title(client, headers, title):
    items = client.get("/api/v1/elearning/courses?view=manage", headers=headers).json()["items"]
    return next(c for c in items if c["title"] == title)


def test_learners_only_see_their_division_and_open_courses(client):
    mech = login(client, "mechanic@mining.co.id")
    titles = {c["title"] for c in client.get("/api/v1/elearning/courses", headers=mech).json()["items"]}
    assert MECHANIC_COURSE in titles and GENERAL_COURSE in titles
    assert HSE_COURSE not in titles

    operator = login(client, "employee@mining.co.id")
    titles = {c["title"] for c in client.get("/api/v1/elearning/courses", headers=operator).json()["items"]}
    assert titles == {GENERAL_COURSE}


def test_department_admin_is_limited_to_own_department(client):
    mek_admin = login(client, "mekanik.admin@mining.co.id")
    depts = {d["code"]: d["id"] for d in client.get("/api/v1/elearning/departments", headers=mek_admin).json()["items"]}

    forbidden = client.post(
        "/api/v1/elearning/courses", headers=mek_admin,
        json={"title": "Kursus HSE milik orang lain", "department_id": depts["HSE"]},
    )
    assert forbidden.status_code == 403

    allowed = client.post(
        "/api/v1/elearning/courses", headers=mek_admin,
        json={"title": "Kursus Mekanik Baru", "department_id": depts["MEKANIK"]},
    )
    assert allowed.status_code == 201
    assert allowed.json()["status"] == "DRAFT"


def test_full_course_flow_with_weighted_grading(client):
    admin = login(client, "admin@mining.co.id")
    mech = login(client, "mechanic@mining.co.id")
    course = course_by_title(client, admin, MECHANIC_COURSE)
    detail = client.get(f"/api/v1/elearning/courses/{course['id']}", headers=admin).json()
    materials = detail["materials"]
    assessments = {a["kind"]: a for a in detail["assessments"]}

    enrolled = client.post(f"/api/v1/elearning/courses/{course['id']}/enroll", headers=mech)
    assert enrolled.status_code == 200
    enrollment_id = enrolled.json()["enrollment_id"]

    # Sequential layout: the second material cannot be completed before the first
    assert client.post(f"/api/v1/elearning/materials/{materials[1]['id']}/complete", headers=mech).status_code == 403
    # Post-test stays locked until the required materials are done
    assert client.post(f"/api/v1/elearning/assessments/{assessments['post_test']['id']}/attempts", headers=mech).status_code == 403

    for m in materials:
        assert client.post(f"/api/v1/elearning/materials/{m['id']}/complete", headers=mech).status_code == 200

    full = client.get(f"/api/v1/elearning/courses/{course['id']}", headers=admin).json()
    questions = {a["kind"]: a["questions"] for a in full["assessments"]}

    # Admin view shows which options are correct; build the correct answers from it
    def correct_answers(kind):
        return {q["id"]: [o["id"] for o in q["options"] if o["is_correct"]] for q in questions[kind]}

    def start_and_submit(kind, answers):
        attempt = client.post(f"/api/v1/elearning/assessments/{assessments[kind]['id']}/attempts", headers=mech)
        assert attempt.status_code == 200, attempt.text
        body = attempt.json()
        assert all("is_correct" not in o for q in body["questions"] for o in q["options"])  # learners never see answers
        return client.post(f"/api/v1/elearning/attempts/{body['attempt_id']}/submit", headers=mech, json={"answers": answers(body)})

    # Pre-test: all correct, but its weight is 0, so it does not change the final grade
    pre = start_and_submit("pre_test", lambda b: correct_answers("pre_test"))
    assert pre.status_code == 200 and pre.json()["score_percent"] == 100
    assert pre.json()["enrollment"]["status"] == "IN_PROGRESS"

    # Post-test: first attempt left blank, second attempt correct
    blank = start_and_submit("post_test", lambda b: {})
    assert blank.json()["score_percent"] == 0 and blank.json()["passed"] is False
    good = start_and_submit("post_test", lambda b: correct_answers("post_test"))
    assert good.json()["score_percent"] == 100

    # Final assessment (60%): correct answers, with the 15-minute limit still open
    final = start_and_submit("assessment", lambda b: correct_answers("assessment"))
    assert final.status_code == 200 and final.json()["timed_out"] is False

    result = client.get(f"/api/v1/elearning/enrollments/{enrollment_id}", headers=mech).json()
    # post 100 * 40 + assessment 100 * 60, over the weight total 100
    assert result["final_percent"] == 100.0
    assert result["status"] == "PASSED" and result["passed"] is True and result["complete"] is True

    report = client.get(f"/api/v1/elearning/courses/{course['id']}/report", headers=admin).json()
    row = next(r for r in report["rows"] if r["employee_code"] == "EMP-0005")
    assert row["status"] == "PASSED" and row["post_test"] == 100 and row["pre_test"] == 100
    assert row["improvement"] == 0


def test_attempt_limit_and_submit_once(client):
    admin = login(client, "admin@mining.co.id")
    mech = login(client, "mechanic@mining.co.id")
    course = course_by_title(client, admin, MECHANIC_COURSE)
    detail = client.get(f"/api/v1/elearning/courses/{course['id']}", headers=admin).json()
    pre = next(a for a in detail["assessments"] if a["kind"] == "pre_test")

    # Pre-test allows a single attempt, which is already used by the previous test
    assert client.post(f"/api/v1/elearning/assessments/{pre['id']}/attempts", headers=mech).status_code == 409


def test_material_upload_checks_file_content_and_can_be_removed(client):
    admin = login(client, "admin@mining.co.id")
    course = course_by_title(client, admin, HSE_COURSE)
    url = f"/api/v1/elearning/courses/{course['id']}/materials"

    fake = client.post(url, headers=admin, data={"kind": "pdf", "title": "Panduan"},
                       files={"file": ("panduan.pdf", b"not really a pdf", "application/pdf")})
    assert fake.status_code == 400

    wrong_ext = client.post(url, headers=admin, data={"kind": "pdf", "title": "Panduan"},
                            files={"file": ("panduan.exe", b"%PDF-1.4 x", "application/octet-stream")})
    assert wrong_ext.status_code == 400

    ok = client.post(url, headers=admin, data={"kind": "pdf", "title": "Panduan"},
                     files={"file": ("panduan.pdf", b"%PDF-1.4 demo", "application/pdf")})
    assert ok.status_code == 201, ok.text
    material = ok.json()

    mech = login(client, "mechanic@mining.co.id")
    served = client.get("/api/v1" + material["url"], headers=mech)
    assert served.status_code == 404  # the HSE course is hidden from mechanics
    served = client.get("/api/v1" + material["url"], headers=admin)
    assert served.status_code == 200 and served.headers["content-type"].startswith("application/pdf")

    assert client.delete(f"/api/v1/elearning/materials/{material['id']}", headers=admin).status_code == 200
    assert client.get("/api/v1" + material["url"], headers=admin).status_code == 404


def test_question_rules_are_enforced(client):
    admin = login(client, "admin@mining.co.id")
    course = course_by_title(client, admin, MECHANIC_COURSE)
    detail = client.get(f"/api/v1/elearning/courses/{course['id']}", headers=admin).json()
    quiz = next(a for a in detail["assessments"] if a["kind"] == "assessment")

    two_correct = client.post(
        f"/api/v1/elearning/assessments/{quiz['id']}/questions", headers=admin,
        json={"text": "Pilih satu jawaban", "qtype": "single",
              "options": [{"text": "A", "is_correct": True}, {"text": "B", "is_correct": True}]},
    )
    assert two_correct.status_code == 400
