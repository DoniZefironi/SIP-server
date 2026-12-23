"""Мониторинг состояния станции (AMI, SIP-транки), воркеров, диска и очередей."""

import asyncio
import logging
import re
import shutil
from datetime import datetime
from pathlib import Path
from typing import Literal

import httpx
from fastapi import FastAPI
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ami.client import AmiClient, AmiError
from app.config import Settings
from app.db.models import BitrixDelivery, Call, RecordingJob
from app.db.session import SessionLocal, database_is_up

log = logging.getLogger(__name__)
_TELEGRAM_API = "https://api.telegram.org"
_TELEGRAM_TOKEN = re.compile(r"^[0-9]+:[A-Za-z0-9_-]{20,}$")
_TELEGRAM_CHAT_ID = re.compile(r"^-?[0-9]{1,20}$")
_HEALTHY_TRUNK_STATUSES = frozenset({
    "registered",
    "available",
    "not in use",
    "in use",
    "busy",
    "ringing",
    "ring+inuse",
    "on hold",
    "reachable",
})

type ComponentState = Literal["ok", "degraded", "down", "disabled", "unknown"]
type WorkerState = Literal["running", "stopped", "failed"]
type QueueIssueKind = Literal[
    "transcription_pending",
    "transcription_failed",
    "summary_failed",
    "bitrix_failed",
    "bitrix_uncertain",
]


class QueueItemOut(BaseModel):
    call_id: int
    started_at: datetime
    direction: str
    caller: str | None = None
    sector: int | None = None
    sector_name: str | None = None
    outcome: str | None = None
    status: str
    error: str | None = None
    retry_count: int = 0
    destination: str | None = None
    target_id: int | None = None
    part: int | None = None
    parts: int | None = None


class QueueItemsPage(BaseModel):
    kind: QueueIssueKind
    total: int
    items: list[QueueItemOut]


class SipTrunkStatus(BaseModel):
    name: str
    status: str
    server_uri: str | None = None


class DiskStatus(BaseModel):
    path: str
    available: bool
    total_bytes: int | None = None
    free_bytes: int | None = None
    used_percent: float | None = None


class QueueHealth(BaseModel):
    transcription_pending: int = 0
    transcription_failed: int = 0
    summary_failed: int = 0
    bitrix_failed: int = 0
    bitrix_uncertain: int = 0


class SystemStatus(BaseModel):
    status: Literal["ok", "degraded"]
    db: Literal["ok", "down"]
    ami: Literal["connected", "disconnected", "disabled"]
    sip_trunks_status: Literal["ok", "degraded", "unknown"]
    sip_trunks: list[SipTrunkStatus]
    workers: dict[str, WorkerState]
    disk: DiskStatus
    queues: QueueHealth | None


def is_trunk_healthy(trunk: SipTrunkStatus) -> bool:
    return trunk.status.strip().lower() in _HEALTHY_TRUNK_STATUSES


def _extract_contact_uri(contacts: str | None) -> str | None:
    if not contacts:
        return None
    first = contacts.split(",", 1)[0].strip()
    if not first:
        return None
    if "/" in first:
        _, _, remainder = first.partition("/")
        if remainder.startswith(("sip:", "sips:")):
            return remainder
    return first


async def _fetch_outbound_registrations(
    ami: AmiClient,
) -> tuple[bool, list[SipTrunkStatus]]:
    try:
        reply, events = await ami.list_action({"Action": "PJSIPShowRegistrationsOutbound"})
    except (AmiError, TimeoutError, OSError):
        return False, []
    if reply.get("Response") != "Success":
        if "no objects found" in reply.get("Message", "").lower():
            return True, []
        return False, []

    trunks: list[SipTrunkStatus] = []
    for event in events:
        if event.get("Event") != "OutboundRegistrationDetail":
            continue
        name = event.get("ObjectName") or event.get("Endpoint") or "unknown"
        status = event.get("Status") or "Unknown"
        server_uri = event.get("ServerUri") or None
        trunks.append(SipTrunkStatus(name=name, status=status, server_uri=server_uri))
    return True, trunks


def _endpoint_trunk_status(device_state: str | None) -> str:
    raw = (device_state or "Unknown").strip()
    # Фронтенд считает нормой статус «Registered» и подсвечивает красным всё остальное.
    if raw.lower() in _HEALTHY_TRUNK_STATUSES:
        return "Registered"
    return raw or "Unknown"


