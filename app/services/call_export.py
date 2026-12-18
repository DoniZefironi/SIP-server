"""Экспорт диалогов звонков в текстовом (TXT) и структурированном (JSON) виде."""

import json
import re
from collections import defaultdict
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.db.models import BitrixContact, BitrixDelivery, Call, CallEvent, RecordingJob
from app.services.journal import Outcome
from app.services.phones import normalize_phone
from app.services.recording_queue import is_bot_only_recording

_MINSK = timezone(timedelta(hours=3))
_LEGACY_STAFF_TURN = re.compile(r"(?m)^(\[\d{2}:\d{2}\] )Сотрудник:")


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _fmt_minsk(value: datetime | None) -> str:
    if value is None:
        return "—"
    return value.astimezone(_MINSK).strftime("%Y-%m-%d %H:%M:%S")


def _fmt_time_only(value: datetime | None) -> str:
    if value is None:
        return "--:--:--"
    return value.astimezone(_MINSK).strftime("%H:%M:%S")


def _display_transcript(call: Call, job: RecordingJob | None) -> str | None:
    if job is None or not job.transcript:
        return None
    transcript = job.transcript
    bot_only = job.audio_kind == "mix" and is_bot_only_recording(call)
    if bot_only and call.answered_at is None:
        speaker = "Ася" if call.outcome == Outcome.BOT_ANSWERED else "Ася / АТС"
        transcript = _LEGACY_STAFF_TURN.sub(rf"\g<1>{speaker}:", transcript)
    return transcript


async def load_export_records(
    session: AsyncSession, calls: Sequence[Call], settings: Settings,
) -> list[dict[str, Any]]:
    if not calls:
        return []
    call_ids = [call.id for call in calls]
    linkedids = [call.linkedid for call in calls if call.linkedid]
    caller_numbers = {
        number
        for call in calls
        if (number := call.caller or normalize_phone(call.caller_raw)) is not None
    }

    jobs_by_id = {
        job.call_id: job
        for job in (
            await session.scalars(select(RecordingJob).where(RecordingJob.call_id.in_(call_ids)))
        ).all()
    }
    deliveries_by_id: dict[int, list[BitrixDelivery]] = defaultdict(list)
    for delivery in (
        await session.scalars(
            select(BitrixDelivery)
            .where(BitrixDelivery.call_id.in_(call_ids))
            .order_by(BitrixDelivery.destination, BitrixDelivery.target_id, BitrixDelivery.part)
        )
    ).all():
        deliveries_by_id[delivery.call_id].append(delivery)

    bot_events_by_linkedid: dict[str, list[dict[str, Any]]] = defaultdict(list)
    bot_turns_by_linkedid: dict[str, list[dict[str, Any]]] = defaultdict(list)
    if linkedids:
        events = (
            await session.scalars(
                select(CallEvent)
                .where(
                    CallEvent.linkedid.in_(linkedids),
                    or_(
                        CallEvent.event == "SavtBotTurn",
                        and_(
                            CallEvent.event == "UserEvent",
                            CallEvent.payload["UserEvent"].as_string() == "SavtBot",
                        ),
                    ),
                )
                .order_by(CallEvent.id)
            )
        ).all()
        for event in events:
            if not event.linkedid:
                continue
            payload = event.payload or {}
            if event.event == "SavtBotTurn":
                bot_turns_by_linkedid[event.linkedid].append({
                    "received_at": event.received_at,
                    **payload,
                })
            else:
                stage = payload.get("Stage")
                if stage:
                    status = payload.get("HTTPStatus", "")
                    http_status = (
                        int(status) if re.fullmatch(r"[1-5][0-9]{2}", status) else None
                    )
                    bot_events_by_linkedid[event.linkedid].append({
                        "received_at": event.received_at,
                        "stage": stage,
                        "endpoint": payload.get("Endpoint"),
                        "http_status": http_status,
                    })

    caller_names: dict[str, list[str]] = defaultdict(list)
    if caller_numbers:
        contacts = (
            await session.scalars(
                select(BitrixContact).where(
                    or_(*(BitrixContact.phones.any_() == num for num in sorted(caller_numbers)))
                )
            )
        ).all()
        for contact in contacts:
            for phone in contact.phones or ():
                if phone in caller_numbers:
                    caller_names[phone].append(contact.name)

    records: list[dict[str, Any]] = []
    for call in calls:
        job = jobs_by_id.get(call.id)
        number = call.caller or normalize_phone(call.caller_raw)
        names = caller_names.get(number, []) if number else []
        sector_name = settings.sector_names.get(call.sector) if call.sector is not None else None
        talk_seconds = call.talk_seconds
        if talk_seconds is None and call.outcome == Outcome.BOT_ANSWERED:
            talk_seconds = call.recording_duration_seconds
            if talk_seconds is None and call.ended_at is not None:
                talk_seconds = max(0, int((call.ended_at - call.started_at).total_seconds()))
        records.append({
            "id": call.id,
            "linkedid": call.linkedid,
            "started_at": call.started_at,
            "ended_at": call.ended_at,
            "direction": call.direction,
            "caller": number,
            "caller_name": names[0] if len(names) == 1 else None,
            "sector": call.sector,
            "sector_name": sector_name,
            "outcome": call.outcome,
            "wait_seconds": call.wait_seconds,
            "talk_seconds": talk_seconds,
            "bot_started_at": call.bot_started_at,
            "bot_resolved": call.bot_resolved,
            "object_lookup": call.object_lookup,
            "audio_kind": job.audio_kind if job is not None else None,
            "transcription_status": job.transcription_status if job is not None else None,
            "transcription_error": job.last_error if job is not None else None,
            "transcript": _display_transcript(call, job),
            "full_transcript": (
                job.full_transcript if job is not None and job.audio_kind == "fullmsg" else None
            ),
            "summary_status": job.summary_status if job is not None else None,
            "summary_error": job.summary_error if job is not None else None,
            "summary": job.summary if job is not None else None,
            "bot_turns": bot_turns_by_linkedid.get(call.linkedid, []),
            "bot_events": bot_events_by_linkedid.get(call.linkedid, []),
            "bitrix_routing_status": job.bitrix_routing_status if job is not None else None,
            "bitrix_deliveries": [
                {
                    "destination": d.destination,
                    "target_id": d.target_id,
                    "part": d.part,
                    "parts": d.parts,
                    "status": d.status,
                    "external_id": d.external_id,
                    "last_error": d.last_error,
                }
                for d in deliveries_by_id.get(call.id, [])
            ],
        })
    return records


