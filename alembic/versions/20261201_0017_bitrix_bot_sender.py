"""Отправитель личного сообщения Bitrix24."""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0017"
down_revision: str | None = "0016"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("bitrix_deliveries", sa.Column("sender_bot_id", sa.BigInteger()))


def downgrade() -> None:
    op.execute(
        "UPDATE bitrix_deliveries SET status = 'uncertain', "
        "last_error = 'Проверьте диалог сотрудника с ботом Bitrix24' "
        "WHERE sender_bot_id IS NOT NULL AND status = 'sending'"
    )
    op.drop_column("bitrix_deliveries", "sender_bot_id")
