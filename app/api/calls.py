import asyncio
import re
from collections import defaultdict
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from app.api.auth import manager
from app.api.settings import Station
from app.config import get_settings
from app.db.models import BitrixContact, BitrixDelivery, Call, CallEvent, RecordingJob
from app.db.session import get_session
from app.services.bitrix import Bitrix, BitrixError, positive_id
from app.services.call_export import load_export_records, render_export_json, render_export_txt
from app.services.call_history import (
    TAB_CONDITIONS,
    VOICEMAIL_LEFT,
    CallTab,
    call_count_columns,
    history_conditions,
)
from app.services.journal import Direction, Outcome
from app.services.phones import crm_phone_variants, normalize_phone
from app.services.recording_queue import (
    is_abandoned_after_bot,
    is_afterhours_recording,
    is_bot_only_recording,
)
from app.services.recordings import AudioKind, ready_recording, recording_info
from app.services.savtassist import CallObjectLookup
from app.services.summary_model import CallSummary

router = APIRouter(tags=["calls"])


class CallOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    started_at: datetime
    ended_at: datetime | None
    caller: str | None
    caller_raw: str | None
    sector: int | None
    sector_name: str | None
    sector_number: str | None
    sector_by_default: bool
    direction: Direction
    outcome: str | None
    bot_resolved: bool | None
    answered_by: str | None
    initiated_by: str | None
    employee_name: str | None
    employee_number: str | None
    wait_seconds: int | None
    talk_seconds: int | None
    has_recording: bool
    has_message: bool
    voicemail_left: bool


class DeliveryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    destination: str
    target_id: int
    target_name: str | None = None
    target_url: str | None = None
    part: int
    parts: int
    status: str
    external_id: int | None
    last_error: str | None


class BotEventOut(BaseModel):
    received_at: datetime
    stage: str
    endpoint: str | None
    http_status: int | None


class BotTurnOut(BaseModel):
    received_at: datetime
    endpoint: str
    stage: str | None = None
    heard: str | None = None
    question: str | None = None
    status: str
    reference: str | None = None
    reference_kind: str | None = None
    answer: str | None = None


class CallDetail(CallOut):
    caller_name: str | None = None
    object_lookup: CallObjectLookup | None
    bitrix_deal_name: str | None = None
    bitrix_deal_url: str | None = None
    bot_started_at: datetime | None
    bot_events: list[BotEventOut]
    bot_turns: list[BotTurnOut] = []
    transcription_status: str | None
    transcription_error: str | None
    transcript: str | None
    full_transcript: str | None = None
    full_transcription_status: str | None = None
    full_transcription_error: str | None = None
    summary_status: str | None
    summary_error: str | None
    summary: CallSummary | None
    bitrix_routing_status: str | None
    bitrix_skip_reason: Literal["bot_only"] | None
    bitrix_deliveries: list[DeliveryOut]


class CallPage(BaseModel):
    items: list[CallOut]
    total: int


class CallCounts(BaseModel):
    incoming: int
    outgoing: int
    missed: int
    missed_with_voicemail: int
    missed_without_voicemail: int


class ClientContact(BaseModel):
    id: int
    name: str
    url: str


class ClientContacts(BaseModel):
    items: list[ClientContact]


class CallerBlacklist(BaseModel):
    number: str | None
    blocked_keys: list[str]


class NotFoundOut(BaseModel):
    detail: str


_WAV_CONTENT = {"audio/wav": {"schema": {"type": "string", "format": "binary"}}}
_EMPLOYEE_NUMBER = re.compile(r"(?:PJSIP/)?(\+?[0-9]{1,15})(?:@[A-Za-z0-9_.-]+)?", re.I)
_LEGACY_STAFF_TURN = re.compile(r"(?m)^(\[\d+:\d{2}\]\s*)Сотрудник:")


