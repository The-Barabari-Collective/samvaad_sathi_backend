"""Create English Communication 5-table schema.

Revision ID: c9d8e7f6a5b4
Revises: d9e0f1a2b3c4, e9f8a7b6c5d4
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "c9d8e7f6a5b4"
down_revision: tuple[str, str] = ("d9e0f1a2b3c4", "e9f8a7b6c5d4")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "communication_unit",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("slug", sa.String(length=100), nullable=False),
        sa.Column("title", sa.String(length=160), nullable=False),
        sa.Column("intro_content", sa.Text(), server_default="", nullable=False),
        sa.Column("tips_json", JSONB(), server_default="[]", nullable=False),
        sa.Column("youtube_video_id", sa.String(length=20), nullable=True),
        sa.Column("video_required", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column("assessment_instructions", sa.Text(), server_default="", nullable=False),
        sa.Column("min_duration_sec", sa.Integer(), server_default="15", nullable=False),
        sa.Column("max_duration_sec", sa.Integer(), server_default="120", nullable=False),
        sa.Column("passing_percentage", sa.Float(), server_default="60.0", nullable=False),
        sa.Column("status", sa.String(length=16), server_default="draft", nullable=False),
        sa.Column("created_by", sa.Integer(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("position >= 1 AND position <= 12", name="ck_communication_unit_position"),
        sa.CheckConstraint("status IN ('draft', 'published', 'archived')", name="ck_communication_unit_status"),
        sa.CheckConstraint("passing_percentage >= 0 AND passing_percentage <= 100", name="ck_communication_unit_pass_pct"),
        sa.CheckConstraint(
            "min_duration_sec >= 1 AND max_duration_sec >= min_duration_sec",
            name="ck_communication_unit_duration",
        ),
        sa.ForeignKeyConstraint(["created_by"], ["user.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("position", name="uq_communication_unit_position"),
        sa.UniqueConstraint("slug", name="uq_communication_unit_slug"),
    )
    op.create_index("ix_communication_unit_status", "communication_unit", ["status"], unique=False)

    op.create_table(
        "communication_unit_criterion",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("unit_id", sa.Integer(), nullable=False),
        sa.Column("criterion_key", sa.String(length=64), nullable=False),
        sa.Column("label", sa.String(length=120), nullable=False),
        sa.Column("method", sa.String(length=32), nullable=False),
        sa.Column("weight", sa.Float(), nullable=False),
        sa.Column("rubric_text", sa.Text(), server_default="", nullable=False),
        sa.Column("config_json", JSONB(), server_default="{}", nullable=False),
        sa.Column("sort_order", sa.Integer(), server_default="0", nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "method IN ('llm_rubric', 'formula_wpm', 'formula_pacing', 'formula_filler')",
            name="ck_communication_criterion_method",
        ),
        sa.CheckConstraint("weight > 0 AND weight <= 100", name="ck_communication_criterion_weight"),
        sa.ForeignKeyConstraint(["unit_id"], ["communication_unit.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_communication_unit_criterion_unit_id",
        "communication_unit_criterion",
        ["unit_id"],
        unique=False,
    )
    op.create_index(
        "ix_communication_unit_criterion_criterion_key",
        "communication_unit_criterion",
        ["criterion_key"],
        unique=False,
    )
    op.create_index(
        "ix_communication_unit_criterion_is_active",
        "communication_unit_criterion",
        ["is_active"],
        unique=False,
    )

    op.create_table(
        "communication_unit_progress",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("student_id", sa.Integer(), nullable=False),
        sa.Column("unit_id", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=32), server_default="locked", nullable=False),
        sa.Column("lesson_completed", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("assessment_passed", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("best_score", sa.Float(), nullable=True),
        sa.Column("unlocked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "status IN ('locked', 'not_started', 'in_progress', 'assessment_processing', 'completed')",
            name="ck_communication_progress_status",
        ),
        sa.ForeignKeyConstraint(["student_id"], ["user.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["unit_id"], ["communication_unit.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("student_id", "unit_id", name="uq_communication_progress_student_unit"),
    )
    op.create_index(
        "ix_communication_unit_progress_student_id",
        "communication_unit_progress",
        ["student_id"],
        unique=False,
    )
    op.create_index(
        "ix_communication_unit_progress_unit_id",
        "communication_unit_progress",
        ["unit_id"],
        unique=False,
    )

    op.create_table(
        "communication_assessment_attempt",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("student_id", sa.Integer(), nullable=False),
        sa.Column("unit_id", sa.Integer(), nullable=False),
        sa.Column("client_submission_id", sa.String(length=36), nullable=False),
        sa.Column("audio_object_key", sa.String(length=512), nullable=True),
        sa.Column("duration_seconds", sa.Float(), nullable=True),
        sa.Column("transcript", sa.Text(), nullable=True),
        sa.Column("word_timestamps_json", JSONB(), nullable=True),
        sa.Column("status", sa.String(length=24), server_default="started", nullable=False),
        sa.Column("failure_code", sa.String(length=64), nullable=True),
        sa.Column("final_score", sa.Float(), nullable=True),
        sa.Column("passed", sa.Boolean(), nullable=True),
        sa.Column("criteria_snapshot_json", JSONB(), server_default="[]", nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('started', 'audio_uploaded', 'submitted', 'processing', 'scored', 'failed')",
            name="ck_communication_attempt_status",
        ),
        sa.ForeignKeyConstraint(["student_id"], ["user.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["unit_id"], ["communication_unit.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "student_id",
            "client_submission_id",
            name="uq_communication_attempt_student_submission",
        ),
    )
    op.create_index(
        "ix_communication_assessment_attempt_student_id",
        "communication_assessment_attempt",
        ["student_id"],
        unique=False,
    )
    op.create_index(
        "ix_communication_assessment_attempt_unit_id",
        "communication_assessment_attempt",
        ["unit_id"],
        unique=False,
    )
    op.create_index(
        "ix_communication_assessment_attempt_status",
        "communication_assessment_attempt",
        ["status"],
        unique=False,
    )

    op.create_table(
        "communication_criterion_result",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("attempt_id", sa.Integer(), nullable=False),
        sa.Column("criterion_id", sa.Integer(), nullable=False),
        sa.Column("criterion_key", sa.String(length=64), nullable=False),
        sa.Column("weight_snapshot", sa.Float(), nullable=False),
        sa.Column("raw_value_json", JSONB(), server_default="{}", nullable=False),
        sa.Column("score", sa.Float(), nullable=False),
        sa.Column("weighted_score", sa.Float(), nullable=False),
        sa.Column("feedback", sa.Text(), server_default="", nullable=False),
        sa.Column("evaluator_version", sa.String(length=32), server_default="v1", nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["attempt_id"], ["communication_assessment_attempt.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["criterion_id"], ["communication_unit_criterion.id"], ondelete="RESTRICT"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "attempt_id",
            "criterion_id",
            name="uq_communication_result_attempt_criterion",
        ),
    )
    op.create_index(
        "ix_communication_criterion_result_attempt_id",
        "communication_criterion_result",
        ["attempt_id"],
        unique=False,
    )
    op.create_index(
        "ix_communication_criterion_result_criterion_id",
        "communication_criterion_result",
        ["criterion_id"],
        unique=False,
    )
    op.create_index(
        "ix_communication_criterion_result_criterion_key",
        "communication_criterion_result",
        ["criterion_key"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_table("communication_criterion_result")
    op.drop_table("communication_assessment_attempt")
    op.drop_table("communication_unit_progress")
    op.drop_table("communication_unit_criterion")
    op.drop_table("communication_unit")
