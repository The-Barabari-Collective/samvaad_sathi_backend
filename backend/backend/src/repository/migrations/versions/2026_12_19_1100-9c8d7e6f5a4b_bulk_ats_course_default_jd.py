"""Add per-course default JD and JD change request tables for Bulk ATS.

Revision ID: 9c8d7e6f5a4b
Revises: f3c4d5e6a7b8
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "9c8d7e6f5a4b"
down_revision: str | None = "f3c4d5e6a7b8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "bulk_ats_course_default_jd",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("course_id", sa.String(length=128), nullable=False),
        sa.Column("course_name", sa.String(length=200), nullable=True),
        sa.Column("job_description", sa.Text(), nullable=False),
        sa.Column("filename", sa.String(length=255), nullable=True),
        sa.Column("updated_by", sa.Integer(), nullable=True),
        sa.Column("updated_by_name", sa.String(length=160), nullable=True),
        sa.Column("updated_by_email", sa.String(length=320), nullable=True),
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
        sa.ForeignKeyConstraint(["updated_by"], ["user.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("course_id"),
    )
    op.create_index(
        "ix_bulk_ats_course_default_jd_course_id",
        "bulk_ats_course_default_jd",
        ["course_id"],
        unique=True,
    )
    op.create_index(
        "ix_bulk_ats_course_default_jd_updated_by",
        "bulk_ats_course_default_jd",
        ["updated_by"],
    )

    op.create_table(
        "bulk_ats_course_jd_request",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("course_id", sa.String(length=128), nullable=False),
        sa.Column("course_name", sa.String(length=200), nullable=True),
        sa.Column("requested_by", sa.Integer(), nullable=True),
        sa.Column("requested_by_name", sa.String(length=160), nullable=False),
        sa.Column("requested_by_email", sa.String(length=320), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("proposed_description", sa.Text(), nullable=True),
        sa.Column(
            "status",
            sa.String(length=24),
            server_default="pending",
            nullable=False,
        ),
        sa.Column("resolved_by", sa.Integer(), nullable=True),
        sa.Column("resolved_by_name", sa.String(length=160), nullable=True),
        sa.Column("resolution_note", sa.Text(), nullable=True),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["requested_by"], ["user.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["resolved_by"], ["user.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_bulk_ats_course_jd_request_course_id",
        "bulk_ats_course_jd_request",
        ["course_id"],
    )
    op.create_index(
        "ix_bulk_ats_course_jd_request_requested_by",
        "bulk_ats_course_jd_request",
        ["requested_by"],
    )
    op.create_index(
        "ix_bulk_ats_course_jd_request_status",
        "bulk_ats_course_jd_request",
        ["status"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_bulk_ats_course_jd_request_status",
        table_name="bulk_ats_course_jd_request",
    )
    op.drop_index(
        "ix_bulk_ats_course_jd_request_requested_by",
        table_name="bulk_ats_course_jd_request",
    )
    op.drop_index(
        "ix_bulk_ats_course_jd_request_course_id",
        table_name="bulk_ats_course_jd_request",
    )
    op.drop_table("bulk_ats_course_jd_request")

    op.drop_index(
        "ix_bulk_ats_course_default_jd_updated_by",
        table_name="bulk_ats_course_default_jd",
    )
    op.drop_index(
        "ix_bulk_ats_course_default_jd_course_id",
        table_name="bulk_ats_course_default_jd",
    )
    op.drop_table("bulk_ats_course_default_jd")