def _to_out(call: Call, voicemail_left: bool, *, probe_disk: bool = False) -> CallOut:
    settings = get_settings()
    sector = call.sector
    employee = call.initiated_by or call.answered_by
    match = _EMPLOYEE_NUMBER.fullmatch(employee) if employee else None
    number = match[1] if match else None

    if call.ended_at is None:
        has_recording = False
        has_message = False
        recording_duration = None
    elif not probe_disk and call.has_recording is not None and call.has_message is not None:
        has_recording = call.has_recording
        has_message = call.has_message
        recording_duration = call.recording_duration_seconds
    else:
        recording = (
            recording_info(call, "mix", settings.recordings_dir) if call.recording else None
        )
        has_recording = recording is not None
        recording_duration = recording.duration_seconds if recording is not None else None
        has_message = (
            ready_recording(call, "message", settings.recordings_dir) is not None
            if call.message_file else False
        )

    talk_seconds = call.talk_seconds
    if talk_seconds is None and call.outcome == Outcome.BOT_ANSWERED and call.ended_at is not None:
        talk_seconds = (
            recording_duration if recording_duration is not None
            else max(0, int((call.ended_at - call.started_at).total_seconds()))
        )
    return CallOut.model_validate(
        {
            **{f: getattr(call, f) for f in CallOut.model_fields if hasattr(call, f)},
            "sector_name": settings.sector_names.get(sector) if sector is not None else None,
            "sector_number": settings.sector_numbers.get(sector) if sector is not None else None,
            "employee_name": settings.employee_names.get(employee) if employee else None,
            "employee_number": (normalize_phone(number) or number) if number else None,
            "talk_seconds": talk_seconds,
            "has_recording": has_recording,
            "has_message": has_message,
            "voicemail_left": voicemail_left,
        }
    )


def _history_conditions(
    sector: Annotated[int | None, Query(ge=1, le=9)] = None,
    caller: str | None = None,
    q: Annotated[
        str | None, Query(max_length=200, description="Поиск по тексту расшифровки и выжимки")
    ] = None,
    date_from: datetime | None = None,
    date_to: datetime | None = None,
) -> list[ColumnElement[bool]]:
    return history_conditions(
        sector=sector, caller=caller, q=q, date_from=date_from, date_to=date_to,
    )


@router.get("/calls")
async def list_calls(
    session: Annotated[AsyncSession, Depends(get_session)],
    conditions: Annotated[list[ColumnElement[bool]], Depends(_history_conditions)],
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    outcome: Outcome | None = None,
    tab: CallTab | None = None,
    voicemail: Annotated[bool | None, Query(description="Фильтр пропущенных по голосовому")] = None,
) -> CallPage:
    """Журнал звонков, новые сверху. Время в UTC."""
    if voicemail is not None:
        if tab not in (None, CallTab.MISSED):
            raise HTTPException(422, "Фильтр голосовых сообщений применяется к пропущенным")
        tab = CallTab.MISSED
        conditions.append(VOICEMAIL_LEFT if voicemail else ~VOICEMAIL_LEFT)
    if tab is not None:
        conditions.append(TAB_CONDITIONS[tab])
    if outcome is not None:
        conditions.append(Call.outcome == outcome)

    total = await session.scalar(select(func.count()).select_from(Call).where(*conditions))
    rows = await session.execute(
        select(Call, VOICEMAIL_LEFT)
        .where(*conditions)
        .order_by(Call.id.desc())
        .limit(limit)
        .offset(offset)
    )
    calls = rows.all()
    items = await run_in_threadpool(
        lambda: [_to_out(call, voicemail_left) for call, voicemail_left in calls]
    )
    return CallPage(items=items, total=total or 0)


@router.get("/calls/counts")
async def count_calls(
    session: Annotated[AsyncSession, Depends(get_session)],
    conditions: Annotated[list[ColumnElement[bool]], Depends(_history_conditions)],
) -> CallCounts:
    """Счётчики вкладок за выбранный период с учётом отдела и номера клиента."""
    result = await session.execute(
        select(*call_count_columns()).select_from(Call).where(*conditions)
    )
    return CallCounts.model_validate(result.mappings().one())


def _export_response(
    records: list[dict], export_format: Literal["txt", "json"], stem: str,
) -> Response:
    if export_format == "json":
        body = render_export_json(records)
        media_type = "application/json; charset=utf-8"
        ext = "json"
    else:
        body = render_export_txt(records)
        media_type = "text/plain; charset=utf-8"
        ext = "txt"
    return Response(
        content=body,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{stem}.{ext}"'},
    )


def _parse_export_ids(raw: str) -> list[int]:
    tokens = [token.strip() for token in raw.split(",") if token.strip()]
    if not tokens or len(tokens) > 100 or any(not token.isdigit() for token in tokens):
        raise HTTPException(422, "Параметр ids должен содержать от 1 до 100 целых ID через запятую")
    ids = [int(token) for token in tokens]
    if any(call_id <= 0 for call_id in ids):
        raise HTTPException(422, "ID звонка должен быть положительным числом")
    return ids


