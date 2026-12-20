"""Add soft delete columns (deleted_at, deleted_by) to bulk_ats_batch.

Revision ID: d8e7f6a5b4c3
Revises: 9c8d7e6f5a4b
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d8e7f6a5b4c3"
down_revision: str | None = "9c8d7e6f5a4b"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "bulk_ats_batch",
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "bulk_ats_batch",
        sa.Column("deleted_by", sa.Integer(), nullable=True),
    )
    op.create_foreign_key(
        "fk_bulk_ats_batch_deleted_by_user",
        "bulk_ats_batch",
        "user",
        ["deleted_by"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(
        "ix_bulk_ats_batch_deleted_at",
        "bulk_ats_batch",
        ["deleted_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_bulk_ats_batch_deleted_at", table_name="bulk_ats_batch")
    op.drop_constraint(
        "fk_bulk_ats_batch_deleted_by_user",
        "bulk_ats_batch",
        type_="foreignkey",
    )
    op.drop_column("bulk_ats_batch", "deleted_by")
    op.drop_column("bulk_ats_batch", "deleted_at")
