from collections.abc import AsyncIterator
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, StrictBool, computed_field, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.ami.client import AmiError
from app.db.session import get_session
from app.services.call_outputs import BitrixContent, read_call_output_settings, update_call_outputs
from app.services.telephony_settings import StationSettings, TelephonySettings, VoiceBotMode

router = APIRouter(prefix="/settings", tags=["settings"])


class Holidays(BaseModel):
    dates: list[date]


class LegacyEnabledSetting(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: StrictBool


class VoiceBotUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: VoiceBotMode


class VoiceBotSettings(VoiceBotUpdate):
    @computed_field
    @property
    def enabled(self) -> bool:
        return self.mode != VoiceBotMode.OFF


class CallOutputSettings(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    summary_enabled: bool
    bitrix_enabled: bool
    bitrix_content: BitrixContent

    @computed_field
    @property
    def enabled(self) -> bool:
        return self.summary_enabled and self.bitrix_enabled


class CallOutputUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    summary_enabled: StrictBool | None = None
    bitrix_enabled: StrictBool | None = None
    bitrix_content: BitrixContent | None = None

    @model_validator(mode="after")
    def require_changes(self) -> "CallOutputUpdate":
        fields = self.model_fields_set
        if not fields or any(getattr(self, key) is None for key in fields):
            raise ValueError("Укажите хотя бы одну настройку без null")
        return self


async def _station(request: Request) -> AsyncIterator[StationSettings]:
    station: StationSettings | None = request.app.state.station_settings
    if station is None:
        raise HTTPException(503, "Связь с Asterisk недоступна")
    try:
        yield station
    except (AmiError, TimeoutError, OSError):
        raise HTTPException(503, "Asterisk не подтвердил операцию с настройками") from None


Station = Annotated[StationSettings, Depends(_station)]
Database = Annotated[AsyncSession, Depends(get_session)]


@router.get("/telephony")
async def read_settings(station: Station) -> TelephonySettings:
    """Действующие общие настройки входящих звонков в часовом поясе Europe/Minsk."""
    return await station.read()


@router.put("/telephony")
async def save_settings(settings: TelephonySettings, station: Station) -> TelephonySettings:
    """Применить общие настройки одним изменением AstDB."""
    return await station.save(settings)


@router.get("/voice-bot")
async def read_voice_bot(station: Station) -> VoiceBotSettings:
    """Прочитать режим Аси."""
    return VoiceBotSettings(mode=await station.voice_bot_mode())


@router.put("/voice-bot")
async def save_voice_bot(
    settings: VoiceBotUpdate | LegacyEnabledSetting, station: Station,
) -> VoiceBotSettings:
    """Применить режим Аси для новых звонков."""
    if isinstance(settings, LegacyEnabledSetting):
        mode = VoiceBotMode.ALWAYS if settings.enabled else VoiceBotMode.OFF
    else:
        mode = settings.mode
    await station.set_voice_bot_mode(mode)
    return VoiceBotSettings(mode=mode)


@router.get("/call-outputs")
async def read_call_outputs(session: Database) -> CallOutputSettings:
    """Прочитать настройки выжимок и отправки звонков в Bitrix24."""
    return CallOutputSettings.model_validate(await read_call_output_settings(session))


@router.put("/call-outputs")
async def save_call_outputs(
    settings: CallOutputUpdate | LegacyEnabledSetting, session: Database,
) -> CallOutputSettings:
    """Изменить одну или несколько настроек выжимок и доставки звонков."""
    if isinstance(settings, LegacyEnabledSetting):
        changes = {"summary_enabled": settings.enabled, "bitrix_enabled": settings.enabled}
    else:
        changes = settings.model_dump(exclude_none=True)
    return CallOutputSettings.model_validate(await update_call_outputs(session, changes))


@router.get("/holidays")
async def holidays(station: Station) -> Holidays:
    """Даты, в которые входящие идут по сценарию нерабочего времени."""
    return Holidays(dates=await station.holidays())


@router.put("/holidays/{day}", status_code=204)
async def add_holiday(day: date, station: Station) -> None:
    await station.add_holiday(day)


@router.delete("/holidays/{day}", status_code=204)
async def delete_holiday(day: date, station: Station) -> None:
    await station.delete_holiday(day)