def render_export_json(records: Sequence[dict[str, Any]]) -> str:
    def _serialize(item: dict[str, Any]) -> dict[str, Any]:
        return {
            **item,
            "started_at": _iso(item["started_at"]),
            "ended_at": _iso(item["ended_at"]),
            "bot_started_at": _iso(item["bot_started_at"]),
            "bot_turns": [
                {**turn, "received_at": _iso(turn["received_at"])}
                for turn in item["bot_turns"]
            ],
            "bot_events": [
                {**ev, "received_at": _iso(ev["received_at"])}
                for ev in item["bot_events"]
            ],
        }

    payload = {"count": len(records), "items": [_serialize(record) for record in records]}
    return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"


def render_export_txt(records: Sequence[dict[str, Any]]) -> str:
    if not records:
        return "Звонки по заданным условиям не найдены.\n"
    blocks: list[str] = []
    for item in records:
        lines: list[str] = [f"=== Звонок #{item['id']} ==="]
        lines.append(
            f"Время (Минск): {_fmt_minsk(item['started_at'])} — {_fmt_minsk(item['ended_at'])}"
        )
        lines.append(f"Направление: {item['direction']}")
        caller_part = item["caller"] or "—"
        if item["caller_name"]:
            caller_part = f"{item['caller_name']} ({caller_part})"
        lines.append(f"Клиент: {caller_part}")
        if item["sector"] is not None:
            sector_label = (
                f"{item['sector_name']} (сектор {item['sector']})"
                if item["sector_name"] else f"сектор {item['sector']}"
            )
            lines.append(f"Отдел: {sector_label}")
        outcome_line = f"Результат: {item['outcome'] or '—'}"
        if item["bot_started_at"] is not None:
            resolved = (
                "да" if item["bot_resolved"] is True
                else "нет" if item["bot_resolved"] is False
                else "—"
            )
            outcome_line += f" (Ася участвовала, вопрос решён: {resolved})"
        lines.append(outcome_line)
        wait_str = f"{item['wait_seconds']} с" if item["wait_seconds"] is not None else "—"
        talk_str = f"{item['talk_seconds']} с" if item["talk_seconds"] is not None else "—"
        lines.append(f"Ожидание / разговор: {wait_str} / {talk_str}")

        lookup = item["object_lookup"]
        if isinstance(lookup, dict):
            lines.append("")
            lines.append("--- Поиск объекта (SavtAssist) ---")
            req_num = lookup.get("number") or "—"
            req_kind = lookup.get("kind") or "any"
            lines.append(f"Запрос: {req_num} (kind={req_kind})")
            lines.append(f"Статус: {lookup.get('status') or '—'}")
            match = lookup.get("match")
            if isinstance(match, dict):
                lines.append(
                    "Найдено: "
                    f"kind={match.get('kind')}, "
                    f"project={match.get('project_number')} (id={match.get('project_id')}), "
                    f"cabinet={match.get('cabinet_number')} (id={match.get('cabinet_id')}), "
                    f"bitrix_deal_id={match.get('bitrix_deal_id')}"
                )

        summary = item["summary"]
        if isinstance(summary, dict):
            lines.append("")
            lines.append("--- Выжимка ---")
            if summary.get("topic"):
                lines.append(f"Суть: {summary['topic']}")
            if summary.get("deal_code"):
                lines.append(f"Код сделки: {summary['deal_code']}")
            for title, key in (
                ("Договорённости", "agreements"),
                ("Следующие действия", "next_steps"),
            ):
                values = summary.get(key) or []
                if values:
                    lines.append(f"{title}: " + "; ".join(values))

        lines.append("")
        lines.append(f"--- Расшифровка (статус: {item['transcription_status'] or 'нет'}) ---")
        if item["transcript"]:
            lines.append(item["transcript"])
        elif item["transcription_error"]:
            lines.append(f"Ошибка: {item['transcription_error']}")
        else:
            lines.append("(нет текста)")

        if item["full_transcript"]:
            lines.append("")
            lines.append("--- Полная расшифровка (только клиент) ---")
            lines.append(item["full_transcript"])

        if item["bot_turns"]:
            lines.append("")
            lines.append("--- Ходы Аси в реальном времени (STT -> решение) ---")
            for turn in item["bot_turns"]:
                ts = _fmt_time_only(turn["received_at"])
                ep = turn.get("endpoint", "turn")
                stage = f" [{turn['stage']}]" if turn.get("stage") else ""
                status = turn.get("status", "?")
                if ep == "voice-turn":
                    ref = ""
                    if turn.get("reference"):
                        ref_kind = turn.get("reference_kind")
                        kind = f", kind={ref_kind}" if ref_kind else ""
                        ref = f" (ref={turn['reference']}{kind})"
                    lines.append(f"{ts}{stage} STT: «{turn.get('heard', '')}» -> {status}{ref}")
                else:
                    lines.append(f"{ts} [answer] Q: «{turn.get('question', '')}» -> {status}")
                if turn.get("answer"):
                    lines.append(f"    Ответ Аси: {turn['answer']}")

        if item["bot_events"]:
            lines.append("")
            lines.append("--- События Аси (AMI) ---")
            for ev in item["bot_events"]:
                ts = _fmt_time_only(ev["received_at"])
                extra = []
                if ev.get("endpoint"):
                    extra.append(ev["endpoint"])
                if ev.get("http_status") is not None:
                    extra.append(f"HTTP {ev['http_status']}")
                suffix = f" ({', '.join(extra)})" if extra else ""
                lines.append(f"{ts} {ev['stage']}{suffix}")

        if item["bitrix_routing_status"] or item["bitrix_deliveries"]:
            lines.append("")
            routing = item["bitrix_routing_status"] or "—"
            lines.append(f"--- Доставка в Bitrix24 (маршрутизация: {routing}) ---")
            for d in item["bitrix_deliveries"]:
                part = f" часть {d['part']}/{d['parts']}" if d["parts"] > 1 else ""
                ext = f", external_id={d['external_id']}" if d["external_id"] else ""
                err = f", ошибка={d['last_error']}" if d["last_error"] else ""
                lines.append(
                    f"- {d['destination']} #{d['target_id']}{part}: {d['status']}{ext}{err}"
                )

        blocks.append("\n".join(lines))
    return "\n\n".join(blocks) + "\n"
