"""E-Learning: courses per department, materials, pre/post tests, assessments and grading.

Access model
- elearning:learn          take courses that are published for their division (or for all divisions)
- elearning:author         department admin: create and edit courses of their own department only
- elearning:manage_all     create and edit courses of any department (e-learning administrator)
- * (system admin)         everything
"""

import json
import random
import re
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Literal, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile, status, Query
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload, selectinload

from app.api.deps import get_current_user, get_user_permissions
from sqlalchemy import func
from app.core.config import get_settings
from app.db.session import get_db
from app.models import (
    Assessment,
    Attempt,
    AttemptAnswer,
    Course,
    CourseMaterial,
    Department,
    Enrollment,
    MaterialProgress,
    Question,
    QuestionOption,
    User,
)

settings = get_settings()
router = APIRouter()

BACKEND_DIR = Path(__file__).resolve().parents[4]
UPLOAD_ROOT = Path(settings.UPLOAD_DIR) if Path(settings.UPLOAD_DIR).is_absolute() else BACKEND_DIR / settings.UPLOAD_DIR
UPLOAD_ROOT = UPLOAD_ROOT.resolve()

DRAFT, PUBLISHED, ARCHIVED = "DRAFT", "PUBLISHED", "ARCHIVED"
IN_PROGRESS, PASSED, FAILED = "IN_PROGRESS", "PASSED", "FAILED"
SEQUENTIAL = "sequential"
ASSESSMENT_KINDS = ("pre_test", "post_test", "assessment")
MATERIAL_KINDS = ("text", "image", "video", "pdf", "link")
FILE_KINDS = {
    "image": {".png", ".jpg", ".jpeg", ".webp"},
    "video": {".mp4", ".webm"},
    "pdf": {".pdf"},
}
MIME = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp",
    ".mp4": "video/mp4", ".webm": "video/webm", ".pdf": "application/pdf",
}
GRACE = timedelta(seconds=30)
STREAM_CHUNK = 256 * 1024  # bytes sent per read; the file is never loaded whole


# ─── ACCESS ──────────────────────────────────────────────────────────────────

def _perms(db: Session, user: User) -> set:
    return get_user_permissions(db, user)


def _can_learn(perms: set) -> bool:
    return bool(perms & {"*", "elearning:learn", "elearning:author", "elearning:manage_all"})


def _can_author(db: Session, user: User, department_id: Optional[str]) -> bool:
    perms = _perms(db, user)
    if perms & {"*", "elearning:manage_all"}:
        return True
    return "elearning:author" in perms and department_id is not None and department_id == user.department_id


def _can_assess(perms: set, user: User, course: Course) -> bool:
    """Assessors grade essay answers of their own division; e-learning admins grade everywhere."""
    if perms & {"*", "elearning:manage_all"}:
        return True
    return "elearning:assess" in perms and (course.department_id is None or course.department_id == user.department_id)


def _can_view(db: Session, user: User, course: Course) -> bool:
    if _can_author(db, user, course.department_id):
        return True
    if course.status != PUBLISHED or not _can_learn(_perms(db, user)):
        return False
    return course.department_id is None or course.department_id == user.department_id


def _require_view(db: Session, user: User, course: Course) -> None:
    if not _can_view(db, user, course):
        raise HTTPException(status_code=404, detail="Course not found.")


def _require_author(db: Session, user: User, department_id: Optional[str]) -> None:
    if not _can_author(db, user, department_id):
        raise HTTPException(status_code=403, detail="You can only manage courses of your own department.")


def _load_course(db: Session, course_id: str) -> Course:
    course = (
        db.query(Course)
        .options(
            joinedload(Course.department),
            selectinload(Course.materials),
            selectinload(Course.assessments).selectinload(Assessment.questions).selectinload(Question.options),
        )
        .filter(Course.id == course_id)
        .first()
    )
    if not course:
        raise HTTPException(status_code=404, detail="Course not found.")
    return course


def _load_assessment(db: Session, assessment_id: str) -> Assessment:
    a = (
        db.query(Assessment)
        .options(selectinload(Assessment.questions).selectinload(Question.options))
        .filter(Assessment.id == assessment_id)
        .first()
    )
    if not a:
        raise HTTPException(status_code=404, detail="Assessment not found.")
    return a


def _load_enrollment(db: Session, enrollment_id: str) -> Enrollment:
    return (
        db.query(Enrollment)
        .populate_existing()
        .options(
            selectinload(Enrollment.progress),
            selectinload(Enrollment.attempts),
            joinedload(Enrollment.course).selectinload(Course.materials),
            joinedload(Enrollment.course)
            .selectinload(Course.assessments)
            .selectinload(Assessment.questions)
            .selectinload(Question.options),
        )
        .filter(Enrollment.id == enrollment_id)
        .one()
    )


def _get_or_create_enrollment(db: Session, course: Course, user: User) -> Enrollment:
    find = lambda: db.query(Enrollment).filter(Enrollment.course_id == course.id, Enrollment.user_id == user.id).first()
    enr = find()
    if enr:
        return enr
    try:
        # A savepoint keeps a concurrent duplicate (two tabs, React StrictMode) from failing the request
        with db.begin_nested():
            enr = Enrollment(course_id=course.id, user_id=user.id, status=IN_PROGRESS, started_at=_now())
            db.add(enr)
            db.flush()
    except IntegrityError:
        enr = find()
    return enr


# ─── GRADING ─────────────────────────────────────────────────────────────────

