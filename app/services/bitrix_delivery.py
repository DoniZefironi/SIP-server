import asyncio
import logging
from collections import defaultdict
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import httpx
from pydantic import ValidationError
from sqlalchemy import select, true
from sqlalchemy.orm import aliased

from app.config import Settings
from app.db.models import BitrixDelivery, Call, RecordingJob
from app.db.session import SessionLocal
from app.services.bitrix import Bitrix, BitrixError, positive_id
from app.services.call_outputs import BitrixContent, read_call_output_settings
from app.services.phones import crm_phone_variants
from app.services.summarization import SummaryStatus
from app.services.summary_model import CallSummary, find_deal_code
from app.services.transcription import PRIMARY_TRANSCRIPT_READY

log = logging.getLogger(__name__)
_RETRY_DELAY = timedelta(seconds=20)
_MAX_RETRIES = 5
_REQUEST_TIMEOUT = 40
_SEND_WINDOW = timedelta(seconds=90)
_VERIFY_DELAY = timedelta(seconds=5)
_INACTIVE_BBCODE = str.maketrans({"[": "［", "]": "］"})
_TRANSCRIPT_PART_LENGTH = 8_000


async def destinations(
    call: Call, deal_code: str | None, client: Bitrix, settings: Settings,
) -> dict[tuple[str, int], str | None]:
    deal = None
    if call.object_lookup and call.object_lookup.get("status") == "found":
        match = call.object_lookup.get("match")
        if isinstance(match, dict):
            deal = positive_id(match.get("bitrix_deal_id"))
    if deal is None and deal_code:
        deal = await client.find_deal(settings.bitrix_deal_code_field, deal_code)

    cards: set[tuple[str, int]] = set()
    owner_links: dict[int, list[str]] = defaultdict(list)
    matched_links: list[str] = []
    numbers = crm_phone_variants(call.caller, call.caller_raw)
    if numbers:
        for kind in ("contact", "company"):
            ids = await client.find_by_phone(kind, numbers)
            if ids:
                cards.update((kind, card_id) for card_id in ids)
                for card in await client.caller_cards(kind, ids):
                    name = " ".join(card.label.split()).translate(_INACTIVE_BBCODE)
                    link = f"[URL={client.card_url(kind, card.id)}]{name}[/URL]"
                    matched_links.append(link)
                    if card.owner_id is not None:
                        owner_links[card.owner_id].append(link)
                break

    if deal is not None:
        for card in await client.caller_cards("deal", [deal]):
            if card.id == deal and card.owner_id is not None and card.owner_id not in owner_links:
                owner_links[card.owner_id] = matched_links

    if not owner_links:
        recipient = settings.bitrix_sector_recipients.get(call.sector)
        fallback = positive_id(recipient) or positive_id(settings.bitrix_default_recipient)
        if fallback:
            owner_links[fallback] = matched_links

    label = "Совпадения по номеру" if len(cards) > 1 else "Кто звонил"
    caller_line = (
        f"{label}: {', '.join(matched_links)}" if matched_links else _caller_phone_line(call)
    )
    targets: dict[tuple[str, int], str | None] = (
        {("deal", deal): caller_line} if deal is not None else dict.fromkeys(cards)
    )
    for owner, links in owner_links.items():
        targets["chat", owner] = (
            f"{label}: {', '.join(links)}" if links else _caller_phone_line(call)
        )
    return targets


def _caller_phone_line(call: Call) -> str:
    caller = call.caller or "номер скрыт или недоступен"
    return f"Кто звонил: {caller.translate(_INACTIVE_BBCODE)}"


def _marker(call: Call) -> str:
    return f"SAVT-CALL-{call.id}-{int(call.started_at.timestamp())}"


def _message(marker: str, summary: CallSummary, caller_details: str | None = None) -> str:
    # Квадратные скобки могут интерпретироваться Bitrix24 как BBCode, включая упоминания.
    lines = [f"Суть обращения: {summary.topic}"]
    if summary.deal_code:
        lines.append(f"Код из разговора: {summary.deal_code}")
    for title, values in (
        ("Договорённости", summary.agreements),
        ("Следующие действия", summary.next_steps),
    ):
        if values:
            lines.extend([title, *(f"• {value}" for value in values)])
    header = [marker, caller_details] if caller_details else [marker]
    return "\n".join([*header, *(line.translate(_INACTIVE_BBCODE) for line in lines)])


