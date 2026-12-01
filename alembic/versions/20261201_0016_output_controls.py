"""Раздельные настройки выжимок и доставки. Части диалога в Bitrix24."""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0016"
down_revision: str | None = "0015"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    settings = "call_output_settings"
    op.alter_column(settings, "enabled", new_column_name="summary_enabled")
    op.add_column(settings, sa.Column("bitrix_enabled", sa.Boolean(), nullable=False,
                                      server_default=sa.true()))
    op.add_column(settings, sa.Column("bitrix_content", sa.String(10), nullable=False,
                                      server_default="summary"))
    op.execute("UPDATE call_output_settings SET bitrix_enabled = summary_enabled")
    op.create_check_constraint(
        "ck_call_output_settings_content", settings, "bitrix_content IN ('summary', 'transcript')",
    )

    deliveries = "bitrix_deliveries"
    op.add_column(deliveries, sa.Column("part", sa.Integer(), nullable=False, server_default="1"))
    op.add_column(deliveries, sa.Column("parts", sa.Integer(), nullable=False, server_default="1"))
    op.add_column(deliveries, sa.Column("transcript_part", sa.Text()))
    op.drop_constraint("bitrix_deliveries_pkey", deliveries, type_="primary")
    op.create_primary_key("bitrix_deliveries_pkey", deliveries,
                          ["call_id", "destination", "target_id", "part"])
    op.create_check_constraint("ck_bitrix_deliveries_parts", deliveries, "part BETWEEN 1 AND parts")


def downgrade() -> None:
    deliveries = "bitrix_deliveries"
    op.execute("DELETE FROM bitrix_deliveries WHERE part > 1")
    # Старый воркер умеет отправлять только выжимки. Не подменяем ими незавершённый диалог.
    op.execute("UPDATE bitrix_deliveries SET status = 'failed' "
               "WHERE transcript_part IS NOT NULL AND status IN ('pending', 'sending')")
    op.drop_constraint("ck_bitrix_deliveries_parts", deliveries, type_="check")
    op.drop_constraint("bitrix_deliveries_pkey", deliveries, type_="primary")
    op.create_primary_key("bitrix_deliveries_pkey", deliveries,
                          ["call_id", "destination", "target_id"])
    for column in ("transcript_part", "parts", "part"):
        op.drop_column(deliveries, column)

    settings = "call_output_settings"
    op.execute(
        "UPDATE call_output_settings SET summary_enabled = summary_enabled AND bitrix_enabled"
    )
    op.drop_constraint("ck_call_output_settings_content", settings, type_="check")
    op.drop_column(settings, "bitrix_content")
    op.drop_column(settings, "bitrix_enabled")
    op.alter_column(settings, "summary_enabled", new_column_name="enabled")
