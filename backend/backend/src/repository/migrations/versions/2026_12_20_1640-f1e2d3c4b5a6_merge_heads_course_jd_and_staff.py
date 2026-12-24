"""Merge Alembic heads (course default JD + program staff role).

Revision ID: f1e2d3c4b5a6
Revises: e9f8a7b6c5d4, d9e0f1a2b3c4
"""

from collections.abc import Sequence

revision: str = "f1e2d3c4b5a6"
down_revision: tuple[str, str] = ("e9f8a7b6c5d4", "d9e0f1a2b3c4")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