def _transcript_parts(transcript: str) -> Iterator[str]:
    start = 0
    while start < len(transcript):
        end = min(start + _TRANSCRIPT_PART_LENGTH, len(transcript))
        if end < len(transcript):
            line_end = transcript.rfind("\n", start, end)
            if line_end >= start:
                end = line_end + 1
        yield transcript[start:end]
        start = end


def _delivery_message(
    marker: str,
    delivery: BitrixDelivery,
    call: Call,
    summary: dict[str, str | list[str] | None] | None,
) -> str:
    details = None
    if delivery.destination == "chat":
        details = delivery.caller_details or _caller_phone_line(call)
    elif delivery.destination == "deal":
        details = delivery.caller_details
    if delivery.transcript_part is None:
        return _message(marker, CallSummary.model_validate(summary), details)
    # Оставляем запас под заголовок и ссылки даже для символов с двумя кодовыми единицами UTF-16.
    if details and len(details) > 1_000:
        details = _caller_phone_line(call)
    title = "Полный диалог звонка"
    if delivery.parts > 1:
        title += f" · часть {delivery.part}/{delivery.parts}"
    lines = [marker, details, title, delivery.transcript_part.translate(_INACTIVE_BBCODE)]
    return "\n".join(line for line in lines if line is not None)


async def route_next(client: Bitrix, settings: Settings) -> bool:
    call_id = settings.bitrix_test_call_id
    async with SessionLocal.begin() as session:
        outputs = await read_call_output_settings(session)
        if not outputs.bitrix_enabled:
            return False
        send_transcript = outputs.bitrix_content == BitrixContent.TRANSCRIPT
        ready = (
            PRIMARY_TRANSCRIPT_READY
            if send_transcript else RecordingJob.summary_status == SummaryStatus.COMPLETED
        )
        row = (
            await session.execute(
                select(RecordingJob, Call)
                .join(Call, Call.id == RecordingJob.call_id)
                .where(
                    ready,
                    RecordingJob.bitrix_routing_status == "pending",
                    RecordingJob.bitrix_route_due_at <= datetime.now(UTC),
                    RecordingJob.call_id == call_id if call_id is not None else true(),
                )
                .order_by(RecordingJob.bitrix_route_due_at, RecordingJob.call_id)
                .limit(1)
                .with_for_update(of=RecordingJob, skip_locked=True)
            )
        ).first()
        if row is None:
            return False
        job, call = row
        target_call_id = call.id
        try:
            if send_transcript:
                transcript = job.transcript or ""
                if not transcript.strip():
                    job.bitrix_routing_status = "skipped"
                    return True
                deal_code = find_deal_code(transcript)
                parts: list[str | None] = list(_transcript_parts(transcript))
            else:
                deal_code = CallSummary.model_validate(job.summary).deal_code
                parts = [None]
        except ValidationError:
            job.bitrix_routing_status = "failed"
            log.warning("Звонок %s: неверный формат сохранённой выжимки", call.id)
            return True
        job.bitrix_route_due_at = datetime.now(UTC) + _SEND_WINDOW

    targets: dict[tuple[str, int], str | None] = {}
    error: BitrixError | TimeoutError | None = None
    try:
        async with asyncio.timeout(_REQUEST_TIMEOUT):
            targets = await destinations(call, deal_code, client, settings)
    except (BitrixError, TimeoutError) as exc:
        error = exc

    async with SessionLocal.begin() as session:
        job = await session.get(RecordingJob, target_call_id, with_for_update=True)
        if job is None or job.bitrix_routing_status != "pending":
            return True
        if error is not None:
            retryable = isinstance(error, TimeoutError) or error.retryable
            if retryable and job.bitrix_route_attempts < _MAX_RETRIES:
                delay = _RETRY_DELAY * (2**job.bitrix_route_attempts)
                job.bitrix_route_due_at = datetime.now(UTC) + delay
                job.bitrix_route_attempts += 1
            else:
                job.bitrix_routing_status = "failed"
                reason = str(error) if isinstance(error, BitrixError) else "Истекло время ожидания"
                log.warning(
                    "Звонок %s: не удалось выбрать адресатов Bitrix24 (%s)", target_call_id, reason,
                )
            return True

        session.add_all([
            BitrixDelivery(
                call_id=target_call_id, destination=kind, target_id=target_id,
                caller_details=caller_details, part=part, parts=len(parts),
                transcript_part=text,
            )
            for (kind, target_id), caller_details in targets.items()
            for part, text in enumerate(parts, 1)
        ])
        job.bitrix_routing_status = "resolved" if targets else "skipped"
        if not targets:
            log.info("Для звонка %s не найдены получатели Bitrix24", target_call_id)
    return True


