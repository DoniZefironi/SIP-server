from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import CallOutputSettings

_SETTINGS_ID = 1


async def call_outputs_enabled(session: AsyncSession, *, lock: bool = False) -> bool:
    statement = select(CallOutputSettings.enabled).where(CallOutputSettings.id == _SETTINGS_ID)
    if lock:
        # Разрешение действует до конца операции. Выключатель ждёт уже начатые запросы.
        statement = statement.with_for_update(read=True)
    return await session.scalar(statement) is True


async def set_call_outputs_enabled(session: AsyncSession, enabled: bool) -> None:
    statement = insert(CallOutputSettings).values(id=_SETTINGS_ID, enabled=enabled)
    await session.execute(statement.on_conflict_do_update(
        index_elements=[CallOutputSettings.id], set_={"enabled": statement.excluded.enabled},
    ))
    await session.commit()