def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: datetime) -> datetime:
    """SQLite drops the timezone on read; PostgreSQL keeps it. Treat naive values as UTC."""
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _evaluate(course: Course, enr: Enrollment) -> dict:
    """Turns a learner's progress into a result. Weights and pass score come from the course."""
    done = {p.material_id for p in enr.progress}
    materials_done = all(m.id in done for m in course.materials if m.required)

    best: Dict[str, float] = {}
    for t in enr.attempts:
        if t.submitted_at is not None and t.review_status != "PENDING":
            best[t.assessment_id] = max(best.get(t.assessment_id, 0.0), t.score_percent or 0.0)

    missing: List[str] = []
    if course.require_materials and not materials_done:
        missing.append("materials")

    weights = {"pre_test": course.weight_pre, "post_test": course.weight_post, "assessment": course.weight_assessment}
    components: Dict[str, Optional[float]] = {}
    for kind in ASSESSMENT_KINDS:
        items = [a for a in course.assessments if a.kind == kind]
        if not items:
            continue
        attempted = [best[a.id] for a in items if a.id in best]
        components[kind] = round(sum(attempted) / len(attempted), 1) if attempted else None
        # Every assessment of a weighted kind must be attempted before the course can be finished
        if weights[kind] > 0 and len(attempted) < len(items):
            missing.append(kind)

    weighted = [(components[k], weights[k]) for k in ASSESSMENT_KINDS if weights[k] > 0 and components.get(k) is not None]
    total_w = sum(w for _, w in weighted)
    final = round(sum(v * w for v, w in weighted) / total_w, 1) if total_w else None

    complete = not missing
    if total_w:
        passed = complete and final is not None and final >= course.pass_score
    else:
        passed = complete  # course without graded parts: finishing the materials is enough

    status_value = IN_PROGRESS if not complete else (PASSED if passed else FAILED)
    return {
        "status": status_value,
        "passed": passed,
        "complete": complete,
        "final_percent": final,
        "components": components,
        "missing": missing,
        "materials_done": materials_done,
    }


def _score_attempt(db: Session, t: Attempt, a: Assessment, course: Course) -> None:
    """Score = points earned over all answers (objective + graded essays) / total points."""
    total = sum(q.points for q in a.questions) or 1
    earned = db.query(func.coalesce(func.sum(AttemptAnswer.points_earned), 0.0)).filter(AttemptAnswer.attempt_id == t.id).scalar()
    t.score_percent = 0.0 if t.timed_out else round(float(earned) / total * 100, 1)
    pass_mark = a.pass_score if a.pass_score is not None else course.pass_score
    t.passed = t.score_percent >= pass_mark


def _apply_result(db: Session, enr: Enrollment, course: Course) -> None:
    res = _evaluate(course, enr)
    enr.status = res["status"]
    enr.passed = res["passed"]
    enr.final_percent = res["final_percent"]
    enr.completed_at = _now() if res["status"] != IN_PROGRESS else None


def _finish(db: Session, enrollment_id: str) -> Enrollment:
    db.flush()
    enr = _load_enrollment(db, enrollment_id)
    _apply_result(db, enr, enr.course)
    db.commit()
    return _load_enrollment(db, enrollment_id)


# ─── SERIALIZERS ─────────────────────────────────────────────────────────────

def _material_out(m: CourseMaterial) -> dict:
    return {
        "id": m.id,
        "position": m.position,
        "kind": m.kind,
        "title": m.title,
        "body": m.body if m.kind in ("text", "link") else None,
        "required": m.required,
        "file_name": m.file_name,
        "mime_type": m.mime_type,
        "size_bytes": m.size_bytes,
        "url": f"/elearning/materials/{m.id}/file" if m.file_path else None,
    }


def _question_out(q: Question, reveal: bool) -> dict:
    return {
        "id": q.id,
        "position": q.position,
        "text": q.text,
        "qtype": q.qtype,
        "points": q.points,
        "explanation": q.explanation if reveal else None,
        "media": (
            {"kind": q.media_kind, "name": q.media_name, "size_bytes": q.media_size, "url": f"/elearning/questions/{q.id}/media"}
            if q.media_path else None
        ),
        "options": [
            {"id": o.id, "position": o.position, "text": o.text, **({"is_correct": o.is_correct} if reveal else {})}
            for o in q.options
        ],
    }


def _assessment_out(a: Assessment, author: bool) -> dict:
    base = {
        "id": a.id,
        "position": a.position,
        "kind": a.kind,
        "title": a.title,
        "description": a.description,
        "time_limit_minutes": a.time_limit_minutes,
        "max_attempts": a.max_attempts,
        "shuffle_questions": a.shuffle_questions,
        "pass_score": a.pass_score,
        "question_count": len(a.questions),
    }
    if author:
        base["questions"] = [_question_out(q, reveal=True) for q in a.questions]
    return base


def _course_summary(c: Course) -> dict:
    return {
        "id": c.id,
        "title": c.title,
        "category": c.category,
        "department_id": c.department_id,
        "department_name": c.department.name if c.department else "All divisions",
        "status": c.status,
        "layout": c.layout,
        "pass_score": c.pass_score,
        "material_count": len(c.materials),
        "assessment_count": len(c.assessments),
    }


def _course_detail(c: Course, author: bool) -> dict:
    data = {
        **_course_summary(c),
        "description": c.description,
        "show_answers": c.show_answers,
        "weight_pre": c.weight_pre,
        "weight_post": c.weight_post,
        "weight_assessment": c.weight_assessment,
        "require_materials": c.require_materials,
        "materials": [_material_out(m) for m in c.materials],
        "assessments": [_assessment_out(a, author) for a in c.assessments],
    }
    return data