async def _reconcile(delivery: BitrixDelivery, client: Bitrix, marker: str) -> None:
    if delivery.sender_bot_id is not None:
        # История пользователя вебхука относится к другому диалогу, чем личный чат бота.
        delivery.status = "uncertain"
        delivery.last_error = "Проверьте диалог сотрудника с ботом Bitrix24"
        return
    try:
        async with asyncio.timeout(_REQUEST_TIMEOUT):
            external_id = await client.find_sent(delivery.destination, delivery.target_id, marker)
    except (BitrixError, TimeoutError) as error:
        retryable = isinstance(error, TimeoutError) or error.retryable
        if retryable and delivery.attempts < _MAX_RETRIES:
            delivery.next_attempt_at = datetime.now(UTC) + _RETRY_DELAY * (2**delivery.attempts)
            delivery.attempts += 1
            return
        external_id = None

    delivery.external_id = external_id
    delivery.status = "sent" if external_id else "uncertain"
    delivery.last_error = None if external_id else "Не удалось подтвердить доставку в Bitrix24"


async def deliver_next(client: Bitrix, call_id: int | None = None) -> bool:
    earlier = aliased(BitrixDelivery)
    waiting_for_earlier = select(earlier.part).where(
        earlier.call_id == BitrixDelivery.call_id,
        earlier.destination == BitrixDelivery.destination,
        earlier.target_id == BitrixDelivery.target_id,
        earlier.part < BitrixDelivery.part,
        earlier.status.in_(("pending", "sending")),
    ).exists()
    reconcile_delivery: tuple[tuple[int, str, int, int], str, int | None] | None = None
    async with SessionLocal.begin() as session:
        if not (await read_call_output_settings(session)).bitrix_enabled:
            return False
        row = (
            await session.execute(
                select(BitrixDelivery, Call, RecordingJob.summary)
                .join(Call, Call.id == BitrixDelivery.call_id)
                .join(RecordingJob, RecordingJob.call_id == BitrixDelivery.call_id)
                .where(
                    BitrixDelivery.status.in_(("pending", "sending")),
                    BitrixDelivery.next_attempt_at <= datetime.now(UTC),
                    BitrixDelivery.call_id == call_id if call_id is not None else true(),
                    (BitrixDelivery.destination == "chat") | (BitrixDelivery.status == "sending")
                    if not client.crm_writes_enabled else true(),
                    ~waiting_for_earlier,
                )
                .order_by(
                    BitrixDelivery.next_attempt_at,
                    BitrixDelivery.call_id,
                    BitrixDelivery.destination,
                    BitrixDelivery.target_id,
                    BitrixDelivery.part,
                )
                .limit(1)
                .with_for_update(of=BitrixDelivery, skip_locked=True)
            )
        ).first()
        if row is None:
            return False
        delivery, call, summary = row
        marker = _marker(call)
        if delivery.transcript_part is not None:
            marker += f"-PART-{delivery.part}"
        key = (delivery.call_id, delivery.destination, delivery.target_id, delivery.part)
        if delivery.status == "sending":
            if delivery.sender_bot_id is not None:
                await _reconcile(delivery, client, marker)
                return True
            delivery.next_attempt_at = datetime.now(UTC) + _SEND_WINDOW
            reconcile_delivery = (key, marker, delivery.sender_bot_id)
        else:
            try:
                message = _delivery_message(marker, delivery, call, summary)
            except ValidationError:
                delivery.status = "failed"
                delivery.last_error = "Неверный формат сохранённой выжимки"
                return True

            delivery.status = "sending"
            delivery.sender_bot_id = client.bot_id if delivery.destination == "chat" else None
            delivery.next_attempt_at = datetime.now(UTC) + _SEND_WINDOW

    if reconcile_delivery is not None:
        rkey, rmarker, _ = reconcile_delivery
        external_id = None
        rec_error: BitrixError | TimeoutError | None = None
        try:
            async with asyncio.timeout(_REQUEST_TIMEOUT):
                external_id = await client.find_sent(rkey[1], rkey[2], rmarker)
        except (BitrixError, TimeoutError) as exc:
            rec_error = exc
        async with SessionLocal.begin() as session:
            delivery = await session.get(BitrixDelivery, rkey, with_for_update=True)
            if delivery is None or delivery.status != "sending":
                return True
            if rec_error is not None:
                retryable = isinstance(rec_error, TimeoutError) or rec_error.retryable
                if retryable and delivery.attempts < _MAX_RETRIES:
                    delivery.next_attempt_at = (
                        datetime.now(UTC) + _RETRY_DELAY * (2**delivery.attempts)
                    )
                    delivery.attempts += 1
                    return True
            delivery.external_id = external_id
            delivery.status = "sent" if external_id else "uncertain"
            delivery.last_error = (
                None if external_id else "Не удалось подтвердить доставку в Bitrix24"
            )
        return True

    error = None
    external_id = None
    try:
        async with asyncio.timeout(_REQUEST_TIMEOUT):
            external_id = await client.send(key[1], key[2], message)
    except TimeoutError:
        error = BitrixError("Истекло время ожидания Bitrix24", uncertain=True)
    except BitrixError as exc:
        error = exc

    async with SessionLocal.begin() as session:
        delivery = await session.get(BitrixDelivery, key, with_for_update=True)
        if delivery is None or delivery.status != "sending":
            return True
        if error is None:
            delivery.external_id = external_id
            delivery.status = "sent"
            delivery.last_error = None
            log.info(
                "Bitrix24: отправка звонка %s подтверждена, %s, часть %s, ID %s",
                key[0], key[1], key[3], external_id,
            )
            return True

        delivery.last_error = str(error)
        if error.uncertain:
            delivery.next_attempt_at = datetime.now(UTC) + _VERIFY_DELAY
            delivery.attempts = 0
        elif error.retryable and delivery.attempts < _MAX_RETRIES:
            delay = _RETRY_DELAY * (2**delivery.attempts)
            delivery.status = "pending"
            delivery.next_attempt_at = datetime.now(UTC) + delay
            delivery.attempts += 1
        else:
            delivery.status = "failed"
    return True


