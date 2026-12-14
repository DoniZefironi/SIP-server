"""Использовать общую запись для расшифровки голосового сообщения."""

from alembic import op

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_constraint("ck_recording_jobs_audio_kind", "recording_jobs", type_="check")
    op.create_check_constraint(
        "ck_recording_jobs_audio_kind", "recording_jobs",
        "audio_kind IN ('mix', 'message', 'fullmsg')",
    )


def downgrade() -> None:
    op.execute("UPDATE recording_jobs SET audio_kind = 'message' WHERE audio_kind = 'fullmsg'")
    op.drop_constraint("ck_recording_jobs_audio_kind", "recording_jobs", type_="check")
    op.create_check_constraint(
        "ck_recording_jobs_audio_kind", "recording_jobs", "audio_kind IN ('mix', 'message')",
    )
