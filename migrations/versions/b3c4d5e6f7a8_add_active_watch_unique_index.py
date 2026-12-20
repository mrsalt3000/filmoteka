"""add unique partial index for active watch events

Revision ID: b3c4d5e6f7a8
Revises: f1a2b3c4d5e6
Create Date: 2026-12-20 22:00:00.000000
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b3c4d5e6f7a8"
down_revision: str | None = "f1a2b3c4d5e6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Keep the earliest active event per (user, media); older duplicates are
    # marked finished so the unique partial index can be created safely.
    op.execute(
        """
        WITH ranked AS (
            SELECT id,
                   row_number() OVER (
                       PARTITION BY user_id, media_file_id ORDER BY id
                   ) AS rn
            FROM watch_events
            WHERE finished = false
        )
        UPDATE watch_events
        SET finished = true
        WHERE id IN (SELECT id FROM ranked WHERE rn > 1)
        """
    )
    op.create_index(
        "uq_watch_events_active_user_media",
        "watch_events",
        ["user_id", "media_file_id"],
        unique=True,
        postgresql_where=sa.text("finished = false"),
    )


def downgrade() -> None:
    op.drop_index(
        "uq_watch_events_active_user_media", table_name="watch_events"
    )