async def run_bitrix_delivery(settings: Settings) -> None:
    # Вебхук содержит секрет прямо в URL, который HTTPX выводит при уровне INFO.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    async with httpx.AsyncClient(timeout=_REQUEST_TIMEOUT) as http:
        try:
            client = Bitrix(
                http, settings.bitrix_webhook_url.get_secret_value(),
                bot_id=settings.bitrix_bot_id,
                bot_token=settings.bitrix_bot_token.get_secret_value().strip(),
                crm_write_webhook=settings.bitrix_crm_write_webhook_url.get_secret_value().strip(),
            )
        except ValueError as error:
            log.error("Bitrix24: %s", error)
            return

        if not client.crm_writes_enabled:
            log.warning("Комментарии CRM ожидают вебхук служебного пользователя Bitrix24")
        log.info(
            "Доставка в Bitrix24: %s",
            f"тестовый звонок {settings.bitrix_test_call_id}"
            if settings.bitrix_test_call_id is not None else "вся очередь",
        )
        while True:
            worked = False
            try:
                routed = await route_next(client, settings)
                delivered = await deliver_next(client, settings.bitrix_test_call_id)
                worked = routed or delivered
            except Exception as error:
                # Не выводим текст исключения, в котором может оказаться URL вебхука.
                log.error("Ошибка фоновой доставки в Bitrix24 (%s)", type(error).__name__)
            await asyncio.sleep(1 if worked else 3)