@router.get("/calls/export")
async def export_calls(
    session: Annotated[AsyncSession, Depends(get_session)],
    conditions: Annotated[list[ColumnElement[bool]], Depends(_history_conditions)],
    format: Annotated[
        Literal["txt", "json"], Query(description="Формат файла: txt или json")
    ] = "txt",
    ids: Annotated[str | None, Query(description="Список ID звонков через запятую")] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    outcome: Outcome | None = None,
    tab: CallTab | None = None,
    voicemail: Annotated[bool | None, Query(description="Фильтр пропущенных по голосовому")] = None,
) -> Response:
    """Экспортировать выбранные или отфильтрованные диалоги звонков файлом."""
    if ids is not None:
        selected_ids = _parse_export_ids(ids)
        calls = (
            await session.scalars(
                select(Call).where(Call.id.in_(selected_ids)).order_by(Call.id.desc())
            )
        ).all()
    else:
        if voicemail is not None:
            if tab not in (None, CallTab.MISSED):
                raise HTTPException(422, "Фильтр голосовых сообщений применяется к пропущенным")
            tab = CallTab.MISSED
            conditions.append(VOICEMAIL_LEFT if voicemail else ~VOICEMAIL_LEFT)
        if tab is not None:
            conditions.append(TAB_CONDITIONS[tab])
        if outcome is not None:
            conditions.append(Call.outcome == outcome)
        calls = (
            await session.scalars(
                select(Call).where(*conditions).order_by(Call.id.desc()).limit(limit)
            )
        ).all()
    records = await load_export_records(session, calls, get_settings())
    return _export_response(records, format, "calls-export")


@router.get(
    "/calls/{call_id}/export",
    responses={404: {"model": NotFoundOut, "description": "Звонок не найден"}},
)
async def export_call(
    call_id: int,
    session: Annotated[AsyncSession, Depends(get_session)],
    format: Annotated[
        Literal["txt", "json"], Query(description="Формат файла: txt или json")
    ] = "txt",
) -> Response:
    """Экспортировать один диалог звонка (расшифровка, поиск объекта, диагностика Аси, Bitrix24)."""
    call = await session.get(Call, call_id)
    if call is None:
        raise HTTPException(404, "звонок не найден")
    records = await load_export_records(session, [call], get_settings())
    return _export_response(records, format, f"call-{call_id}")


@router.get(
    "/calls/{call_id}",
    responses={404: {"model": NotFoundOut, "description": "Звонок не найден"}},
)
async def get_call(
    call_id: int, request: Request, session: Annotated[AsyncSession, Depends(get_session)]
) -> CallDetail:
    call = await session.get(Call, call_id)
    if call is None:
        raise HTTPException(404, "звонок не найден")
    job = await session.get(RecordingJob, call_id)
    deliveries = []
    if job is not None:
        deliveries = (
            await session.scalars(
                select(BitrixDelivery)
                .where(BitrixDelivery.call_id == call_id)
                .order_by(BitrixDelivery.destination, BitrixDelivery.target_id, BitrixDelivery.part)
            )
        ).all()
    bot_events, bot_turns = (
        await _bot_diagnostics(call, session) if call.bot_started_at is not None else ([], [])
    )
    voicemail_left = job is not None and job.audio_kind in ("message", "fullmsg")
    transcript = job.transcript if job is not None else None
    has_full_variant = job is not None and job.audio_kind == "fullmsg"
    short_ready = has_full_variant and transcript is not None
    status = job.transcription_status if job is not None else None
    error = job.last_error if job is not None else None
    bot_only = job is not None and job.audio_kind == "mix" and is_bot_only_recording(call)
    if transcript and bot_only and call.answered_at is None:
        speaker = "Ася" if call.outcome == Outcome.BOT_ANSWERED else "Ася / АТС"
        transcript = _LEGACY_STAFF_TURN.sub(rf"\g<1>{speaker}:", transcript)
    details = await run_in_threadpool(lambda: _to_out(call, voicemail_left, probe_disk=True))
    lookup = CallObjectLookup.model_validate(call.object_lookup) if call.object_lookup else None
    deal_id = positive_id(lookup.match.bitrix_deal_id) if lookup and lookup.match else None
    bitrix: Bitrix | None = getattr(request.app.state, "bitrix", None)
    contact_ids = {
        delivery.target_id for delivery in deliveries if delivery.destination == "contact"
    }
    number = call.caller or normalize_phone(call.caller_raw)
    contacts = await _saved_contacts(session, contact_ids, number)
    callers = [contact.name for contact in contacts if number in contact.phones]
    target_names = await _delivery_target_names(bitrix, deliveries, contacts, deal_id)
    out_deliveries = []
    for delivery in deliveries:
        kind, id_ = delivery.destination, delivery.target_id
        item = DeliveryOut.model_validate(delivery)
        item.target_name = target_names.get((kind, id_))
        if bitrix is not None and kind != "chat":
            item.target_url = bitrix.card_url(kind, id_)
        out_deliveries.append(item)
    full_missing_completed = (
        has_full_variant and job.full_transcript is None and status == "completed"
    )
    return CallDetail(
        **details.model_dump(),
        caller_name=callers[0] if len(callers) == 1 else None,
        object_lookup=lookup,
        bitrix_deal_name=target_names.get(("deal", deal_id)) if deal_id is not None else None,
        bitrix_deal_url=bitrix.card_url("deal", deal_id) if bitrix and deal_id else None,
        bot_started_at=call.bot_started_at,
        bot_events=bot_events,
        bot_turns=bot_turns,
        transcription_status="completed" if short_ready else status,
        transcription_error=None if short_ready else error,
        transcript=transcript,
        full_transcript=job.full_transcript if has_full_variant else None,
        full_transcription_status=(
            (
                "completed" if job.full_transcript is not None
                else "failed" if full_missing_completed
                else status
            )
            if has_full_variant else None
        ),
        full_transcription_error=(
            "Полная расшифровка не была сохранена" if full_missing_completed
            else error if short_ready
            else None
        ),
        summary_status=job.summary_status if job is not None else None,
        summary_error=job.summary_error if job is not None else None,
        summary=job.summary if job is not None else None,
        bitrix_routing_status=job.bitrix_routing_status if job is not None else None,
        bitrix_skip_reason=(
            "bot_only"
            if bot_only and job.bitrix_routing_status == "skipped" and is_abandoned_after_bot(call)
            else None
        ),
        bitrix_deliveries=out_deliveries,
    )


