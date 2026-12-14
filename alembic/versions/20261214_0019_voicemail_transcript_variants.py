"""Хранить текст голосового и полного звонка отдельно."""

import sqlalchemy as sa

from alembic import op

revision = "0019"
down_revision = "0018"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("recording_jobs", sa.Column("full_transcript", sa.Text()))
    op.execute("""
        UPDATE recording_jobs
        SET full_transcript = CASE WHEN transcription_status = 'completed' THEN transcript END,
            transcript = NULL, transcription_status = 'pending', next_attempt_at = now(),
            operation_id = NULL, retry_count = 0, last_error = NULL
        WHERE audio_kind = 'fullmsg'
    """)


def downgrade() -> None:
    op.execute("""
        UPDATE recording_jobs
        SET transcript = full_transcript, transcription_status = 'completed'
        WHERE audio_kind = 'fullmsg' AND full_transcript IS NOT NULL
    """)
    op.drop_column("recording_jobs", "full_transcript")
