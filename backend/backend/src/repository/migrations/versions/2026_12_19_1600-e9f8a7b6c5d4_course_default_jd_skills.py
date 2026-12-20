"""Add required_skills and preferred_skills to bulk_ats_course_default_jd.

Revision ID: e9f8a7b6c5d4
Revises: d8e7f6a5b4c3
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "e9f8a7b6c5d4"
down_revision: str | None = "d8e7f6a5b4c3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "bulk_ats_course_default_jd",
        sa.Column("required_skills", JSONB(), nullable=True),
    )
    op.add_column(
        "bulk_ats_course_default_jd",
        sa.Column("preferred_skills", JSONB(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("bulk_ats_course_default_jd", "preferred_skills")
    op.drop_column("bulk_ats_course_default_jd", "required_skills")
