from typing import Annotated

from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db.session import get_session
from app.services.monitoring import SystemStatus, collect_system_status

router = APIRouter(prefix="/system", tags=["system"])


@router.get("/status")
async def system_status(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> SystemStatus:
    """Подробное состояние сервиса: БД, AMI, SIP-транки, воркеры, диск и очереди."""
    return await collect_system_status(request.app, get_settings(), session)