def _enrollment_out(enr: Enrollment) -> dict:
    course = enr.course
    ev = _evaluate(course, enr)
    done = {p.material_id for p in enr.progress}

    materials, prev_ok = [], True
    for m in course.materials:
        accessible = course.layout != SEQUENTIAL or prev_ok
        materials.append({**_material_out(m), "completed": m.id in done, "accessible": accessible})
        if m.required and m.id not in done:
            prev_ok = False

    assessments = []
    for a in course.assessments:
        mine = [t for t in enr.attempts if t.assessment_id == a.id]
        submitted = [t for t in mine if t.submitted_at is not None]
        open_attempt = next((t for t in mine if t.submitted_at is None), None)
        locked = a.kind == "post_test" and course.require_materials and not ev["materials_done"]
        has_room = a.max_attempts == 0 or len(submitted) < a.max_attempts
        assessments.append({
            **_assessment_out(a, author=False),
            "attempts_used": len(submitted),
            "best_percent": max((t.score_percent or 0) for t in submitted) if submitted else None,
            "open_attempt_id": open_attempt.id if open_attempt else None,
            "locked": locked,
            "can_start": not locked and (has_room or open_attempt is not None),
        })

    attempts = [
        {
            "id": t.id,
            "assessment_id": t.assessment_id,
            "attempt_no": t.attempt_no,
            "score_percent": t.score_percent,
            "passed": t.passed,
            "timed_out": t.timed_out,
            "submitted_at": t.submitted_at,
        }
        for t in enr.attempts
        if t.submitted_at is not None
    ]
    return {
        "enrollment_id": enr.id,
        "course": {"id": course.id, "title": course.title, "description": course.description,
                   "pass_score": course.pass_score, "layout": course.layout,
                   "weight_pre": course.weight_pre, "weight_post": course.weight_post,
                   "weight_assessment": course.weight_assessment},
        "status": enr.status,
        "passed": enr.passed,
        "final_percent": ev["final_percent"],
        "components": ev["components"],
        "missing": ev["missing"],
        "complete": ev["complete"],
        "completed_at": enr.completed_at,
        "materials": materials,
        "assessments": assessments,
        "attempts": attempts,
    }


# ─── ACCESS CHECKS & MEDIA HELPERS ───────────────────────────────────────────

class CoursePayload(BaseModel):
    title: str = Field(min_length=3, max_length=200)
    description: str = Field(default="", max_length=5000)
    category: str = Field(default="", max_length=80)
    department_id: Optional[str] = None  # None = open to all divisions
    layout: Literal["sequential", "free"] = "sequential"
    show_answers: Literal["never", "after_pass", "after_attempt"] = "after_pass"
    pass_score: int = Field(default=70, ge=0, le=100)
    weight_pre: int = Field(default=0, ge=0, le=100)
    weight_post: int = Field(default=40, ge=0, le=100)
    weight_assessment: int = Field(default=60, ge=0, le=100)
    require_materials: bool = True


class CoursePatch(CoursePayload):
    title: Optional[str] = Field(default=None, min_length=3, max_length=200)
    pass_score: Optional[int] = Field(default=None, ge=0, le=100)
    layout: Optional[Literal["sequential", "free"]] = None
    show_answers: Optional[Literal["never", "after_pass", "after_attempt"]] = None
    weight_pre: Optional[int] = Field(default=None, ge=0, le=100)
    weight_post: Optional[int] = Field(default=None, ge=0, le=100)
    weight_assessment: Optional[int] = Field(default=None, ge=0, le=100)
    require_materials: Optional[bool] = None


class MaterialPatch(BaseModel):
    title: Optional[str] = Field(default=None, min_length=1, max_length=200)
    body: Optional[str] = Field(default=None, max_length=20000)
    required: Optional[bool] = None
    position: Optional[int] = Field(default=None, ge=0)


class AssessmentPayload(BaseModel):
    kind: Literal["pre_test", "post_test", "assessment"]
    title: str = Field(min_length=3, max_length=200)
    description: str = Field(default="", max_length=5000)
    time_limit_minutes: Optional[int] = Field(default=None, ge=1, le=600)
    max_attempts: int = Field(default=3, ge=0, le=50)  # 0 = unlimited
    shuffle_questions: bool = False
    pass_score: Optional[int] = Field(default=None, ge=0, le=100)


class AssessmentPatch(BaseModel):
    title: Optional[str] = Field(default=None, min_length=3, max_length=200)
    description: Optional[str] = Field(default=None, max_length=5000)
    time_limit_minutes: Optional[int] = Field(default=None, ge=1, le=600)
    max_attempts: Optional[int] = Field(default=None, ge=0, le=50)
    shuffle_questions: Optional[bool] = None
    pass_score: Optional[int] = Field(default=None, ge=0, le=100)


class OptionIn(BaseModel):
    text: str = Field(min_length=1, max_length=1000)
    is_correct: bool = False


class QuestionPayload(BaseModel):
    text: str = Field(min_length=3, max_length=3000)
    qtype: Literal["single", "multiple", "true_false", "essay"] = "single"
    points: int = Field(default=1, ge=1, le=100)
    explanation: str = Field(default="", max_length=3000)
    options: List[OptionIn] = Field(default_factory=list, max_length=10)


class AttemptSubmit(BaseModel):
    answers: Dict[str, List[str]] = Field(default_factory=dict)  # question_id -> chosen option ids
    essays: Dict[str, str] = Field(default_factory=dict)  # question_id -> written answer


class GradePayload(BaseModel):
    points: float = Field(ge=0, le=100)
    feedback: str = Field(default="", max_length=3000)


def _validate_question(p: QuestionPayload) -> None:
    if p.qtype == "essay":
        if p.options:
            raise HTTPException(status_code=400, detail="Essay questions have no answer options.")
        return
    if len(p.options) < 2:
        raise HTTPException(status_code=400, detail="Choice questions need at least two options.")
    correct = sum(1 for o in p.options if o.is_correct)
    if correct == 0:
        raise HTTPException(status_code=400, detail="Mark at least one option as correct.")
    if p.qtype in ("single", "true_false") and correct != 1:
        raise HTTPException(status_code=400, detail="Single-answer questions need exactly one correct option.")
    if p.qtype == "true_false" and len(p.options) != 2:
        raise HTTPException(status_code=400, detail="True/false questions have exactly two options.")


