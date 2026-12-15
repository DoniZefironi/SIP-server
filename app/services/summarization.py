import asyncio
import logging
from datetime import UTC, datetime, timedelta
from enum import StrEnum

import httpx
from sqlalchemy import select

from app.config import Settings
from app.db.models import RecordingJob
from app.db.session import SessionLocal
from app.services.aiai import AiaiError, aiai_connection
from app.services.call_outputs import read_call_output_settings
from app.services.summary_model import ChatSummary, SummaryError
from app.services.transcription import PRIMARY_TRANSCRIPT_READY
from app.services.vibecode import (
    VIBECODE_API_URL,
    VIBECODE_PROVIDER,
    VibecodeError,
    vibecode_headers,
)
from app.services.yandexgpt import YandexGpt

log = logging.getLogger(__name__)

_REQUEST_TIMEOUT = 60
_CLAIM_WINDOW = timedelta(seconds=90)
_RETRY_DELAY = timedelta(seconds=15)
_MAX_RETRIES = 5


class SummaryStatus(StrEnum):
    PENDING = "pending"
    COMPLETED = "completed"
    SKIPPED = "skipped"
    FAILED = "failed"


def _fail_or_retry(job: RecordingJob, error: SummaryError) -> None:
    job.summary_error = str(error)
    if error.retryable and job.summary_retry_count < _MAX_RETRIES:
        job.summary_next_attempt_at = datetime.now(UTC) + _RETRY_DELAY * (
            2**job.summary_retry_count
        )
        job.summary_retry_count += 1
        return
    job.summary_status = SummaryStatus.FAILED
    log.warning("Не удалось составить выжимку звонка %s: %s", job.call_id, error)


async def summarize_next(client: ChatSummary) -> bool:
    # Захват задачи и сохранение результата в двух коротких транзакциях,
    # чтобы не держать блокировки БД на время сетевого запроса к LLM.
    async with SessionLocal.begin() as session:
        if not (await read_call_output_settings(session)).summary_enabled:
            return False
        job = await session.scalar(
            select(RecordingJob)
            .where(
                PRIMARY_TRANSCRIPT_READY,
                RecordingJob.summary_status == SummaryStatus.PENDING,
                RecordingJob.summary_next_attempt_at <= datetime.now(UTC),
            )
            .order_by(RecordingJob.summary_next_attempt_at, RecordingJob.call_id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if job is None:
            return False

        transcript = (job.transcript or "").strip()
        if not transcript:
            job.summary_status = SummaryStatus.SKIPPED
            return True

        call_id = job.call_id
        job.summary_next_attempt_at = datetime.now(UTC) + _CLAIM_WINDOW

    summary = None
    error: SummaryError | None = None
    try:
        async with asyncio.timeout(_REQUEST_TIMEOUT):
            summary = await client.summarize(transcript)
    except TimeoutError:
        error = SummaryError(f"Истекло время ожидания {client.provider}", retryable=True)
    except SummaryError as exc:
        error = exc

    async with SessionLocal.begin() as session:
        job = await session.get(RecordingJob, call_id, with_for_update=True)
        if job is None or job.summary_status != SummaryStatus.PENDING:
            return True
        if error is not None:
            _fail_or_retry(job, error)
            return True
        assert summary is not None
        job.summary = summary.model_dump()
        job.summary_status = SummaryStatus.COMPLETED
        job.summary_error = None
    return True


def _summary_client(settings: Settings, http: httpx.AsyncClient) -> ChatSummary | None:
    if settings.summary_provider in ("aiai", "vibecode"):
        vibecode = settings.summary_provider == "vibecode"
        provider = VIBECODE_PROVIDER if vibecode else "AIAI.BY"
        model = (settings.vibecode_summary_model if vibecode else settings.aiai_model).strip()
        if not model:
            log.error("Не задана модель выжимок для %s", provider)
            return None
        try:
            if vibecode:
                base_url, headers = VIBECODE_API_URL, vibecode_headers(settings)
            else:
                base_url, headers = aiai_connection(settings)
        except (AiaiError, VibecodeError) as error:
            log.error("%s", error)
            return None
        http.headers.update(headers)
        return ChatSummary(
            http,
            endpoint=f"{base_url}/chat/completions",
            model=model,
            provider=provider,
        )

    key = settings.yandexgpt_api_key.get_secret_value().strip()
    folder_id = settings.yandexgpt_folder_id.strip()
    if not (key and folder_id):
        log.error("YandexGPT включён, но для него не заданы ключ API и каталог")
        return None
    http.headers["Authorization"] = f"Api-Key {key}"
    return YandexGpt(http, folder_id)


async def run_summarization(settings: Settings) -> None:
    async with httpx.AsyncClient(timeout=_REQUEST_TIMEOUT) as http:
        client = _summary_client(settings, http)
        if client is None:
            return
        log.info("Провайдер выжимок звонков: %s", client.provider)
        while True:
            worked = False
            try:
                worked = await summarize_next(client)
            except Exception:
                log.exception("Не удалось обработать задачу составления выжимки")
            await asyncio.sleep(1 if worked else 3)
