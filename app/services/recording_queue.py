import asyncio
import logging
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import and_, or_, select, update
from sqlalchemy.dialects.postgresql import insert

from app.config import Settings
from app.db.models import Call, RecordingJob
from app.db.session import SessionLocal
from app.services.journal import OUTCOME_BY_MESSAGE_REASON, Outcome
from app.services.recordings import AudioKind, ready_recording, recording_info

log = logging.getLogger(__name__)

_SCAN_INTERVAL = 15.0
_BATCH_SIZE = 100
_WAV_FINALIZE_GRACE = timedelta(seconds=30)
_CONVERSATION_OUTCOMES = (Outcome.ANSWERED, Outcome.BOT_ANSWERED)
_BOT_MISSED_OUTCOMES = (Outcome.ABANDONED_MENU, Outcome.ABANDONED_QUEUE)


def is_afterhours_recording(call: Call) -> bool:
    return call.recording_source == "afterhours"


def is_abandoned_after_bot(call: Call) -> bool:
    return call.bot_started_at is not None and call.outcome in _BOT_MISSED_OUTCOMES


def is_bot_only_recording(call: Call) -> bool:
    return call.outcome == Outcome.BOT_ANSWERED or is_abandoned_after_bot(call)


def _inspect_calls(
    calls: Sequence[Call], root: Path, full_afterhours_ids: frozenset[int] = frozenset(),
) -> tuple[list[dict[str, int | str]], list[dict[str, int | bool | None]]]:
    jobs: list[dict[str, int | str]] = []
    metadata: list[dict[str, int | bool | None]] = []
    now = datetime.now(UTC)
    for call in calls:
        is_afterhours = is_afterhours_recording(call) or call.id in full_afterhours_ids
        abandoned_after_bot = is_abandoned_after_bot(call)
        afterhours_abandoned = is_afterhours and call.outcome in _BOT_MISSED_OUTCOMES
        conversation = call.outcome in _CONVERSATION_OUTCOMES or abandoned_after_bot
        if conversation:
            kind: AudioKind = "mix"
        elif afterhours_abandoned:
            kind = "client"
        else:
            kind = "message"

        mix_info = recording_info(call, "mix", root) if call.recording else None
        has_msg = ready_recording(call, "message", root) is not None if call.message_file else False
        if kind == "mix":
            ready = mix_info is not None
        elif kind == "message":
            ready = has_msg
        else:
            ready = ready_recording(call, "client", root) is not None

        job_kind: str = kind
        skip_delivery = abandoned_after_bot or afterhours_abandoned
        waiting_grace = False
        if kind == "message" and is_afterhours:
            has_client = ready_recording(call, "client", root) is not None
            fallback_kind: AudioKind = "mix" if call.bot_started_at is not None else "client"
            has_fallback = has_client if fallback_kind == "client" else mix_info is not None
            if not (has_client and ready) and call.ended_at is not None:
                if now - call.ended_at < _WAV_FINALIZE_GRACE:
                    waiting_grace = True
            if not waiting_grace:
                if ready and has_client:
                    job_kind = "fullmsg"
                elif not ready and has_fallback:
                    job_kind = fallback_kind
                    skip_delivery = True
                    ready = True

        if waiting_grace:
            continue
        if ready:
            jobs.append({
                "call_id": call.id,
                "audio_kind": job_kind,
                "bitrix_routing_status": "skipped" if skip_delivery else "pending",
            })
        settled = (
            ready
            or (call.ended_at is not None and now - call.ended_at >= _WAV_FINALIZE_GRACE)
        )
        duration = mix_info.duration_seconds if mix_info is not None else None
        if settled and (
            call.has_recording != (mix_info is not None)
            or call.has_message != has_msg
            or (mix_info is not None and call.recording_duration_seconds != duration)
        ):
            metadata.append({
                "call_id": call.id,
                "has_recording": mix_info is not None,
                "has_message": has_msg,
                "recording_duration_seconds": (
                    mix_info.duration_seconds if mix_info is not None else None
                ),
            })
    return jobs, metadata


def _ready_jobs(
    calls: Sequence[Call], root: Path, full_afterhours_ids: frozenset[int] = frozenset(),
) -> list[dict[str, int | str]]:
    jobs, _ = _inspect_calls(calls, root, full_afterhours_ids)
    return jobs


async def enqueue_ready_recordings(settings: Settings) -> int:
    """Добавить готовые записи из журнала, включая файлы, появившиеся после отбоя."""
    oldest = datetime.now(UTC) - timedelta(days=settings.recordings_retention_days)
    after_id = 0
    queued = 0
    while True:
        statement = (
            select(Call)
            .where(
                Call.id > after_id,
                Call.ended_at >= oldest,
                or_(
                    and_(
                        Call.recording.is_not(None),
                        or_(
                            Call.outcome.in_(_CONVERSATION_OUTCOMES),
                            and_(
                                or_(
                                    Call.bot_started_at.is_not(None),
                                    Call.recording_source == "afterhours",
                                ),
                                Call.outcome.in_(_BOT_MISSED_OUTCOMES),
                            ),
                        ),
                    ),
                    and_(
                        Call.outcome.in_(OUTCOME_BY_MESSAGE_REASON.values()),
                        Call.message_file.is_not(None),
                    ),
                    and_(
                        Call.has_recording.is_(None),
                        or_(Call.recording.is_not(None), Call.message_file.is_not(None)),
                    ),
                ),
                or_(
                    ~select(RecordingJob.call_id).where(RecordingJob.call_id == Call.id).exists(),
                    Call.has_recording.is_(None),
                ),
            )
            .order_by(Call.id)
            .limit(_BATCH_SIZE)
        )
        async with SessionLocal() as session:
            calls = (await session.scalars(statement)).all()
        if not calls:
            return queued

        after_id = calls[-1].id
        jobs, metadata = await asyncio.to_thread(_inspect_calls, calls, settings.recordings_dir)
        if jobs or metadata:
            async with SessionLocal.begin() as session:
                if jobs:
                    result = await session.scalars(
                        insert(RecordingJob)
                        .values(jobs)
                        .on_conflict_do_nothing(index_elements=[RecordingJob.call_id])
                        .returning(RecordingJob.call_id)
                    )
                    queued += len(result.all())
                for item in metadata:
                    await session.execute(
                        update(Call)
                        .where(Call.id == item["call_id"])
                        .values(
                            has_recording=item["has_recording"],
                            has_message=item["has_message"],
                            recording_duration_seconds=item["recording_duration_seconds"],
                        )
                    )


async def run_recording_queue(settings: Settings) -> None:
    while True:
        try:
            queued = await enqueue_ready_recordings(settings)
            if queued:
                log.info("В очередь обработки добавлено записей: %s", queued)
        except Exception:
            log.exception("Не удалось обновить очередь обработки записей")
        await asyncio.sleep(_SCAN_INTERVAL)
