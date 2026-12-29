import io
import os
import tempfile

_tmp = tempfile.mkdtemp()
os.environ.update({"DATABASE_URL": f"sqlite:///{_tmp}/elearn_essay.db", "UPLOAD_DIR": f"{_tmp}/uploads", "APP_ENV": "test"})

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.db import seed  # noqa: E402
from app.main import app  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
API = "/api/v1/elearning"


@pytest.fixture(scope="module")
def client():
    seed.run()
    with TestClient(app) as c:
        yield c


def login(client, email):
    res = client.post("/api/v1/auth/login", json={"email": email, "password": "password123"})
    assert res.status_code == 200, res.text
    return {"Authorization": f"Bearer {res.json()['access_token']}"}


@pytest.fixture(scope="module")
def course(client):
    """A mechanic course: one assessment, one essay question with a PNG attached, all of it graded by the essay."""
    admin = login(client, "admin@mining.co.id")
    dept = next(d["id"] for d in client.get(f"{API}/departments", headers=admin).json()["items"] if d["code"] == "MEKANIK")
    c = client.post(f"{API}/courses", headers=admin, json={
        "title": "Uji Essay Penilaian", "department_id": dept, "require_materials": False,
        "pass_score": 70, "weight_pre": 0, "weight_post": 0, "weight_assessment": 100,
    }).json()
    a = client.post(f"{API}/courses/{c['id']}/assessments", headers=admin,
                    json={"kind": "assessment", "title": "Esai Hidrolik", "max_attempts": 0}).json()
    cq = client.post(f"{API}/assessments/{a['id']}/questions", headers=admin,
                     json={"text": "Jelaskan langkah aman saat tekanan sistem tidak normal.", "qtype": "essay", "points": 10})
    assert cq.status_code == 201, cq.text
    q = next(x for x in cq.json()["questions"] if x["qtype"] == "essay")
    assert client.post(f"{API}/courses/{c['id']}/publish?publish=true", headers=admin).status_code == 200
    return {"id": c["id"], "assessment": a["id"], "question": q["id"]}


def test_essay_question_rejects_options_and_choice_needs_two(client, course):
    admin = login(client, "admin@mining.co.id")
    a = course["assessment"]
    bad = client.post(f"{API}/assessments/{a}/questions", headers=admin, json={
        "text": "Essay dengan pilihan jawaban", "qtype": "essay", "points": 1, "options": [{"text": "A", "is_correct": True}, {"text": "B", "is_correct": False}]})
    assert bad.status_code == 400
    one_opt = client.post(f"{API}/assessments/{a}/questions", headers=admin, json={
        "text": "Pilihan ganda kurang opsi", "qtype": "single", "points": 1, "options": [{"text": "A", "is_correct": True}]})
    assert one_opt.status_code == 400


def test_essay_waits_for_assessor_then_counts_toward_result(client, course):
    mech = login(client, "mechanic@mining.co.id")
    att = client.post(f"{API}/assessments/{course['assessment']}/attempts", headers=mech).json()
    qid = att["questions"][0]["id"]
    assert att["questions"][0]["qtype"] == "essay" and att["questions"][0]["options"] == []

    res = client.post(f"{API}/attempts/{att['attempt_id']}/submit", headers=mech,
                      json={"answers": {}, "essays": {qid: "Hentikan mesin, cek level oli, laporkan ke supervisor."}}).json()
    assert res["pending_review"] is True and res["score_percent"] is None and res["passed"] is False
    enr = client.get(f"{API}/my/enrollments", headers=mech).json()["items"]
    mine = next(e for e in enr if e["course_id"] == course["id"])
    assert mine["status"] == "IN_PROGRESS"  # not graded yet, so the course is not finished

    assessor = login(client, "assessor@mining.co.id")
    queue = client.get(f"{API}/assessor/queue", headers=assessor).json()["items"]
    item = next(i for i in queue if i["course_title"] == "Uji Essay Penilaian")
    assert item["learner_name"] == "Mechanic Learner" and "Hentikan mesin" in item["essay_text"]

    # Learners cannot grade, and the maximum points are enforced
    assert client.post(f"{API}/answers/{item['answer_id']}/grade", headers=mech, json={"points": 5}).status_code == 403
    assert client.post(f"{API}/answers/{item['answer_id']}/grade", headers=assessor, json={"points": 11}).status_code == 400

    graded = client.post(f"{API}/answers/{item['answer_id']}/grade", headers=assessor,
                         json={"points": 8, "feedback": "Langkah sudah benar."})
    assert graded.status_code == 200, graded.text
    assert graded.json()["attempt_review_status"] == "COMPLETE" and graded.json()["score_percent"] == 80.0
    assert client.post(f"{API}/answers/{item['answer_id']}/grade", headers=assessor, json={"points": 9}).status_code == 409

    enr = client.get(f"{API}/my/enrollments", headers=mech).json()["items"]
    mine = next(e for e in enr if e["course_id"] == course["id"])
    assert mine["status"] == "PASSED" and mine["passed"] is True


def test_learner_outside_the_division_cannot_open_the_course(client, course):
    op = login(client, "employee@mining.co.id")  # OPS learner cannot see the mechanic course
    assert client.post(f"{API}/assessments/{course['assessment']}/attempts", headers=op).status_code == 404


def test_only_assessors_see_the_queue(client):
    hse = login(client, "hse.admin@mining.co.id")
    assert client.get(f"{API}/assessor/queue", headers=hse).status_code == 403
    mech = login(client, "mechanic@mining.co.id")
    assert client.get(f"{API}/assessor/queue", headers=mech).status_code == 403


def test_question_media_is_validated_and_streamed(client, course):
    admin = login(client, "admin@mining.co.id")
    bad = client.post(f"{API}/questions/{course['question']}/media", headers=admin,
                      data={"kind": "image"}, files={"file": ("x.png", b"not really a png", "image/png")})
    assert bad.status_code == 400

    ok = client.post(f"{API}/questions/{course['question']}/media", headers=admin,
                     data={"kind": "image"}, files={"file": ("diagram.png", io.BytesIO(PNG), "image/png")})
    assert ok.status_code == 201, ok.text
    media = ok.json()["media"]
    assert media["kind"] == "image" and media["url"].endswith("/media")

    mech = login(client, "mechanic@mining.co.id")
    att = client.post(f"{API}/assessments/{course['assessment']}/attempts", headers=mech).json()
    shown = next(q for q in att["questions"] if q["id"] == course["question"])["media"]
    assert shown["url"].endswith(f"/questions/{course['question']}/media")
    res = client.get(f"{API}/questions/{course['question']}/media", headers={**mech, "Range": "bytes=0-7"})
    assert res.status_code == 206 and res.content == PNG[:8]

    removed = client.delete(f"{API}/questions/{course['question']}/media", headers=admin)
    assert removed.status_code == 200 and removed.json()["media"] is None
