"""Add course and batch scoping columns to bulk_ats_batch and user.

Revision ID: c8d9e0f1a2b3
Revises: a7b8c9d0e1f2
Create Date: 2026-12-13 22:15:00
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "c8d9e0f1a2b3"
down_revision = "a7b8c9d0e1f2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "bulk_ats_batch",
        sa.Column("course_id", sa.String(length=128), nullable=True),
    )
    op.add_column(
        "bulk_ats_batch",
        sa.Column("cohort_id", sa.Integer(), nullable=True),
    )
    op.add_column(
        "bulk_ats_batch",
        sa.Column("course_name", sa.String(length=200), nullable=True),
    )
    op.add_column(
        "bulk_ats_batch",
        sa.Column("cohort_name", sa.String(length=200), nullable=True),
    )
    op.create_index(
        "ix_bulk_ats_batch_course_id",
        "bulk_ats_batch",
        ["course_id"],
        unique=False,
    )
    op.create_index(
        "ix_bulk_ats_batch_cohort_id",
        "bulk_ats_batch",
        ["cohort_id"],
        unique=False,
    )

    op.add_column(
        "user",
        sa.Column("bulk_ats_course_ids", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    op.add_column(
        "user",
        sa.Column("bulk_ats_cohort_ids", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("user", "bulk_ats_cohort_ids")
    op.drop_column("user", "bulk_ats_course_ids")

    op.drop_index("ix_bulk_ats_batch_cohort_id", table_name="bulk_ats_batch")
    op.drop_index("ix_bulk_ats_batch_course_id", table_name="bulk_ats_batch")
    op.drop_column("bulk_ats_batch", "cohort_name")
    op.drop_column("bulk_ats_batch", "course_name")
    op.drop_column("bulk_ats_batch", "cohort_id")
    op.drop_column("bulk_ats_batch", "course_id")
