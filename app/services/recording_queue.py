import asyncio
import logging
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import and_, or_, select
from sqlalchemy.dialects.postgresql import insert

from app.config import Settings
from app.db.models import Call, CallEvent, RecordingJob
from app.db.session import SessionLocal
from app.services.journal import OUTCOME_BY_MESSAGE_REASON, Outcome
from app.services.recordings import AudioKind, ready_recording

log = logging.getLogger(__name__)

_SCAN_INTERVAL = 15.0
_BATCH_SIZE = 100
_WAV_FINALIZE_GRACE = timedelta(seconds=30)
_CONVERSATION_OUTCOMES = (Outcome.ANSWERED, Outcome.BOT_ANSWERED)
_BOT_MISSED_OUTCOMES = (Outcome.ABANDONED_MENU, Outcome.ABANDONED_QUEUE)
FULL_AFTERHOURS_RECORDING = (
    select(CallEvent.id).where(
        CallEvent.linkedid == Call.linkedid,
        CallEvent.event == "UserEvent",
        CallEvent.payload["UserEvent"].as_string() == "SavtRecording",
        CallEvent.payload["Source"].as_string() == "afterhours",
        CallEvent.payload["File"].as_string() == Call.recording,
    ).exists()
)


def is_abandoned_after_bot(call: Call) -> bool:
    return call.bot_started_at is not None and call.outcome in _BOT_MISSED_OUTCOMES


def is_bot_only_recording(call: Call) -> bool:
    return call.outcome == Outcome.BOT_ANSWERED or is_abandoned_after_bot(call)


def _ready_jobs(
    calls: Sequence[Call], root: Path, full_afterhours_ids: frozenset[int] = frozenset(),
) -> list[dict[str, int | str]]:
    jobs = []
    for call in calls:
        abandoned_after_bot = is_abandoned_after_bot(call)
        afterhours_abandoned = (
            call.id in full_afterhours_ids and call.outcome in _BOT_MISSED_OUTCOMES
        )
        conversation = call.outcome in _CONVERSATION_OUTCOMES or abandoned_after_bot
        if conversation:
            kind: AudioKind = "mix"
        elif afterhours_abandoned:
            kind = "client"
        else:
            kind = "message"
        ready = ready_recording(call, kind, root) is not None
        job_kind: str = kind
        skip_delivery = abandoned_after_bot or afterhours_abandoned
        if kind == "message" and call.id in full_afterhours_ids:
            has_client = ready_recording(call, "client", root) is not None
            fallback_kind: AudioKind = "mix" if call.bot_started_at is not None else "client"
            has_fallback = (
                has_client if fallback_kind == "client"
                else ready_recording(call, "mix", root) is not None
            )
            if not (has_client and ready) and call.ended_at is not None:
                if datetime.now(UTC) - call.ended_at < _WAV_FINALIZE_GRACE:
                    continue
            if ready and has_client:
                job_kind = "fullmsg"
            elif not ready and has_fallback:
                job_kind = fallback_kind
                skip_delivery = True
                ready = True
        if ready:
            jobs.append({
                "call_id": call.id,
                "audio_kind": job_kind,
                "bitrix_routing_status": "skipped" if skip_delivery else "pending",
            })
    return jobs


async def enqueue_ready_recordings(settings: Settings) -> int:
    """Добавить готовые записи из журнала, включая файлы, появившиеся после отбоя."""
    oldest = datetime.now(UTC) - timedelta(days=settings.recordings_retention_days)
    after_id = 0
    queued = 0
    while True:
        statement = (
            select(Call, FULL_AFTERHOURS_RECORDING)
            .where(
                Call.id > after_id,
                Call.ended_at >= oldest,
                or_(
                    and_(
                        Call.recording.is_not(None),
                        or_(
                            Call.outcome.in_(_CONVERSATION_OUTCOMES),
                            and_(
                                or_(Call.bot_started_at.is_not(None), FULL_AFTERHOURS_RECORDING),
                                Call.outcome.in_(_BOT_MISSED_OUTCOMES),
                            ),
                        ),
                    ),
                    and_(
                        Call.outcome.in_(OUTCOME_BY_MESSAGE_REASON.values()),
                        Call.message_file.is_not(None),
                    ),
                ),
                ~select(RecordingJob.call_id).where(RecordingJob.call_id == Call.id).exists(),
            )
            .order_by(Call.id)
            .limit(_BATCH_SIZE)
        )
        async with SessionLocal() as session:
            rows = (await session.execute(statement)).all()
        calls = [call for call, _ in rows]
        if not calls:
            return queued

        after_id = calls[-1].id
        full_ids = frozenset(call.id for call, full in rows if full)
        jobs = await asyncio.to_thread(_ready_jobs, calls, settings.recordings_dir, full_ids)
        if jobs:
            async with SessionLocal.begin() as session:
                result = await session.scalars(
                    insert(RecordingJob)
                    .values(jobs)
                    .on_conflict_do_nothing(index_elements=[RecordingJob.call_id])
                    .returning(RecordingJob.call_id)
                )
                queued += len(result.all())


async def run_recording_queue(settings: Settings) -> None:
    while True:
        try:
            queued = await enqueue_ready_recordings(settings)
            if queued:
                log.info("В очередь обработки добавлено записей: %s", queued)
        except Exception:
            log.exception("Не удалось обновить очередь обработки записей")
        await asyncio.sleep(_SCAN_INTERVAL)
