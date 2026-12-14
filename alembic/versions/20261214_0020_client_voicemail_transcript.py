"""Расшифровывать полную версию голосового только по дорожке клиента."""

from collections.abc import Sequence

from alembic import op

revision: str = "0020"
down_revision: str | None = "0019"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint("ck_recording_jobs_audio_kind", "recording_jobs", type_="check")
    op.create_check_constraint(
        "ck_recording_jobs_audio_kind",
        "recording_jobs",
        "audio_kind IN ('mix', 'message', 'fullmsg', 'client')",
    )
    op.execute("""
        UPDATE recording_jobs
        SET transcript = NULL,
            full_transcript = NULL,
            dialogue_channels = false,
            transcription_status = 'pending',
            next_attempt_at = now(),
            operation_id = NULL,
            retry_count = 0,
            last_error = NULL,
            summary_status = CASE
                WHEN bitrix_routing_status IN ('pending', 'skipped') THEN 'pending'
                ELSE summary_status
            END,
            summary = CASE
                WHEN bitrix_routing_status IN ('pending', 'skipped') THEN NULL
                ELSE summary
            END,
            summary_next_attempt_at = CASE
                WHEN bitrix_routing_status IN ('pending', 'skipped') THEN now()
                ELSE summary_next_attempt_at
            END,
            summary_retry_count = CASE
                WHEN bitrix_routing_status IN ('pending', 'skipped') THEN 0
                ELSE summary_retry_count
            END,
            summary_error = CASE
                WHEN bitrix_routing_status IN ('pending', 'skipped') THEN NULL
                ELSE summary_error
            END
        WHERE audio_kind = 'fullmsg'
          AND full_transcript IS NULL
          AND transcription_status = 'completed'
    """)
    op.execute("""
        UPDATE recording_jobs
        SET full_transcript = NULL,
            dialogue_channels = false,
            transcription_status = 'pending',
            next_attempt_at = now(),
            operation_id = NULL,
            retry_count = 0,
            last_error = NULL
        WHERE audio_kind = 'fullmsg'
          AND full_transcript IS NOT NULL
    """)
    op.execute("""
        UPDATE recording_jobs AS job
        SET audio_kind = 'client',
            transcript = NULL,
            dialogue_channels = false,
            transcription_status = 'pending',
            next_attempt_at = now(),
            operation_id = NULL,
            retry_count = 0,
            last_error = NULL,
            summary_status = 'pending',
            summary = NULL,
            summary_next_attempt_at = now(),
            summary_retry_count = 0,
            summary_error = NULL
        FROM calls AS c
        WHERE c.id = job.call_id
          AND job.audio_kind = 'mix'
          AND job.bitrix_routing_status = 'skipped'
          AND c.bot_started_at IS NULL
          AND c.answered_at IS NULL
          AND EXISTS (
              SELECT 1
              FROM call_events AS e
              WHERE e.linkedid = c.linkedid
                AND e.event = 'UserEvent'
                AND e.payload->>'UserEvent' = 'SavtRecording'
                AND e.payload->>'Source' = 'afterhours'
                AND e.payload->>'File' = c.recording
          )
    """)


def downgrade() -> None:
    op.execute("UPDATE recording_jobs SET audio_kind = 'mix' WHERE audio_kind = 'client'")
    op.drop_constraint("ck_recording_jobs_audio_kind", "recording_jobs", type_="check")
    op.create_check_constraint(
        "ck_recording_jobs_audio_kind",
        "recording_jobs",
        "audio_kind IN ('mix', 'message', 'fullmsg')",
    )
