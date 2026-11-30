"""Общий выключатель выжимок и доставки звонков в Bitrix24."""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0015"
down_revision: str | None = "0014"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    settings = op.create_table(
        "call_output_settings",
        sa.Column("id", sa.SmallInteger(), primary_key=True, autoincrement=False),
        sa.Column("enabled", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.CheckConstraint("id = 1", name="ck_call_output_settings_singleton"),
    )
    op.bulk_insert(settings, [{"id": 1, "enabled": True}])


def downgrade() -> None:
    op.drop_table("call_output_settings")
