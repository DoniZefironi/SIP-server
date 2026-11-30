from collections.abc import AsyncIterator
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, StrictBool
from sqlalchemy.ext.asyncio import AsyncSession

from app.ami.client import AmiError
from app.db.session import get_session
from app.services.call_outputs import call_outputs_enabled, set_call_outputs_enabled
from app.services.telephony_settings import StationSettings, TelephonySettings

router = APIRouter(prefix="/settings", tags=["settings"])


class Holidays(BaseModel):
    dates: list[date]


class VoiceBotSettings(BaseModel):
    enabled: StrictBool


class CallOutputSettings(BaseModel):
    enabled: StrictBool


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
    """Прочитать общий выключатель Аси."""
    return VoiceBotSettings(enabled=await station.voice_bot_enabled())


@router.put("/voice-bot")
async def save_voice_bot(settings: VoiceBotSettings, station: Station) -> VoiceBotSettings:
    """Применить общий выключатель Аси для новых звонков."""
    await station.set_voice_bot_enabled(settings.enabled)
    return settings


@router.get("/call-outputs")
async def read_call_outputs(session: Database) -> CallOutputSettings:
    """Прочитать общий выключатель выжимок и доставки звонков в Bitrix24."""
    return CallOutputSettings(enabled=await call_outputs_enabled(session))


@router.put("/call-outputs")
async def save_call_outputs(settings: CallOutputSettings, session: Database) -> CallOutputSettings:
    """Приостановить или возобновить выжимки и доставку звонков в Bitrix24."""
    await set_call_outputs_enabled(session, settings.enabled)
    return settings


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
