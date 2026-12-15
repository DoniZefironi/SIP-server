"""Кеш метаданных записей и источник записи в calls + GIN-индекс телефонов контактов."""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0021"
down_revision: str | None = "0020"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("calls", sa.Column("recording_source", sa.String(16), nullable=True))
    op.add_column("calls", sa.Column("has_recording", sa.Boolean(), nullable=True))
    op.add_column("calls", sa.Column("has_message", sa.Boolean(), nullable=True))
    op.add_column("calls", sa.Column("recording_duration_seconds", sa.Integer(), nullable=True))
    op.execute("""
        UPDATE calls AS c
        SET recording_source = left(ev.source, 16)
        FROM (
            SELECT DISTINCT ON (linkedid)
                linkedid,
                payload->>'Source' AS source
            FROM call_events
            WHERE event = 'UserEvent'
              AND payload->>'UserEvent' = 'SavtRecording'
              AND payload->>'Source' IS NOT NULL
            ORDER BY linkedid, id DESC
        ) AS ev
        WHERE c.linkedid = ev.linkedid
          AND c.recording_source IS NULL
    """)
    op.create_index(
        "ix_bitrix_contacts_phones_gin",
        "bitrix_contacts",
        ["phones"],
        postgresql_using="gin",
    )


def downgrade() -> None:
    op.drop_index("ix_bitrix_contacts_phones_gin", table_name="bitrix_contacts")
    op.drop_column("calls", "recording_duration_seconds")
    op.drop_column("calls", "has_message")
    op.drop_column("calls", "has_recording")
    op.drop_column("calls", "recording_source")