async def _fetch_trunk_endpoints(
    ami: AmiClient,
    endpoint_names: tuple[str, ...],
    skip_names: set[str],
) -> tuple[bool, list[SipTrunkStatus]]:
    try:
        reply, events = await ami.list_action({"Action": "PJSIPShowEndpoints"})
    except (AmiError, TimeoutError, OSError):
        return False, []
    if reply.get("Response") != "Success":
        message = reply.get("Message", "")
        if "no objects found" in message.lower():
            events = []
        else:
            log.warning("AMI PJSIPShowEndpoints не выполнен: %s", message or "ошибка ответа")
            return False, []

    endpoints: dict[str, dict[str, str]] = {}
    for event in events:
        if event.get("Event") != "EndpointList":
            continue
        name = (event.get("ObjectName") or "").strip()
        if name:
            endpoints[name] = event

    trunks: list[SipTrunkStatus] = []
    if endpoint_names:
        targets = [name for name in endpoint_names if name not in skip_names]
        for name in targets:
            event = endpoints.get(name)
            if event is None:
                trunks.append(SipTrunkStatus(name=name, status="NotFound"))
                continue
            trunks.append(SipTrunkStatus(
                name=name,
                status=_endpoint_trunk_status(event.get("DeviceState")),
                server_uri=_extract_contact_uri(event.get("Contacts")),
            ))
    else:
        for name, event in endpoints.items():
            if name in skip_names or "trunk" not in name.lower():
                continue
            trunks.append(SipTrunkStatus(
                name=name,
                status=_endpoint_trunk_status(event.get("DeviceState")),
                server_uri=_extract_contact_uri(event.get("Contacts")),
            ))
    return True, trunks


async def fetch_sip_trunks(
    ami: AmiClient | None,
    endpoint_names: tuple[str, ...] = (),
) -> tuple[Literal["ok", "degraded", "unknown"], list[SipTrunkStatus]]:
    if ami is None or not ami.connected:
        return "unknown", []

    reg_ok, reg_trunks = await _fetch_outbound_registrations(ami)
    ep_ok, ep_trunks = await _fetch_trunk_endpoints(
        ami,
        endpoint_names,
        skip_names={item.name for item in reg_trunks},
    )
    trunks = sorted([*reg_trunks, *ep_trunks], key=lambda item: item.name)
    if any(not is_trunk_healthy(item) for item in trunks):
        return "degraded", trunks
    if (not reg_ok and not ep_ok) or (endpoint_names and not ep_ok):
        return "unknown", trunks
    return "ok", trunks


def recordings_disk_status(path: Path) -> DiskStatus:
    try:
        if not path.is_dir():
            return DiskStatus(path=str(path), available=False)
        usage = shutil.disk_usage(path)
    except OSError:
        return DiskStatus(path=str(path), available=False)
    used_percent = round(usage.used / usage.total * 100, 1) if usage.total > 0 else 0.0
    return DiskStatus(
        path=str(path),
        available=True,
        total_bytes=usage.total,
        free_bytes=usage.free,
        used_percent=used_percent,
    )


def worker_statuses(tasks: dict[str, asyncio.Task[None]]) -> dict[str, WorkerState]:
    statuses: dict[str, WorkerState] = {}
    for name, task in sorted(tasks.items()):
        if not task.done():
            statuses[name] = "running"
        elif task.cancelled():
            statuses[name] = "stopped"
        elif task.exception() is not None:
            statuses[name] = "failed"
        else:
            statuses[name] = "stopped"
    return statuses


async def queue_health(session: AsyncSession) -> QueueHealth:
    jobs_row = (await session.execute(
        select(
            func.count().filter(
                RecordingJob.transcription_status.in_(("pending", "submitting", "processing"))
            ).label("transcription_pending"),
            func.count().filter(RecordingJob.transcription_status == "failed").label(
                "transcription_failed"
            ),
            func.count().filter(RecordingJob.summary_status == "failed").label("summary_failed"),
        )
    )).one()
    deliveries_row = (await session.execute(
        select(
            func.count().filter(BitrixDelivery.status == "failed").label("bitrix_failed"),
            func.count().filter(BitrixDelivery.status == "uncertain").label("bitrix_uncertain"),
        )
    )).one()
    return QueueHealth(
        transcription_pending=jobs_row.transcription_pending,
        transcription_failed=jobs_row.transcription_failed,
        summary_failed=jobs_row.summary_failed,
        bitrix_failed=deliveries_row.bitrix_failed,
        bitrix_uncertain=deliveries_row.bitrix_uncertain,
    )


