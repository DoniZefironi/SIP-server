from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db.session import get_session
from app.services.monitoring import (
    QueueIssueKind,
    QueueItemsPage,
    SystemStatus,
    collect_system_status,
    list_queue_items,
)

router = APIRouter(prefix="/system", tags=["system"])


@router.get("/status")
async def system_status(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> SystemStatus:
    """Подробное состояние сервиса: БД, AMI, SIP-транки, воркеры, диск и очереди."""
    return await collect_system_status(request.app, get_settings(), session)


@router.get("/queues/{kind}")
async def system_queue_items(
    kind: QueueIssueKind,
    session: Annotated[AsyncSession, Depends(get_session)],
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> QueueItemsPage:
    """Список звонков/задач в выбранной очереди или с ошибкой обработки."""
    return await list_queue_items(session, kind, get_settings(), limit=limit, offset=offset)
