from datetime import datetime
from typing import Optional

from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.session import Base
from app.models.base import UUIDTimestampMixin


class Course(UUIDTimestampMixin, Base):
    """A learning course. department_id = None means it is open to every division."""

    __tablename__ = "courses"

    title: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str] = mapped_column(Text, default="", nullable=False)
    category: Mapped[str] = mapped_column(String(80), default="", nullable=False)
    department_id: Mapped[Optional[str]] = mapped_column(String(36), ForeignKey("departments.id"), nullable=True, index=True)
    status: Mapped[str] = mapped_column(String(20), default="DRAFT", nullable=False, index=True)  # DRAFT | PUBLISHED | ARCHIVED
    layout: Mapped[str] = mapped_column(String(20), default="sequential", nullable=False)  # sequential | free
    show_answers: Mapped[str] = mapped_column(String(20), default="after_pass", nullable=False)  # never | after_pass | after_attempt
    pass_score: Mapped[int] = mapped_column(Integer, default=70, nullable=False)
    weight_pre: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    weight_post: Mapped[int] = mapped_column(Integer, default=40, nullable=False)
    weight_assessment: Mapped[int] = mapped_column(Integer, default=60, nullable=False)
    require_materials: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_by: Mapped[Optional[str]] = mapped_column(String(150), nullable=True)

    department = relationship("Department")
    materials = relationship(
        "CourseMaterial", back_populates="course", cascade="all, delete-orphan", order_by="CourseMaterial.position"
    )
    assessments = relationship(
        "Assessment", back_populates="course", cascade="all, delete-orphan", order_by="Assessment.position"
    )
    enrollments = relationship("Enrollment", back_populates="course", cascade="all, delete-orphan")


class CourseMaterial(UUIDTimestampMixin, Base):
    __tablename__ = "course_materials"

    course_id: Mapped[str] = mapped_column(String(36), ForeignKey("courses.id", ondelete="CASCADE"), nullable=False, index=True)
    position: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)  # text | image | video | pdf | link
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    body: Mapped[str] = mapped_column(Text, default="", nullable=False)
    required: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    file_path: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    file_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    mime_type: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    size_bytes: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    course = relationship("Course", back_populates="materials")


class Assessment(UUIDTimestampMixin, Base):
    """A pre-test, post-test or general assessment. A course can have several of each kind."""

    __tablename__ = "assessments"

    course_id: Mapped[str] = mapped_column(String(36), ForeignKey("courses.id", ondelete="CASCADE"), nullable=False, index=True)
    position: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)  # pre_test | post_test | assessment
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str] = mapped_column(Text, default="", nullable=False)
    time_limit_minutes: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    max_attempts: Mapped[int] = mapped_column(Integer, default=3, nullable=False)  # 0 = unlimited
    shuffle_questions: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    pass_score: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)  # None = use course pass score

    course = relationship("Course", back_populates="assessments")
    questions = relationship(
        "Question", back_populates="assessment", cascade="all, delete-orphan", order_by="Question.position"
    )


class Question(UUIDTimestampMixin, Base):
    __tablename__ = "questions"

    assessment_id: Mapped[str] = mapped_column(String(36), ForeignKey("assessments.id", ondelete="CASCADE"), nullable=False, index=True)
    position: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    qtype: Mapped[str] = mapped_column(String(20), nullable=False)  # single | multiple | true_false | essay
    points: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    explanation: Mapped[str] = mapped_column(Text, default="", nullable=False)
    media_kind: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)  # image | video
    media_path: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    media_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    media_mime: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    media_size: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)

    assessment = relationship("Assessment", back_populates="questions")
    options = relationship(
        "QuestionOption", back_populates="question", cascade="all, delete-orphan", order_by="QuestionOption.position"
    )


class QuestionOption(UUIDTimestampMixin, Base):
    __tablename__ = "question_options"

    question_id: Mapped[str] = mapped_column(String(36), ForeignKey("questions.id", ondelete="CASCADE"), nullable=False, index=True)
    position: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    is_correct: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    question = relationship("Question", back_populates="options")


class Enrollment(UUIDTimestampMixin, Base):
    __tablename__ = "enrollments"
    __table_args__ = (UniqueConstraint("course_id", "user_id", name="uq_enrollment"),)

    course_id: Mapped[str] = mapped_column(String(36), ForeignKey("courses.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(20), default="IN_PROGRESS", nullable=False)  # IN_PROGRESS | PASSED | FAILED
    final_percent: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    passed: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    course = relationship("Course", back_populates="enrollments")
    user = relationship("User")
    progress = relationship("MaterialProgress", cascade="all, delete-orphan")
    attempts = relationship("Attempt", cascade="all, delete-orphan", order_by="Attempt.started_at")


class MaterialProgress(UUIDTimestampMixin, Base):
    __tablename__ = "material_progress"
    __table_args__ = (UniqueConstraint("enrollment_id", "material_id", name="uq_material_progress"),)

    enrollment_id: Mapped[str] = mapped_column(String(36), ForeignKey("enrollments.id", ondelete="CASCADE"), nullable=False, index=True)
    material_id: Mapped[str] = mapped_column(String(36), ForeignKey("course_materials.id", ondelete="CASCADE"), nullable=False)
    completed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class Attempt(UUIDTimestampMixin, Base):
    __tablename__ = "attempts"

    enrollment_id: Mapped[str] = mapped_column(String(36), ForeignKey("enrollments.id", ondelete="CASCADE"), nullable=False, index=True)
    assessment_id: Mapped[str] = mapped_column(String(36), ForeignKey("assessments.id", ondelete="CASCADE"), nullable=False, index=True)
    attempt_no: Mapped[int] = mapped_column(Integer, nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    submitted_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    score_percent: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    passed: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    timed_out: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    review_status: Mapped[str] = mapped_column(String(12), default="COMPLETE", server_default="COMPLETE", nullable=False)  # COMPLETE | PENDING
    question_order: Mapped[str] = mapped_column(Text, default="[]", nullable=False)  # JSON list of question ids

    assessment = relationship("Assessment")
    answers = relationship("AttemptAnswer", cascade="all, delete-orphan")


class AttemptAnswer(UUIDTimestampMixin, Base):
    __tablename__ = "attempt_answers"

    attempt_id: Mapped[str] = mapped_column(String(36), ForeignKey("attempts.id", ondelete="CASCADE"), nullable=False, index=True)
    question_id: Mapped[str] = mapped_column(String(36), ForeignKey("questions.id", ondelete="CASCADE"), nullable=False)
    selected_option_ids: Mapped[str] = mapped_column(Text, default="[]", nullable=False)  # JSON list
    is_correct: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    points_earned: Mapped[float] = mapped_column(Float, default=0, nullable=False)
    essay_text: Mapped[str] = mapped_column(Text, default="", server_default="", nullable=False)
    review_status: Mapped[str] = mapped_column(String(12), default="GRADED", server_default="GRADED", nullable=False)  # GRADED | PENDING
    feedback: Mapped[str] = mapped_column(Text, default="", server_default="", nullable=False)
    graded_by: Mapped[Optional[str]] = mapped_column(String(36), nullable=True)
    graded_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