async def list_queue_items(
    session: AsyncSession,
    kind: QueueIssueKind,
    settings: Settings,
    *,
    limit: int = 50,
    offset: int = 0,
) -> QueueItemsPage:
    if kind in ("transcription_pending", "transcription_failed", "summary_failed"):
        if kind == "transcription_pending":
            condition = RecordingJob.transcription_status.in_(
                ("pending", "submitting", "processing")
            )
        elif kind == "transcription_failed":
            condition = RecordingJob.transcription_status == "failed"
        else:
            condition = RecordingJob.summary_status == "failed"

        total = await session.scalar(
            select(func.count()).select_from(RecordingJob).where(condition)
        )
        rows = (await session.execute(
            select(RecordingJob, Call)
            .join(Call, Call.id == RecordingJob.call_id)
            .where(condition)
            .order_by(Call.started_at.desc(), Call.id.desc())
            .limit(limit)
            .offset(offset)
        )).all()
        items = [
            QueueItemOut(
                call_id=call.id,
                started_at=call.started_at,
                direction=call.direction,
                caller=call.caller or call.caller_raw,
                sector=call.sector,
                sector_name=(
                    settings.sector_names.get(call.sector) if call.sector is not None else None
                ),
                outcome=call.outcome,
                status=(
                    job.summary_status if kind == "summary_failed" else job.transcription_status
                ),
                error=job.summary_error if kind == "summary_failed" else job.last_error,
                retry_count=(
                    job.summary_retry_count if kind == "summary_failed" else job.retry_count
                ),
            )
            for job, call in rows
        ]
        return QueueItemsPage(kind=kind, total=total or 0, items=items)

    delivery_status = "failed" if kind == "bitrix_failed" else "uncertain"
    condition = BitrixDelivery.status == delivery_status
    total = await session.scalar(
        select(func.count()).select_from(BitrixDelivery).where(condition)
    )
    rows = (await session.execute(
        select(BitrixDelivery, Call)
        .join(Call, Call.id == BitrixDelivery.call_id)
        .where(condition)
        .order_by(
            Call.started_at.desc(),
            Call.id.desc(),
            BitrixDelivery.destination,
            BitrixDelivery.target_id,
            BitrixDelivery.part,
        )
        .limit(limit)
        .offset(offset)
    )).all()
    items = [
        QueueItemOut(
            call_id=call.id,
            started_at=call.started_at,
            direction=call.direction,
            caller=call.caller or call.caller_raw,
            sector=call.sector,
            sector_name=(
                settings.sector_names.get(call.sector) if call.sector is not None else None
            ),
            outcome=call.outcome,
            status=delivery.status,
            error=delivery.last_error,
            retry_count=delivery.attempts,
            destination=delivery.destination,
            target_id=delivery.target_id,
            part=delivery.part,
            parts=delivery.parts,
        )
        for delivery, call in rows
    ]
    return QueueItemsPage(kind=kind, total=total or 0, items=items)


async def collect_system_status(
    app: FastAPI, settings: Settings, session: AsyncSession | None = None,
) -> SystemStatus:
    db_ok = await database_is_up()
    ami_client: AmiClient | None = getattr(app.state, "ami", None)
    if ami_client is None:
        ami_state: Literal["connected", "disconnected", "disabled"] = "disabled"
    else:
        ami_state = "connected" if ami_client.connected else "disconnected"

    trunks_state, trunks = await fetch_sip_trunks(ami_client, settings.sip_trunk_endpoints)
    tasks: dict[str, asyncio.Task[None]] = getattr(app.state, "tasks", {})
    workers = worker_statuses(tasks)
    disk = await asyncio.to_thread(recordings_disk_status, settings.recordings_dir)

    queues: QueueHealth | None = None
    if db_ok:
        try:
            if session is not None:
                queues = await queue_health(session)
            else:
                async with SessionLocal() as owned:
                    queues = await queue_health(owned)
        except Exception:
            log.warning("Не удалось собрать статистику очередей")

    degraded = (
        not db_ok
        or ami_state == "disconnected"
        or trunks_state == "degraded"
        or any(state == "failed" for state in workers.values())
        or (
            disk.available
            and disk.used_percent is not None
            and disk.used_percent >= settings.disk_alert_threshold_percent
        )
    )
    return SystemStatus(
        status="degraded" if degraded else "ok",
        db="ok" if db_ok else "down",
        ami=ami_state,
        sip_trunks_status=trunks_state,
        sip_trunks=trunks,
        workers=workers,
        disk=disk,
        queues=queues,
    )


