"""Database models for the English Communication learning and assessment module."""

import datetime

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from src.repository.table import Base

UNIT_STATUSES = ("draft", "published", "archived")
CRITERION_METHODS = ("llm_rubric", "formula_wpm", "formula_pacing", "formula_filler")
PROGRESS_STATUSES = (
    "locked",
    "not_started",
    "in_progress",
    "assessment_processing",
    "completed",
)
ATTEMPT_STATUSES = (
    "started",
    "audio_uploaded",
    "submitted",
    "processing",
    "scored",
    "failed",
)


class CommunicationUnit(Base):
    """Authoring and configuration for an English Communication unit (1..12)."""

    __tablename__ = "communication_unit"
    __table_args__ = (
        sa.UniqueConstraint("position", name="uq_communication_unit_position"),
        sa.UniqueConstraint("slug", name="uq_communication_unit_slug"),
        sa.CheckConstraint("position >= 1 AND position <= 12", name="ck_communication_unit_position"),
        sa.CheckConstraint("status IN ('draft', 'published', 'archived')", name="ck_communication_unit_status"),
        sa.CheckConstraint("passing_percentage >= 0 AND passing_percentage <= 100", name="ck_communication_unit_pass_pct"),
        sa.CheckConstraint("min_duration_sec >= 1 AND max_duration_sec >= min_duration_sec", name="ck_communication_unit_duration"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement="auto")
    position: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    slug: Mapped[str] = mapped_column(sa.String(100), nullable=False)
    title: Mapped[str] = mapped_column(sa.String(160), nullable=False)
    intro_content: Mapped[str] = mapped_column(sa.Text, nullable=False, server_default="")
    tips_json: Mapped[list] = mapped_column(JSONB, nullable=False, server_default="[]")

    youtube_video_id: Mapped[str | None] = mapped_column(sa.String(20), nullable=True)
    video_required: Mapped[bool] = mapped_column(sa.Boolean, nullable=False, server_default=sa.true())

    assessment_instructions: Mapped[str] = mapped_column(sa.Text, nullable=False, server_default="")
    min_duration_sec: Mapped[int] = mapped_column(sa.Integer, nullable=False, server_default="15")
    max_duration_sec: Mapped[int] = mapped_column(sa.Integer, nullable=False, server_default="120")
    passing_percentage: Mapped[float] = mapped_column(sa.Float, nullable=False, server_default="60.0")

    status: Mapped[str] = mapped_column(sa.String(16), nullable=False, server_default="draft", index=True)
    created_by: Mapped[int | None] = mapped_column(
        sa.ForeignKey("user.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime.datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    )
    updated_at: Mapped[datetime.datetime] = mapped_column(
        sa.DateTime(timezone=True),
        nullable=False,
        server_default=sa.func.now(),
        onupdate=sa.func.now(),
    )
    published_at: Mapped[datetime.datetime | None] = mapped_column(
        sa.DateTime(timezone=True), nullable=True
    )

    __mapper_args__ = {"eager_defaults": True}


class CommunicationUnitCriterion(Base):
    """Configurable evaluation criterion for a communication unit."""

    __tablename__ = "communication_unit_criterion"
    __table_args__ = (
        sa.CheckConstraint(
            "method IN ('llm_rubric', 'formula_wpm', 'formula_pacing', 'formula_filler')",
            name="ck_communication_criterion_method",
        ),
        sa.CheckConstraint("weight > 0 AND weight <= 100", name="ck_communication_criterion_weight"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement="auto")
    unit_id: Mapped[int] = mapped_column(
        sa.ForeignKey("communication_unit.id", ondelete="CASCADE"), nullable=False, index=True
    )
    criterion_key: Mapped[str] = mapped_column(sa.String(64), nullable=False, index=True)
    label: Mapped[str] = mapped_column(sa.String(120), nullable=False)
    method: Mapped[str] = mapped_column(sa.String(32), nullable=False)
    weight: Mapped[float] = mapped_column(sa.Float, nullable=False)
    rubric_text: Mapped[str] = mapped_column(sa.Text, nullable=False, server_default="")
    config_json: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default="{}")
    sort_order: Mapped[int] = mapped_column(sa.Integer, nullable=False, server_default="0")
    is_active: Mapped[bool] = mapped_column(sa.Boolean, nullable=False, server_default=sa.true(), index=True)

    created_at: Mapped[datetime.datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    )
    updated_at: Mapped[datetime.datetime] = mapped_column(
        sa.DateTime(timezone=True),
        nullable=False,
        server_default=sa.func.now(),
        onupdate=sa.func.now(),
    )

    __mapper_args__ = {"eager_defaults": True}


class CommunicationUnitProgress(Base):
    """Per-student learning progress and sequential unit unlock state."""

    __tablename__ = "communication_unit_progress"
    __table_args__ = (
        sa.UniqueConstraint("student_id", "unit_id", name="uq_communication_progress_student_unit"),
        sa.CheckConstraint(
            "status IN ('locked', 'not_started', 'in_progress', 'assessment_processing', 'completed')",
            name="ck_communication_progress_status",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement="auto")
    student_id: Mapped[int] = mapped_column(
        sa.ForeignKey("user.id", ondelete="CASCADE"), nullable=False, index=True
    )
    unit_id: Mapped[int] = mapped_column(
        sa.ForeignKey("communication_unit.id", ondelete="CASCADE"), nullable=False, index=True
    )
    status: Mapped[str] = mapped_column(sa.String(32), nullable=False, server_default="locked")
    lesson_completed: Mapped[bool] = mapped_column(sa.Boolean, nullable=False, server_default=sa.false())
    assessment_passed: Mapped[bool] = mapped_column(sa.Boolean, nullable=False, server_default=sa.false())
    best_score: Mapped[float | None] = mapped_column(sa.Float, nullable=True)

    unlocked_at: Mapped[datetime.datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime.datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime.datetime] = mapped_column(
        sa.DateTime(timezone=True),
        nullable=False,
        server_default=sa.func.now(),
        onupdate=sa.func.now(),
    )

    __mapper_args__ = {"eager_defaults": True}


class CommunicationAssessmentAttempt(Base):
    """Student audio assessment submission and overall evaluation result."""

    __tablename__ = "communication_assessment_attempt"
    __table_args__ = (
        sa.UniqueConstraint(
            "student_id",
            "client_submission_id",
            name="uq_communication_attempt_student_submission",
        ),
        sa.CheckConstraint(
            "status IN ('started', 'audio_uploaded', 'submitted', 'processing', 'scored', 'failed')",
            name="ck_communication_attempt_status",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement="auto")
    student_id: Mapped[int] = mapped_column(
        sa.ForeignKey("user.id", ondelete="CASCADE"), nullable=False, index=True
    )
    unit_id: Mapped[int] = mapped_column(
        sa.ForeignKey("communication_unit.id", ondelete="CASCADE"), nullable=False, index=True
    )
    client_submission_id: Mapped[str] = mapped_column(sa.String(36), nullable=False)

    audio_object_key: Mapped[str | None] = mapped_column(sa.String(512), nullable=True)
    duration_seconds: Mapped[float | None] = mapped_column(sa.Float, nullable=True)
    transcript: Mapped[str | None] = mapped_column(sa.Text, nullable=True)
    word_timestamps_json: Mapped[list | dict | None] = mapped_column(JSONB, nullable=True)

    status: Mapped[str] = mapped_column(sa.String(24), nullable=False, server_default="started", index=True)
    failure_code: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    final_score: Mapped[float | None] = mapped_column(sa.Float, nullable=True)
    passed: Mapped[bool | None] = mapped_column(sa.Boolean, nullable=True)
    criteria_snapshot_json: Mapped[list] = mapped_column(JSONB, nullable=False, server_default="[]")

    created_at: Mapped[datetime.datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    )
    completed_at: Mapped[datetime.datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)

    __mapper_args__ = {"eager_defaults": True}


class CommunicationCriterionResult(Base):
    """Evidence-backed score for a single criterion in an assessment attempt."""

    __tablename__ = "communication_criterion_result"
    __table_args__ = (
        sa.UniqueConstraint("attempt_id", "criterion_id", name="uq_communication_result_attempt_criterion"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement="auto")
    attempt_id: Mapped[int] = mapped_column(
        sa.ForeignKey("communication_assessment_attempt.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    criterion_id: Mapped[int] = mapped_column(
        sa.ForeignKey("communication_unit_criterion.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    criterion_key: Mapped[str] = mapped_column(sa.String(64), nullable=False, index=True)
    weight_snapshot: Mapped[float] = mapped_column(sa.Float, nullable=False)
    raw_value_json: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default="{}")
    score: Mapped[float] = mapped_column(sa.Float, nullable=False)
    weighted_score: Mapped[float] = mapped_column(sa.Float, nullable=False)
    feedback: Mapped[str] = mapped_column(sa.Text, nullable=False, server_default="")
    evaluator_version: Mapped[str] = mapped_column(sa.String(32), nullable=False, server_default="v1")

    created_at: Mapped[datetime.datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    )

    __mapper_args__ = {"eager_defaults": True}
