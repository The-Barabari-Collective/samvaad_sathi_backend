"""Allow program_staff in user.role check constraint.

Revision ID: d9e0f1a2b3c4
Revises: c8d9e0f1a2b3
Create Date: 2026-12-15 10:35:00
"""

from __future__ import annotations

from alembic import op

revision = "d9e0f1a2b3c4"
down_revision = "c8d9e0f1a2b3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute('ALTER TABLE "user" DROP CONSTRAINT IF EXISTS chk_user_role')
    op.create_check_constraint(
        "chk_user_role",
        "user",
        "role IS NULL OR role IN ('admin', 'recruiter', 'placement_staff', 'program_staff')",
    )


def downgrade() -> None:
    op.execute('ALTER TABLE "user" DROP CONSTRAINT IF EXISTS chk_user_role')
    op.create_check_constraint(
        "chk_user_role",
        "user",
        "role IS NULL OR role IN ('admin', 'recruiter', 'placement_staff')",
    )