def _replace_options(db: Session, q: Question, options: List[OptionIn]) -> None:
    db.query(QuestionOption).filter(QuestionOption.question_id == q.id).delete()
    for i, o in enumerate(options):
        db.add(QuestionOption(question_id=q.id, position=i, text=o.text.strip(), is_correct=o.is_correct))


def _next_position(items) -> int:
    return max((i.position for i in items), default=-1) + 1


def _signature_ok(ext: str, head: bytes) -> bool:
    if ext == ".png":
        return head.startswith(b"\x89PNG")
    if ext in (".jpg", ".jpeg"):
        return head.startswith(b"\xff\xd8\xff")
    if ext == ".webp":
        return head[:4] == b"RIFF" and head[8:12] == b"WEBP"
    if ext == ".pdf":
        return head.startswith(b"%PDF")
    if ext == ".mp4":
        return head[4:8] == b"ftyp"
    if ext == ".webm":
        return head.startswith(b"\x1a\x45\xdf\xa3")
    return False


async def _save_upload(course_id: str, kind: str, file: UploadFile) -> tuple:
    ext = Path(file.filename or "").suffix.lower()
    if ext not in FILE_KINDS[kind]:
        raise HTTPException(status_code=400, detail=f"Unsupported file for {kind}. Allowed: {', '.join(sorted(FILE_KINDS[kind]))}")
    rel = f"courses/{course_id}/{uuid.uuid4().hex}{ext}"
    dest = (UPLOAD_ROOT / rel).resolve()
    dest.parent.mkdir(parents=True, exist_ok=True)
    limit = settings.MAX_UPLOAD_SIZE_MB * 1024 * 1024
    size, head = 0, b""
    try:
        with dest.open("wb") as out:
            while chunk := await file.read(1024 * 1024):
                if not head:
                    head = chunk[:16]
                size += len(chunk)
                if size > limit:
                    raise HTTPException(status_code=413, detail=f"File is larger than {settings.MAX_UPLOAD_SIZE_MB} MB.")
                out.write(chunk)
        if size == 0 or not _signature_ok(ext, head):
            raise HTTPException(status_code=400, detail="The file content does not match its extension.")
    except Exception:
        dest.unlink(missing_ok=True)
        raise
    return rel, Path(file.filename).name, MIME[ext], size


def _delete_stored_file(rel: Optional[str]) -> None:
    if not rel:
        return
    path = (UPLOAD_ROOT / rel).resolve()
    if UPLOAD_ROOT in path.parents:
        path.unlink(missing_ok=True)


# ─── ME & DEPARTMENTS ────────────────────────────────────────────────────────