class AlertTracker:
    """Формирует уведомления только при смене состояния проблем, без спама."""

    def __init__(self, disk_threshold: float) -> None:
        self._disk_threshold = disk_threshold
        self._active: dict[str, str] = {}
        self._ami_down_streak = 0
        self._last_bitrix_issues: tuple[int, int] | None = None

    def evaluate(self, snapshot: SystemStatus) -> list[str]:
        current: dict[str, str] = {}
        if snapshot.ami == "disconnected":
            self._ami_down_streak += 1
            if self._ami_down_streak >= 2:
                current["ami"] = "Потеряна связь с Asterisk (AMI)."
        else:
            self._ami_down_streak = 0

        if snapshot.db == "down":
            current["db"] = "База данных PostgreSQL недоступна."

        unhealthy = [
            f"{trunk.name}: {trunk.status}"
            for trunk in snapshot.sip_trunks
            if not is_trunk_healthy(trunk)
        ]
        if unhealthy:
            current["sip_trunks"] = (
                "Проблема SIP-транка: " + ", ".join(unhealthy)
            )

        failed_workers = [name for name, state in snapshot.workers.items() if state == "failed"]
        if failed_workers:
            current["workers"] = (
                "Остановились фоновые воркеры: " + ", ".join(sorted(failed_workers))
            )

        if (
            snapshot.disk.available
            and snapshot.disk.used_percent is not None
            and snapshot.disk.used_percent >= self._disk_threshold
        ):
            free_gb = (snapshot.disk.free_bytes or 0) / (1024**3)
            current["disk"] = (
                f"Диск записей {snapshot.disk.path} заполнен на {snapshot.disk.used_percent:.1f}% "
                f"(свободно {free_gb:.1f} ГБ)."
            )

        messages: list[str] = []
        for key, text in current.items():
            if self._active.get(key) != text:
                messages.append(f"SAVT Телефония — предупреждение: {text}")
        for key in list(self._active):
            if key not in current:
                messages.append(f"SAVT Телефония — восстановлено ({key}).")
        self._active = current

        if snapshot.queues is not None:
            issues = (snapshot.queues.bitrix_failed, snapshot.queues.bitrix_uncertain)
            if self._last_bitrix_issues is not None:
                prev_failed, prev_uncertain = self._last_bitrix_issues
                if issues[0] > prev_failed or issues[1] > prev_uncertain:
                    messages.append(
                        "SAVT Телефония — новые сбои доставки Bitrix24: "
                        f"ошибок {issues[0]}, неопределённых {issues[1]}."
                    )
            self._last_bitrix_issues = issues

        return messages


class TelegramAlertError(Exception):
    pass


class TelegramNotifier:
    def __init__(self, http: httpx.AsyncClient, token: str, chat_id: str) -> None:
        token = token.strip()
        chat_id = chat_id.strip()
        if not _TELEGRAM_TOKEN.fullmatch(token):
            raise ValueError("Некорректный токен Telegram-бота")
        if not _TELEGRAM_CHAT_ID.fullmatch(chat_id):
            raise ValueError("Некорректный chat_id для уведомлений Telegram")
        self._http = http
        self._url = f"{_TELEGRAM_API}/bot{token}/sendMessage"
        self._chat_id = chat_id

    async def send(self, text: str) -> None:
        try:
            response = await self._http.post(
                self._url,
                json={
                    "chat_id": self._chat_id,
                    "text": text,
                    "disable_web_page_preview": True,
                },
            )
        except httpx.RequestError:
            raise TelegramAlertError("Не удалось подключиться к Telegram") from None
        if not response.is_success:
            raise TelegramAlertError(f"Telegram вернул HTTP {response.status_code}")


async def run_monitoring(app: FastAPI, settings: Settings) -> None:
    token = settings.telegram_bot_token.get_secret_value().strip()
    chat_id = settings.telegram_alert_chat_id.strip()
    if not token or not chat_id:
        return
    # Токен Telegram-бота содержится в URL, который httpx логирует на уровне INFO.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    tracker = AlertTracker(settings.disk_alert_threshold_percent)
    async with httpx.AsyncClient(timeout=15) as http:
        try:
            notifier = TelegramNotifier(http, token, chat_id)
        except ValueError as error:
            log.error("Мониторинг Telegram: %s", error)
            return
        log.info("Мониторинг телефонии запущен (уведомления в Telegram, чат %s)", chat_id)
        while True:
            try:
                snapshot = await collect_system_status(app, settings)
                for text in tracker.evaluate(snapshot):
                    try:
                        await notifier.send(text)
                    except TelegramAlertError as error:
                        log.warning("Не удалось отправить уведомление в Telegram (%s)", error)
            except Exception as error:
                log.error("Ошибка фонового мониторинга (%s)", type(error).__name__)
            await asyncio.sleep(settings.monitoring_interval)
