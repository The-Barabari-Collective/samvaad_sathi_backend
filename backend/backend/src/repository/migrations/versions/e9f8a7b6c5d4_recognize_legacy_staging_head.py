"""Recognize the legacy external database head.

Revision ID: e9f8a7b6c5d4
Revises: None

The shared database contains this revision alongside the repository's normal
head, but the migration that originally introduced the marker is unavailable.
The schema-drift check confirms that no model tables or columns predating the
English Communication feature are missing, so this compatibility revision has
no schema operations.
"""

from collections.abc import Sequence

revision: str = "e9f8a7b6c5d4"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