async def _saved_contacts(
    session: AsyncSession, ids: set[int], number: str | None,
) -> Sequence[BitrixContact]:
    conditions = []
    if ids:
        conditions.append(BitrixContact.id.in_(ids))
    if number is not None:
        conditions.append(BitrixContact.phones.any_() == number)
    if not conditions:
        return []
    return (await session.scalars(select(BitrixContact).where(or_(*conditions)))).all()


async def _delivery_target_names(
    bitrix: Bitrix | None,
    deliveries: Sequence[BitrixDelivery],
    contacts: Sequence[BitrixContact],
    deal_id: int | None,
) -> dict[tuple[str, int], str]:
    names = {("contact", contact.id): contact.name for contact in contacts}
    if bitrix is None:
        return names
    missing: dict[str, set[int]] = defaultdict(set)
    for delivery in deliveries:
        kind, id_ = delivery.destination, delivery.target_id
        if (kind, id_) not in names:
            missing[kind].add(id_)
    if deal_id is not None:
        missing["deal"].add(deal_id)
    results = await asyncio.gather(*(
        bitrix.target_names(kind, ids) for kind, ids in missing.items()
    ))
    for kind, result in zip(missing, results, strict=True):
        names.update(((kind, id_), name) for id_, name in result.items())
    return names


async def _bot_diagnostics(
    call: Call, session: AsyncSession,
) -> tuple[list[BotEventOut], list[BotTurnOut]]:
    rows = await session.scalars(
        select(CallEvent)
        .where(
            CallEvent.linkedid == call.linkedid,
            or_(
                CallEvent.event == "SavtBotTurn",
                and_(
                    CallEvent.event == "UserEvent",
                    CallEvent.payload["UserEvent"].as_string() == "SavtBot",
                ),
            ),
        )
        .order_by(CallEvent.id.desc())
        .limit(100)
    )
    events: list[BotEventOut] = []
    turns: list[BotTurnOut] = []
    for event in reversed(rows.all()):
        payload = event.payload or {}
        if event.event == "SavtBotTurn":
            status = payload.get("status")
            if status:
                turns.append(BotTurnOut(
                    received_at=event.received_at,
                    endpoint=payload.get("endpoint") or "voice-turn",
                    stage=payload.get("stage"),
                    heard=payload.get("heard"),
                    question=payload.get("question"),
                    status=status,
                    reference=payload.get("reference"),
                    reference_kind=payload.get("reference_kind"),
                    answer=payload.get("answer"),
                ))
        else:
            stage = payload.get("Stage")
            if stage:
                status = payload.get("HTTPStatus", "")
                events.append(BotEventOut(
                    received_at=event.received_at,
                    stage=stage,
                    endpoint=payload.get("Endpoint"),
                    http_status=(
                        int(status) if re.fullmatch(r"[1-5][0-9]{2}", status) else None
                    ),
                ))
    return events[-50:], turns[-50:]