@router.get("/me/access")
def my_access(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    perms = _perms(db, user)
    return {
        "can_learn": _can_learn(perms),
        "can_manage_all": bool(perms & {"*", "elearning:manage_all"}),
        "can_author": bool(perms & {"*", "elearning:manage_all", "elearning:author"}),
        "can_assess": bool(perms & {"*", "elearning:manage_all", "elearning:assess"}),
        "department_id": user.department_id,
        "department_name": user.department.name if user.department else None,
    }


@router.get("/departments")
def list_departments(_: User = Depends(get_current_user), db: Session = Depends(get_db)):
    rows = db.query(Department).filter(Department.is_active.is_(True)).order_by(Department.name).all()
    return {"items": [{"id": d.id, "code": d.code, "name": d.name} for d in rows]}


# ─── COURSES ─────────────────────────────────────────────────────────────────

@router.get("/courses")
def list_courses(
    view: Literal["catalog", "manage"] = "catalog",
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    perms = _perms(db, user)
    query = db.query(Course).options(joinedload(Course.department), selectinload(Course.materials), selectinload(Course.assessments))
    if view == "manage":
        if not (perms & {"*", "elearning:manage_all", "elearning:author"}):
            raise HTTPException(status_code=403, detail="Permission denied.")
        query = query.filter(Course.status != ARCHIVED)
        if not (perms & {"*", "elearning:manage_all"}):
            query = query.filter(Course.department_id == user.department_id)
        courses = query.order_by(Course.created_at.desc()).all()
    else:
        if not _can_learn(perms):
            raise HTTPException(status_code=403, detail="Permission denied.")
        see_all = bool(perms & {"*", "elearning:manage_all"})
        courses = [
            c for c in query.filter(Course.status == PUBLISHED).order_by(Course.title).all()
            if see_all or c.department_id is None or c.department_id == user.department_id
        ]

    enrollments = {e.course_id: e for e in db.query(Enrollment).filter(Enrollment.user_id == user.id).all()}
    items = []
    for c in courses:
        item = _course_summary(c)
        enr = enrollments.get(c.id)
        item["enrollment"] = {"id": enr.id, "status": enr.status, "final_percent": enr.final_percent} if enr else None
        items.append(item)
    return {"items": items}


@router.post("/courses", status_code=status.HTTP_201_CREATED)
def create_course(payload: CoursePayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    _require_author(db, user, payload.department_id)  # department admins: own department only
    if not any((payload.weight_pre, payload.weight_post, payload.weight_assessment)) and not payload.require_materials:
        raise HTTPException(status_code=400, detail="Set at least one weight or require materials.")
    course = Course(**payload.model_dump(), status=DRAFT, created_by=user.full_name)
    db.add(course)
    db.commit()
    return _course_detail(_load_course(db, course.id), author=True)


@router.get("/courses/{course_id}")
def get_course(course_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    course = _load_course(db, course_id)
    _require_view(db, user, course)
    author = _can_author(db, user, course.department_id)
    return _course_detail(course, author=author)


@router.patch("/courses/{course_id}")
def update_course(course_id: str, payload: CoursePatch, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    course = _load_course(db, course_id)
    _require_author(db, user, course.department_id)
    changes = payload.model_dump(exclude_unset=True)
    if "department_id" in changes:
        _require_author(db, user, changes["department_id"])
    for field, value in changes.items():
        if value is not None or field == "department_id":
            setattr(course, field, value)
    if sum((course.weight_pre, course.weight_post, course.weight_assessment)) == 0 and not course.require_materials:
        raise HTTPException(status_code=400, detail="Set at least one weight or require materials.")
    db.commit()
    return _course_detail(_load_course(db, course_id), author=True)


@router.post("/courses/{course_id}/publish")
def set_course_status(course_id: str, publish: bool = True, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    course = _load_course(db, course_id)
    _require_author(db, user, course.department_id)
    if publish:
        if not course.materials and not course.assessments:
            raise HTTPException(status_code=400, detail="Add at least one material or assessment before publishing.")
        for a in course.assessments:
            if not a.questions:
                raise HTTPException(status_code=400, detail=f"Assessment '{a.title}' has no questions yet.")
    course.status = PUBLISHED if publish else DRAFT
    db.commit()
    return _course_detail(_load_course(db, course_id), author=True)


@router.delete("/courses/{course_id}")
def archive_course(course_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    course = _load_course(db, course_id)
    _require_author(db, user, course.department_id)
    course.status = ARCHIVED  # keep learner history; archived courses are hidden everywhere
    db.commit()
    return {"id": course.id, "status": ARCHIVED}


# ─── MATERIALS ───────────────────────────────────────────────────────────────

@router.post("/courses/{course_id}/materials", status_code=status.HTTP_201_CREATED)
async def add_material(
    course_id: str,
    kind: Literal["text", "image", "video", "pdf", "link"] = Form(...),
    title: str = Form(..., min_length=1, max_length=200),
    body: str = Form(default="", max_length=20000),
    required: bool = Form(default=True),
    file: Optional[UploadFile] = File(default=None),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    course = _load_course(db, course_id)
    _require_author(db, user, course.department_id)
    material = CourseMaterial(
        course_id=course.id, position=_next_position(course.materials), kind=kind,
        title=title.strip(), body=body.strip(), required=required,
    )
    if kind in ("text", "link"):
        if not material.body:
            raise HTTPException(status_code=400, detail="Text and link materials need content in the body field.")
        if kind == "link" and not material.body.startswith(("http://", "https://")):
            raise HTTPException(status_code=400, detail="Links must start with http:// or https://.")
    else:
        if file is None:
            raise HTTPException(status_code=400, detail=f"Upload a file for {kind} materials.")
        rel, name, mime, size = await _save_upload(course.id, kind, file)
        material.file_path, material.file_name, material.mime_type, material.size_bytes = rel, name, mime, size
    db.add(material)
    db.commit()
    return _material_out(material)


@router.patch("/materials/{material_id}")
def update_material(material_id: str, payload: MaterialPatch, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    m = db.query(CourseMaterial).filter(CourseMaterial.id == material_id).first()
    if not m:
        raise HTTPException(status_code=404, detail="Material not found.")
    _require_author(db, user, m.course.department_id)
    for field, value in payload.model_dump(exclude_unset=True).items():
        if value is not None:
            setattr(m, field, value.strip() if isinstance(value, str) else value)
    db.commit()
    return _material_out(m)


@router.delete("/materials/{material_id}")
def delete_material(material_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    m = db.query(CourseMaterial).filter(CourseMaterial.id == material_id).first()
    if not m:
        raise HTTPException(status_code=404, detail="Material not found.")
    _require_author(db, user, m.course.department_id)
    _delete_stored_file(m.file_path)
    db.delete(m)
    db.commit()
    return {"deleted": material_id}


def _parse_range(header: str, size: int):
    """Single 'bytes=start-end' range. Returns (start, end) inclusive, or None when unusable."""
    m = re.fullmatch(r"bytes=(\d*)-(\d*)", header.strip())
    if not m or (m.group(1) == "" and m.group(2) == ""):
        return None
    first, last = m.groups()
    if first == "":  # suffix range: last N bytes
        length = int(last)
        if length == 0:
            return None
        start, end = max(size - length, 0), size - 1
    else:
        start = int(first)
        end = min(int(last), size - 1) if last else size - 1
    if start > end or start >= size:
        return None
    return start, end


def _iter_file(path: Path, start: int, length: int):
    with path.open("rb") as handle:
        handle.seek(start)
        remaining = length
        while remaining > 0:
            chunk = handle.read(min(STREAM_CHUNK, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
            yield chunk


def _stream_file(request: Request, path: Path, media_type: str) -> Response:
    """Serves byte ranges so the browser can play or seek a large video without downloading it whole."""
    size = path.stat().st_size
    headers = {"Accept-Ranges": "bytes", "Content-Disposition": "inline", "Cache-Control": "private, max-age=3600"}
    header = request.headers.get("range")
    if header:
        parsed = _parse_range(header, size)
        if parsed is None:
            return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
        start, end = parsed
        headers.update({"Content-Range": f"bytes {start}-{end}/{size}", "Content-Length": str(end - start + 1)})
        return StreamingResponse(_iter_file(path, start, end - start + 1), status_code=206,
                                 media_type=media_type, headers=headers)
    headers["Content-Length"] = str(size)
    return StreamingResponse(_iter_file(path, 0, size), media_type=media_type, headers=headers)


@router.get("/materials/{material_id}/file")
def material_file(
    material_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    m = db.query(CourseMaterial).filter(CourseMaterial.id == material_id).first()
    if not m or not m.file_path:
        raise HTTPException(status_code=404, detail="File not found.")
    _require_view(db, user, m.course)
    path = (UPLOAD_ROOT / m.file_path).resolve()
    if UPLOAD_ROOT not in path.parents or not path.is_file():
        raise HTTPException(status_code=404, detail="File not found.")
    return _stream_file(request, path, m.mime_type or "application/octet-stream")


# ─── ASSESSMENTS & QUESTIONS ─────────────────────────────────────────────────

@router.post("/courses/{course_id}/assessments", status_code=status.HTTP_201_CREATED)
def add_assessment(course_id: str, payload: AssessmentPayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    course = _load_course(db, course_id)
    _require_author(db, user, course.department_id)
    a = Assessment(course_id=course.id, position=_next_position(course.assessments), **payload.model_dump())
    db.add(a)
    db.commit()
    return _assessment_out(_load_assessment(db, a.id), author=True)


@router.patch("/assessments/{assessment_id}")
def update_assessment(assessment_id: str, payload: AssessmentPatch, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    a = _load_assessment(db, assessment_id)
    _require_author(db, user, a.course.department_id)
    for field, value in payload.model_dump(exclude_unset=True).items():
        setattr(a, field, value)
    db.commit()
    return _assessment_out(_load_assessment(db, a.id), author=True)


@router.delete("/assessments/{assessment_id}")
def delete_assessment(assessment_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    a = _load_assessment(db, assessment_id)
    _require_author(db, user, a.course.department_id)
    db.delete(a)
    db.commit()
    return {"deleted": assessment_id}


@router.post("/assessments/{assessment_id}/questions", status_code=status.HTTP_201_CREATED)
def add_question(assessment_id: str, payload: QuestionPayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    a = _load_assessment(db, assessment_id)
    _require_author(db, user, a.course.department_id)
    _validate_question(payload)
    q = Question(assessment_id=a.id, position=_next_position(a.questions), text=payload.text.strip(),
                 qtype=payload.qtype, points=payload.points, explanation=payload.explanation.strip())
    db.add(q)
    db.flush()
    _replace_options(db, q, payload.options)
    db.commit()
    return _assessment_out(_load_assessment(db, a.id), author=True)


@router.put("/questions/{question_id}")
def update_question(question_id: str, payload: QuestionPayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    q = db.query(Question).filter(Question.id == question_id).first()
    if not q:
        raise HTTPException(status_code=404, detail="Question not found.")
    _require_author(db, user, q.assessment.course.department_id)
    _validate_question(payload)
    q.text, q.qtype, q.points, q.explanation = payload.text.strip(), payload.qtype, payload.points, payload.explanation.strip()
    _replace_options(db, q, payload.options)
    db.commit()
    return _assessment_out(_load_assessment(db, q.assessment_id), author=True)


@router.delete("/questions/{question_id}")
def delete_question(question_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    q = db.query(Question).filter(Question.id == question_id).first()
    if not q:
        raise HTTPException(status_code=404, detail="Question not found.")
    _require_author(db, user, q.assessment.course.department_id)
    db.delete(q)
    db.commit()
    return {"deleted": question_id}


# ─── LEARNING ────────────────────────────────────────────────────────────────

@router.post("/courses/{course_id}/enroll")
def enroll(course_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    course = _load_course(db, course_id)
    _require_view(db, user, course)
    if course.status != PUBLISHED and not _can_author(db, user, course.department_id):
        raise HTTPException(status_code=400, detail="This course is not published yet.")
    enr = _get_or_create_enrollment(db, course, user)
    db.commit()
    return _enrollment_out(_load_enrollment(db, enr.id))


@router.get("/my/enrollments")
def my_enrollments(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    rows = db.query(Enrollment).filter(Enrollment.user_id == user.id).order_by(Enrollment.started_at.desc()).all()
    return {
        "items": [
            {
                "id": e.id,
                "course_id": e.course_id,
                "course_title": e.course.title,
                "status": e.status,
                "final_percent": e.final_percent,
                "passed": e.passed,
                "started_at": e.started_at,
                "completed_at": e.completed_at,
            }
            for e in rows
        ]
    }


@router.get("/enrollments/{enrollment_id}")
def get_enrollment(enrollment_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    enr = _load_enrollment(db, enrollment_id)
    if enr.user_id != user.id:
        _require_author(db, user, enr.course.department_id)
    return _enrollment_out(enr)


@router.post("/materials/{material_id}/complete")
def complete_material(material_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    m = db.query(CourseMaterial).filter(CourseMaterial.id == material_id).first()
    if not m:
        raise HTTPException(status_code=404, detail="Material not found.")
    course = _load_course(db, m.course_id)
    _require_view(db, user, course)
    enr = _get_or_create_enrollment(db, course, user)
    done = {p.material_id for p in db.query(MaterialProgress).filter(MaterialProgress.enrollment_id == enr.id)}
    if course.layout == SEQUENTIAL:
        for prev in course.materials:
            if prev.id == m.id:
                break
            if prev.required and prev.id not in done:
                raise HTTPException(status_code=403, detail=f"Complete '{prev.title}' first.")
    if m.id not in done:
        db.add(MaterialProgress(enrollment_id=enr.id, material_id=m.id, completed_at=_now()))
    return _enrollment_out(_finish(db, enr.id))


@router.post("/assessments/{assessment_id}/attempts")
def start_attempt(assessment_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    a = _load_assessment(db, assessment_id)
    course = _load_course(db, a.course_id)
    _require_view(db, user, course)
    enr = _get_or_create_enrollment(db, course, user)
    enr = _load_enrollment(db, enr.id)
    ev = _evaluate(course, enr)

    open_attempt = next((t for t in enr.attempts if t.assessment_id == a.id and t.submitted_at is None), None)
    if open_attempt is None:
        if a.kind == "post_test" and course.require_materials and not ev["materials_done"]:
            raise HTTPException(status_code=403, detail="Complete all required materials before the post-test.")
        used = sum(1 for t in enr.attempts if t.assessment_id == a.id and t.submitted_at is not None)
        if a.max_attempts and used >= a.max_attempts:
            raise HTTPException(status_code=409, detail="You have used all attempts for this assessment.")
        order = [q.id for q in a.questions]
        if a.shuffle_questions:
            random.shuffle(order)
        open_attempt = Attempt(
            enrollment_id=enr.id, assessment_id=a.id, attempt_no=used + 1, started_at=_now(),
            question_order=json.dumps(order),
        )
        db.add(open_attempt)
        db.commit()
        open_attempt = db.query(Attempt).filter(Attempt.id == open_attempt.id).one()

    by_id = {q.id: q for q in a.questions}
    questions = [_question_out(by_id[qid], reveal=False) for qid in json.loads(open_attempt.question_order) if qid in by_id]
    deadline = _aware(open_attempt.started_at) + timedelta(minutes=a.time_limit_minutes) if a.time_limit_minutes else None
    return {
        "attempt_id": open_attempt.id,
        "attempt_no": open_attempt.attempt_no,
        "assessment": {"id": a.id, "title": a.title, "kind": a.kind, "description": a.description,
                       "time_limit_minutes": a.time_limit_minutes},
        "started_at": open_attempt.started_at,
        "deadline": deadline,
        "questions": questions,
    }


@router.post("/attempts/{attempt_id}/submit")
def submit_attempt(attempt_id: str, payload: AttemptSubmit, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    t = db.query(Attempt).filter(Attempt.id == attempt_id).first()
    owner = db.query(Enrollment.user_id).filter(Enrollment.id == t.enrollment_id).scalar() if t else None
    if not t or owner != user.id:
        raise HTTPException(status_code=404, detail="Attempt not found.")
    if t.submitted_at is not None:
        raise HTTPException(status_code=409, detail="This attempt was already submitted.")

    a = _load_assessment(db, t.assessment_id)
    course = _load_course(db, a.course_id)
    now = _now()
    timed_out = bool(a.time_limit_minutes) and now > _aware(t.started_at) + timedelta(minutes=a.time_limit_minutes) + GRACE

    by_id = {q.id: q for q in a.questions}
    order = [qid for qid in json.loads(t.question_order) if qid in by_id] or list(by_id)
    earned_total = 0.0
    awaiting_review = False
    results = []
    reveal_mode = course.show_answers
    for qid in order:
        q = by_id[qid]
        if q.qtype == "essay":
            text = (payload.essays.get(qid) or "").strip()[:5000]
            pending = bool(text) and not timed_out
            awaiting_review = awaiting_review or pending
            db.add(AttemptAnswer(
                attempt_id=t.id, question_id=q.id, selected_option_ids="[]", is_correct=False, points_earned=0.0,
                essay_text=text, review_status="PENDING" if pending else "GRADED",
                feedback="" if text else "Tidak dijawab.",
            ))
            results.append({"question_id": q.id, "type": "essay", "awaiting_review": pending,
                            "points_earned": None if pending else 0.0})
            continue
        valid = {o.id for o in q.options}
        chosen = sorted({o for o in payload.answers.get(qid, []) if o in valid})
        correct = {o.id for o in q.options if o.is_correct}
        ok = (not timed_out) and bool(chosen) and set(chosen) == correct
        earned = float(q.points) if ok else 0.0
        earned_total += earned
        db.add(AttemptAnswer(attempt_id=t.id, question_id=q.id, selected_option_ids=json.dumps(chosen),
                             is_correct=ok, points_earned=earned, review_status="GRADED"))
        results.append({"question_id": q.id, "type": q.qtype, "correct": ok, "points_earned": earned, "selected": chosen})

    t.timed_out = timed_out
    t.submitted_at = now
    t.review_status = "PENDING" if awaiting_review else "COMPLETE"
    db.flush()
    if awaiting_review:
        t.score_percent, t.passed = None, False
    else:
        _score_attempt(db, t, a, course)
    enr_id = t.enrollment_id
    enrollment = _finish(db, enr_id)
    t = db.query(Attempt).filter(Attempt.id == t.id).one()
    score = t.score_percent
    pass_mark = a.pass_score if a.pass_score is not None else course.pass_score

    reveal = reveal_mode == "after_attempt" or (reveal_mode == "after_pass" and t.passed)
    if reveal:
        for r in results:
            q = by_id[r["question_id"]]
            r["correct_option_ids"] = [o.id for o in q.options if o.is_correct]
            r["explanation"] = q.explanation
    return {
        "attempt_id": t.id,
        "score_percent": score,
        "passed": t.passed,
        "pending_review": awaiting_review,
        "timed_out": timed_out,
        "pass_score": pass_mark,
        "results": results,
        "enrollment": _enrollment_out(enrollment),
    }


# ─── QUESTION MEDIA ──────────────────────────────────────────────────────────

@router.post("/questions/{question_id}/media", status_code=status.HTTP_201_CREATED)
async def upload_question_media(
    question_id: str,
    kind: Literal["image", "video"] = Form(...),
    file: UploadFile = File(...),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    q = db.query(Question).filter(Question.id == question_id).first()
    if not q:
        raise HTTPException(status_code=404, detail="Question not found.")
    _require_author(db, user, q.assessment.course.department_id)
    rel, name, mime, size = await _save_upload(q.assessment.course_id, kind, file)
    _delete_stored_file(q.media_path)
    q.media_kind, q.media_path, q.media_name, q.media_mime, q.media_size = kind, rel, name, mime, size
    db.commit()
    return _question_out(q, reveal=True)


@router.delete("/questions/{question_id}/media")
def delete_question_media(question_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    q = db.query(Question).filter(Question.id == question_id).first()
    if not q:
        raise HTTPException(status_code=404, detail="Question not found.")
    _require_author(db, user, q.assessment.course.department_id)
    _delete_stored_file(q.media_path)
    q.media_kind = q.media_path = q.media_name = q.media_mime = None
    q.media_size = 0
    db.commit()
    return _question_out(q, reveal=True)


@router.get("/questions/{question_id}/media")
def question_media(question_id: str, request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    q = db.query(Question).filter(Question.id == question_id).first()
    if not q or not q.media_path:
        raise HTTPException(status_code=404, detail="File not found.")
    _require_view(db, user, q.assessment.course)
    path = (UPLOAD_ROOT / q.media_path).resolve()
    if UPLOAD_ROOT not in path.parents or not path.is_file():
        raise HTTPException(status_code=404, detail="File not found.")
    return _stream_file(request, path, q.media_mime or "application/octet-stream")


# ─── ASSESSMENT (essay grading) ──────────────────────────────────────────────

@router.get("/assessor/queue")
def assessor_queue(
    status_filter: Literal["PENDING", "GRADED"] = Query(default="PENDING", alias="status"),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    perms = _perms(db, user)
    if not perms & {"*", "elearning:manage_all", "elearning:assess"}:
        raise HTTPException(status_code=403, detail="Only assessors can open the grading queue.")
    rows = (
        db.query(AttemptAnswer, Attempt, Enrollment, Course, Assessment, Question, User)
        .join(Attempt, Attempt.id == AttemptAnswer.attempt_id)
        .join(Enrollment, Enrollment.id == Attempt.enrollment_id)
        .join(Course, Course.id == Enrollment.course_id)
        .join(Assessment, Assessment.id == Attempt.assessment_id)
        .join(Question, Question.id == AttemptAnswer.question_id)
        .join(User, User.id == Enrollment.user_id)
        .filter(AttemptAnswer.review_status == status_filter, AttemptAnswer.essay_text != "")
        .order_by(Attempt.submitted_at.desc())
        .limit(300)
        .all()
    )
    items = []
    for ans, t, enr, course, a, q, learner in rows:
        if learner.id == user.id or not _can_assess(perms, user, course):
            continue
        items.append({
            "answer_id": ans.id,
            "attempt_id": t.id,
            "course_title": course.title,
            "assessment_title": a.title,
            "question_text": q.text,
            "max_points": q.points,
            "essay_text": ans.essay_text,
            "learner_name": learner.full_name,
            "employee_code": learner.employee_code,
            "department_name": learner.department.name if learner.department else None,
            "submitted_at": t.submitted_at,
            "review_status": ans.review_status,
            "points_earned": ans.points_earned,
            "feedback": ans.feedback,
        })
    return {"items": items}


@router.post("/answers/{answer_id}/grade")
def grade_answer(answer_id: str, payload: GradePayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    ans = db.query(AttemptAnswer).filter(AttemptAnswer.id == answer_id).first()
    if not ans:
        raise HTTPException(status_code=404, detail="Answer not found.")
    t = db.query(Attempt).filter(Attempt.id == ans.attempt_id).one()
    enr = db.query(Enrollment).filter(Enrollment.id == t.enrollment_id).one()
    a = _load_assessment(db, t.assessment_id)
    course = _load_course(db, a.course_id)
    if not _can_assess(_perms(db, user), user, course):
        raise HTTPException(status_code=403, detail="You are not an assessor for this course.")
    if enr.user_id == user.id:
        raise HTTPException(status_code=403, detail="You cannot grade your own answer.")
    if ans.review_status != "PENDING":
        raise HTTPException(status_code=409, detail="This answer is not waiting for review.")
    q = db.query(Question).filter(Question.id == ans.question_id).one()
    if payload.points > q.points:
        raise HTTPException(status_code=400, detail=f"The maximum for this question is {q.points} points.")

    ans.points_earned = float(payload.points)
    ans.review_status = "GRADED"
    ans.feedback = payload.feedback.strip()
    ans.graded_by = user.id
    ans.graded_at = _now()
    db.flush()

    left = db.query(AttemptAnswer).filter(AttemptAnswer.attempt_id == t.id, AttemptAnswer.review_status == "PENDING").count()
    if left == 0:
        t.review_status = "COMPLETE"
        _score_attempt(db, t, a, course)
        db.flush()
        _finish(db, enr.id)  # commits, and updates the enrolment result
    else:
        db.commit()
    return {
        "answer_id": ans.id,
        "points_earned": ans.points_earned,
        "attempt_review_status": t.review_status,
        "score_percent": t.score_percent,
        "pending_left": left,
    }


# ─── REPORTS ─────────────────────────────────────────────────────────────────

@router.get("/courses/{course_id}/report")
def course_report(course_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    course = _load_course(db, course_id)
    _require_author(db, user, course.department_id)
    enrollments = (
        db.query(Enrollment)
        .options(selectinload(Enrollment.progress), selectinload(Enrollment.attempts), joinedload(Enrollment.user).joinedload(User.department))
        .filter(Enrollment.course_id == course.id)
        .all()
    )
    rows = []
    for enr in enrollments:
        ev = _evaluate(course, enr)
        pre, post = ev["components"].get("pre_test"), ev["components"].get("post_test")
        rows.append({
            "employee_code": enr.user.employee_code,
            "full_name": enr.user.full_name,
            "department": enr.user.department.name if enr.user.department else "-",
            "pre_test": pre,
            "post_test": post,
            "assessment": ev["components"].get("assessment"),
            "improvement": round(post - pre, 1) if pre is not None and post is not None else None,
            "final_percent": ev["final_percent"],
            "status": enr.status,
            "attempts": sum(1 for t in enr.attempts if t.submitted_at is not None),
            "completed_at": enr.completed_at,
        })
    counts = {s: sum(1 for r in rows if r["status"] == s) for s in (IN_PROGRESS, PASSED, FAILED)}
    return {"course": _course_summary(course), "summary": counts, "rows": rows}
