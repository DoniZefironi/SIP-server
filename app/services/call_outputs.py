from enum import StrEnum

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import CallOutputSettings

_SETTINGS_ID = 1


class BitrixContent(StrEnum):
    SUMMARY = "summary"
    TRANSCRIPT = "transcript"


async def read_call_output_settings(
    session: AsyncSession, *, lock: bool = False,
) -> CallOutputSettings:
    statement = select(CallOutputSettings).where(CallOutputSettings.id == _SETTINGS_ID)
    if lock:
        # Разрешение действует до конца операции. Выключатель ждёт уже начатые запросы.
        statement = statement.with_for_update(read=True)
    result = await session.scalar(statement)
    if result is None:
        return CallOutputSettings(
            id=_SETTINGS_ID, summary_enabled=False, bitrix_enabled=False,
            bitrix_content=BitrixContent.SUMMARY,
        )
    return result


async def update_call_outputs(
    session: AsyncSession, changes: dict[str, bool | str],
) -> CallOutputSettings:
    defaults = {"summary_enabled": False, "bitrix_enabled": False, "bitrix_content": "summary"}
    statement = insert(CallOutputSettings).values(id=_SETTINGS_ID, **(defaults | changes))
    result = (await session.scalars(statement.on_conflict_do_update(
        index_elements=[CallOutputSettings.id],
        set_={key: statement.excluded[key] for key in changes},
    ).returning(CallOutputSettings))).one()
    await session.commit()
    return result