@router.post(
    "/calls/{call_id}/retranscribe-voicemail", status_code=204, dependencies=[Depends(manager)],
)
async def retranscribe_voicemail(
    call_id: int, session: Annotated[AsyncSession, Depends(get_session)],
) -> None:
    async with session.begin():
        call = await session.get(Call, call_id)
        if call is None:
            raise HTTPException(404, "Звонок не найден")
        has_full = is_afterhours_recording(call)
        job = await session.get(RecordingJob, call_id, with_for_update=True)
        if job is not None and job.audio_kind == "fullmsg" and job.full_transcript is not None:
            return
        if (
            not has_full or job is None or job.audio_kind not in ("message", "fullmsg")
            or not await run_in_threadpool(
                ready_recording, call, "client", get_settings().recordings_dir,
            )
        ):
            raise HTTPException(409, "Полная запись голосового сообщения недоступна")
        if job.transcription_status in ("submitting", "processing"):
            raise HTTPException(409, "Запись уже расшифровывается")
        job.audio_kind = "fullmsg"
        job.transcription_status = "pending"
        job.next_attempt_at = datetime.now(UTC)
        job.retry_count = 0
        job.last_error = None
        job.operation_id = None


@router.post(
    "/calls/{call_id}/retry-transcription", status_code=204, dependencies=[Depends(manager)],
)
async def retry_transcription(
    call_id: Annotated[int, Path(gt=0, lt=2**63)],
    session: Annotated[AsyncSession, Depends(get_session)],
    reset_text: Annotated[
        bool, Query(description="Сбросить сохранённый текст и перераспознать заново")
    ] = False,
) -> None:
    """Повторно поставить задачу расшифровки звонка в очередь."""
    async with session.begin():
        job = await session.get(RecordingJob, call_id, with_for_update=True)
        if job is None:
            raise HTTPException(404, "Задача расшифровки не найдена")
        if job.transcription_status in ("submitting", "processing"):
            raise HTTPException(409, "Запись уже расшифровывается")
        full_done = job.audio_kind != "fullmsg" or job.full_transcript is not None
        if reset_text or (job.transcription_status == "completed" and full_done):
            job.transcript = None
            job.full_transcript = None
            job.dialogue_channels = False
        job.transcription_status = "pending"
        job.next_attempt_at = datetime.now(UTC)
        job.retry_count = 0
        job.last_error = None
        job.operation_id = None


@router.post(
    "/calls/{call_id}/retry-summary", status_code=204, dependencies=[Depends(manager)],
)
async def retry_summary(
    call_id: Annotated[int, Path(gt=0, lt=2**63)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> None:
    """Повторно поставить составление выжимки по готовой расшифровке."""
    async with session.begin():
        job = await session.get(RecordingJob, call_id, with_for_update=True)
        if job is None:
            raise HTTPException(404, "Задача обработки записи не найдена")
        primary_ready = job.transcription_status == "completed" or (
            job.audio_kind == "fullmsg" and job.transcript is not None
        )
        if not primary_ready or not (job.transcript or "").strip():
            raise HTTPException(409, "Для выжимки нужна непустая готовая расшифровка")
        job.summary_status = "pending"
        job.summary_next_attempt_at = datetime.now(UTC)
        job.summary_retry_count = 0
        job.summary_error = None


@router.post(
    "/calls/{call_id}/retry-bitrix", status_code=204, dependencies=[Depends(manager)],
)
async def retry_bitrix(
    call_id: Annotated[int, Path(gt=0, lt=2**63)],
    session: Annotated[AsyncSession, Depends(get_session)],
    include_uncertain: Annotated[
        bool, Query(description="Повторить также доставки со статусом uncertain")
    ] = False,
) -> None:
    """Повторить сбойную маршрутизацию или отправку в Bitrix24."""
    async with session.begin():
        job = await session.get(RecordingJob, call_id, with_for_update=True)
        if job is None:
            raise HTTPException(404, "Задача обработки записи не найдена")
        statuses = ("failed", "uncertain") if include_uncertain else ("failed",)
        deliveries = (
            await session.scalars(
                select(BitrixDelivery)
                .where(
                    BitrixDelivery.call_id == call_id,
                    BitrixDelivery.status.in_(statuses),
                )
                .with_for_update()
            )
        ).all()
        now = datetime.now(UTC)
        retried = False
        if job.bitrix_routing_status == "failed":
            job.bitrix_routing_status = "pending"
            job.bitrix_route_due_at = now
            job.bitrix_route_attempts = 0
            retried = True
        for delivery in deliveries:
            delivery.status = "pending"
            delivery.next_attempt_at = now
            delivery.attempts = 0
            delivery.last_error = None
            retried = True
        if not retried:
            raise HTTPException(409, "Нет сбойных задач доставки Bitrix24 для повтора")


@router.get("/calls/{call_id}/blacklist", dependencies=[Depends(manager)])
async def get_caller_blacklist(
    call_id: int, station: Station, session: Annotated[AsyncSession, Depends(get_session)],
) -> CallerBlacklist:
    call = await session.get(Call, call_id)
    if call is None:
        raise HTTPException(404, "Звонок не найден")
    number = normalize_phone(call.caller or call.caller_raw)
    if number is None:
        return CallerBlacklist(number=None, blocked_keys=[])
    raw = call.caller_raw if normalize_phone(call.caller_raw) == number else None
    variants = {re.sub(r"[^0-9]", "", value) for value in crm_phone_variants(number, raw)}
    keys = [key for key in await station.blocked_numbers() if key in variants]
    return CallerBlacklist(number=number, blocked_keys=keys)


@router.get("/calls/{call_id}/contacts")
async def get_call_contacts(
    call_id: Annotated[int, Path(gt=0, lt=2**63)],
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> ClientContacts:
    """Карточки контактов Bitrix24 по номеру клиента из звонка."""
    async with session.begin():
        call = await session.get(Call, call_id)
        if call is None:
            raise HTTPException(404, "Звонок не найден")
        raw_number = normalize_phone(call.caller_raw)
        number = call.caller or raw_number
        raw = call.caller_raw if raw_number == number else None
    return await lookup_client_contacts(request, session, number, raw)


async def lookup_client_contacts(
    request: Request, session: AsyncSession, number: str | None, raw: str | None,
) -> ClientContacts:
    if not number:
        return ClientContacts(items=[])

    bitrix: Bitrix | None = getattr(request.app.state, "bitrix", None)
    if bitrix is None:
        raise HTTPException(503, "Не настроен поиск контактов Bitrix24")
    async with session.begin():
        cached = (await session.execute(
            select(BitrixContact.id, BitrixContact.name)
            .where(BitrixContact.phones.any_() == number)
            .order_by(BitrixContact.id)
        )).all()
    if cached:
        return ClientContacts(items=[
            ClientContact(id=row.id, name=row.name, url=bitrix.card_url("contact", row.id))
            for row in cached
        ])

    try:
        async with asyncio.timeout(8):
            ids = await bitrix.find_by_phone("contact", crm_phone_variants(number, raw))
            cards = await bitrix.caller_cards("contact", ids)
    except (BitrixError, TimeoutError):
        raise HTTPException(502, "Не удалось найти контакты в Bitrix24") from None

    return ClientContacts(items=[
        ClientContact(id=card.id, name=card.label, url=bitrix.card_url("contact", card.id))
        for card in cards
    ])


@router.get(
    "/calls/{call_id}/audio/{kind}",
    response_class=FileResponse,
    responses={
        200: {"content": _WAV_CONTENT, "description": "WAV-запись"},
        206: {"content": _WAV_CONTENT, "description": "Часть WAV-записи по заголовку Range"},
        404: {
            "model": NotFoundOut,
            "content": {"application/json": {}},
            "description": "Запись недоступна",
        },
        416: {"description": "Запрошенный диапазон выходит за границы файла"},
    },
)
async def get_audio(
    call_id: int, kind: AudioKind, session: Annotated[AsyncSession, Depends(get_session)]
) -> FileResponse:
    """Запись: mix — общая, client — клиент, staff — сотрудник, message — сообщение."""
    call = await session.get(Call, call_id)
    if call is None:
        raise HTTPException(404, "записи нет")
    path = await run_in_threadpool(ready_recording, call, kind, get_settings().recordings_dir)
    if path is None:
        raise HTTPException(404, "записи нет")
    return FileResponse(path, media_type="audio/wav")
