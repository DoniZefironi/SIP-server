import json
import re
import wave
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from sqlalchemy import create_engine, select

from app.config import Settings
from app.db.models import BitrixContact, BitrixDelivery, Call, CallEvent, RecordingJob
from app.db.session import get_session
from app.main import app
from app.services.bitrix import Bitrix
from app.services.call_history import history_conditions
from app.services.journal import Outcome


@pytest.mark.parametrize(
    ("direction", "answered_by", "initiated_by", "number"),
    [
        ("incoming", "PJSIP/+375291234567@life-trunk", None, "+375291234567"),
        ("outgoing", None, "PJSIP/104", "104"),
        ("incoming", "Local/3@sector-phone", None, None),
        ("incoming", None, None, None),
    ],
)
async def test_call_history_exposes_employee_number_in_list_and_detail(
    monkeypatch, admin_session, direction, answered_by, initiated_by, number
):
    now = datetime(2026, 11, 26, tzinfo=UTC)
    call = Call(
        id=1, direction=direction, started_at=now, ended_at=now, sector_by_default=False,
        answered_by=answered_by, initiated_by=initiated_by,
    )

    async def db_session():
        yield AsyncMock(
            get=AsyncMock(side_effect=[call, None]),
            scalar=AsyncMock(return_value=1),
            execute=AsyncMock(return_value=Mock(all=lambda: [(call, False)])),
        )

    monkeypatch.setitem(app.dependency_overrides, get_session, db_session)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as api:
        listing = await api.get("/api/calls")
        card = await api.get("/api/calls/1")

    assert listing.status_code == card.status_code == 200
    for item in (listing.json()["items"][0], card.json()):
        assert item["employee_number"] == number
        assert item["answered_by"] == answered_by
        assert item["initiated_by"] == initiated_by


@pytest.mark.parametrize(("has_wav", "ended", "seconds"), [
    (True, True, 37), (False, True, 90), (True, False, None),
])
async def test_bot_call_duration_is_returned_in_list_and_detail(
    monkeypatch, admin_session, tmp_path, has_wav, ended, seconds,
):
    stem = tmp_path / "bot"
    if has_wav:
        with wave.open(str(stem.with_suffix(".wav")), "wb") as audio:
            audio.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
            audio.writeframes(bytes(2 * 8000 * 37))
    started = datetime(2026, 11, 26, tzinfo=UTC)
    call = Call(
        id=102, direction="incoming", outcome=Outcome.BOT_ANSWERED, sector_by_default=False,
        started_at=started, ended_at=started + timedelta(seconds=90) if ended else None,
        recording=str(stem),
    )

    async def db_session():
        yield AsyncMock(
            get=AsyncMock(side_effect=[call, None]),
            scalar=AsyncMock(return_value=1),
            execute=AsyncMock(return_value=Mock(all=lambda: [(call, False)])),
        )

    settings = Settings(recordings_dir=tmp_path)
    monkeypatch.setattr("app.api.calls.get_settings", lambda: settings)
    monkeypatch.setitem(app.dependency_overrides, get_session, db_session)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as api:
        listing = await api.get("/api/calls")
        detail = await api.get("/api/calls/102")
    assert listing.status_code == detail.status_code == 200
    assert listing.json()["items"][0]["talk_seconds"] == detail.json()["talk_seconds"] == seconds


@pytest.mark.parametrize(("has_full", "has_message"), [(True, True), (False, True), (True, False)])
async def test_after_hours_playback_keeps_two_independent_variants(
    monkeypatch, admin_session, tmp_path, has_full, has_message,
):
    full = tmp_path / "call.wav"
    message = tmp_path / "message.wav"
    for path, available, frames in ((full, has_full, 20), (message, has_message, 5)):
        if available:
            with wave.open(str(path), "wb") as wav:
                wav.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
                wav.writeframes(bytes(frames * 2))
    now = datetime(2026, 12, 14, tzinfo=UTC)
    call = Call(
        id=1, direction="incoming", started_at=now, ended_at=now, sector_by_default=False,
        outcome=Outcome.MESSAGE_AFTERHOURS if has_message else Outcome.ABANDONED_MENU,
        recording=str(full.with_suffix("")), message_file=str(message),
    )
    job = RecordingJob(
        call_id=1, audio_kind="fullmsg", transcription_status="completed",
        transcript="Перезвоните.", full_transcript="Приветствие. Перезвоните.",
    ) if has_full and has_message else None

    async def db_session():
        yield AsyncMock(
            get=AsyncMock(side_effect=lambda model, _: call if model is Call else job),
            scalars=AsyncMock(return_value=Mock(all=lambda: [])),
        )

    monkeypatch.setattr("app.api.calls.get_settings", lambda: Settings(recordings_dir=tmp_path))
    monkeypatch.setitem(app.dependency_overrides, get_session, db_session)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as api:
        detail = (await api.get("/api/calls/1")).json()
        assert detail["has_recording"] is has_full
        assert detail["has_message"] is has_message
        if job is not None:
            assert detail["transcript"] == job.transcript
            assert detail["full_transcript"] == job.full_transcript
            assert detail["full_transcription_status"] == "completed"
        for kind, path, available in (("mix", full, has_full), ("message", message, has_message)):
            audio = await api.get(f"/api/calls/1/audio/{kind}")
            assert audio.status_code == (200 if available else 404)
            if available:
                assert audio.content == path.read_bytes()


async def test_retranscribe_voicemail_requires_client_track_and_repairs_missing_full_text(
    monkeypatch, admin_session, tmp_path,
):
    mix = tmp_path / "call.wav"
    client = tmp_path / "call-client.wav"
    message = tmp_path / "message.wav"
    for path in (mix, message):
        with wave.open(str(path), "wb") as wav:
            wav.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
            wav.writeframes(bytes(20))
    now = datetime(2026, 12, 14, tzinfo=UTC)
    call = Call(
        id=7, direction="incoming", started_at=now, ended_at=now, sector_by_default=False,
        outcome=Outcome.MESSAGE_AFTERHOURS, recording=str(mix.with_suffix("")),
        recording_source="afterhours", message_file=str(message),
    )
    job = RecordingJob(
        call_id=7, audio_kind="fullmsg", transcription_status="completed",
        transcript="Перезвоните.", full_transcript=None,
    )

    class Transaction:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *args):
            return False

    async def db_session():
        yield AsyncMock(
            begin=Mock(return_value=Transaction()),
            execute=AsyncMock(return_value=Mock(one_or_none=lambda: (call, True))),
            get=AsyncMock(side_effect=lambda model, *args, **kw: call if model is Call else job),
            scalars=AsyncMock(return_value=Mock(all=lambda: [])),
        )

    monkeypatch.setattr("app.api.calls.get_settings", lambda: Settings(recordings_dir=tmp_path))
    monkeypatch.setitem(app.dependency_overrides, get_session, db_session)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as api:
        detail = (await api.get("/api/calls/7")).json()
        assert detail["transcription_status"] == "completed"
        assert detail["full_transcription_status"] == "failed"
        assert detail["full_transcription_error"] == "Полная расшифровка не была сохранена"

        missing_client = await api.post(
            "/api/calls/7/retranscribe-voicemail", headers={"X-SAVT-CSRF": "1"},
        )
        assert missing_client.status_code == 409

        with wave.open(str(client), "wb") as wav:
            wav.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
            wav.writeframes(bytes(20))

        requeued = await api.post(
            "/api/calls/7/retranscribe-voicemail", headers={"X-SAVT-CSRF": "1"},
        )
        assert requeued.status_code == 204
        assert job.audio_kind == "fullmsg"
        assert job.transcription_status == "pending"


@pytest.mark.parametrize(
    ("outcome", "skip_reason", "speaker"),
    [
        (Outcome.ABANDONED_QUEUE, "bot_only", "Ася / АТС"),
        (Outcome.BOT_ANSWERED, None, "Ася"),
    ],
)
async def test_call_card_shows_bot_stages_and_processing_errors(
    monkeypatch, admin_session, outcome, skip_reason, speaker,
):
    now = datetime(2026, 11, 30, tzinfo=UTC)
    call = Call(
        id=111, linkedid="123.1", direction="incoming", sector_by_default=False,
        started_at=now, ended_at=now, bot_started_at=now, outcome=outcome,
    )
    job = RecordingJob(
        call_id=111, audio_kind="mix", transcription_status="failed",
        last_error="Запись недоступна",
        summary_status="pending", bitrix_routing_status="skipped",
        transcript="[00:00] Сотрудник: Здравствуйте.\n[00:04] Клиент: Алло.",
    )
    events = [
        CallEvent(id=2, received_at=now, payload={
            "Stage": "api_error", "HTTPStatus": "502", "Endpoint": "voice-answer",
            "Unrelated": "not exposed",
        }),
        CallEvent(id=1, received_at=now, payload={"Stage": "started"}),
    ]

    async def db_session():
        yield AsyncMock(
            get=AsyncMock(side_effect=[call, job]),
            scalars=AsyncMock(side_effect=[Mock(all=lambda: []), Mock(all=lambda: events)]),
        )

    monkeypatch.setitem(app.dependency_overrides, get_session, db_session)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as api:
        response = await api.get("/api/calls/111")

    assert response.status_code == 200
    detail = response.json()
    assert detail["outcome"] == outcome
    assert detail["bot_started_at"] is not None
    assert detail["transcription_error"] == "Запись недоступна"
    assert detail["bitrix_skip_reason"] == skip_reason
    assert detail["transcript"] == f"[00:00] {speaker}: Здравствуйте.\n[00:04] Клиент: Алло."
    assert [event["stage"] for event in detail["bot_events"]] == ["started", "api_error"]
    assert detail["bot_events"][1] == {
        "received_at": "2026-11-30T00:00:00Z", "stage": "api_error",
        "endpoint": "voice-answer", "http_status": 502,
    }


@pytest.mark.parametrize("user_status", [200, 403])
async def test_call_card_names_saved_delivery_targets(monkeypatch, admin_session, user_status):
    now = datetime(2026, 12, 1, tzinfo=UTC)
    phone = "+375296081350"
    call = Call(
        id=120, direction="incoming", started_at=now, ended_at=now, sector_by_default=False,
        caller=phone, object_lookup={"status": "found", "number": "25_125", "match": {
            "kind": "project", "project_id": 9, "project_number": "25_125",
            "cabinet_id": None, "cabinet_number": None, "bitrix_deal_id": "42",
        }},
    )
    job = RecordingJob(call_id=120, audio_kind="mix", bitrix_routing_status="resolved")
    contact = BitrixContact(id=8903, name="Тест SAVTAssist", phones=[phone])
    deliveries = [BitrixDelivery(
        call_id=120, destination=kind, target_id=id_, part=1, parts=1,
        status="sent", external_id=index,
    ) for index, (kind, id_) in enumerate((
        ("chat", 245), ("contact", 8903), ("company", 19), ("deal", 42),
    ), 1)]

    async def db_session():
        yield AsyncMock(
            get=AsyncMock(side_effect=[call, job]),
            scalars=AsyncMock(side_effect=[
                Mock(all=lambda: deliveries), Mock(all=lambda: [contact]),
            ]),
        )

    visited = []

    def respond(request):
        params = json.loads(request.content)
        if request.url.path.endswith("user.get.json"):
            assert params["filter"] == {"ID": [245]}
            visited.append("user")
            return httpx.Response(user_status, json={"result": [
                {"ID": "245", "NAME": "Ирина", "LAST_NAME": "Иванова"},
                {"ID": "246", "NAME": "Не связана со звонком"},
            ]})
        kind = params["entityTypeId"]
        id_, title = {2: (42, "Поставка шкафа"), 4: (19, "Компания клиента")}[kind]
        assert params["filter"] == {"@id": [id_]}
        visited.append(kind)
        return httpx.Response(200, json={"result": {"items": [{"id": id_, "title": title}]}})

    monkeypatch.setitem(app.dependency_overrides, get_session, db_session)
    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http,
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as api,
    ):
        bitrix = Bitrix(http, "https://crm.test/rest/1/test-hook/")
        monkeypatch.setattr(app.state, "bitrix", bitrix, raising=False)
        for _ in range(2):
            response = await api.get("/api/calls/120")
            assert response.status_code == 200 and "test-hook" not in response.text
            data = response.json()
            assert data["caller_name"] == "Тест SAVTAssist"
            assert data["bitrix_deal_name"] == "Поставка шкафа"
            rows = {item["destination"]: item for item in data["bitrix_deliveries"]}
            assert rows["chat"]["target_name"] == ("Иванова Ирина" if user_status == 200 else None)
            assert rows["chat"]["external_id"] == 1 and rows["chat"]["status"] == "sent"
            assert rows["contact"]["target_name"] == "Тест SAVTAssist"
            assert rows["contact"]["target_url"] == "https://crm.test/crm/contact/details/8903/"
            assert rows["company"]["target_name"] == "Компания клиента"
            assert rows["deal"]["target_name"] == "Поставка шкафа"
    assert visited.count(2) == visited.count(4) == 1
    assert visited.count("user") == (1 if user_status == 200 else 2)


def test_number_search_matches_partial_formatted_and_original_numbers():
    engine = create_engine("sqlite://")
    try:
        with engine.begin() as connection:
            connection.connection.create_function(
                "regexp_replace", 4,
                lambda raw, pattern, replacement, _: re.sub(pattern, replacement, raw)
                if raw is not None else None,
            )
            Call.__table__.create(connection)
            now = datetime(2026, 11, 26, tzinfo=UTC)
            for call_id, caller, raw in (
                (1, "+375291234567", "375291234567"),
                (2, "+375331234567", "375331234567"),
                (3, None, "(104)"),
                (4, None, "8 (029) 123-45-67"),
            ):
                connection.execute(Call.__table__.insert().values(
                    id=call_id, linkedid=str(call_id), started_at=now,
                    caller=caller, caller_raw=raw,
                ))

            for query, expected in (
                ("123-45-67", [1, 2, 4]),
                ("   +375 (29) 123-45-67 ", [1, 4]),
                ("80 (29) 12", [1, 4]),
                ("+37529", [1, 4]),
                ("8 (029) 123-45-67", [1, 4]),
                ("104", [3]),
                ("9999999", []),
                ("%", []),
                ("  ", [1, 2, 3, 4]),
            ):
                result = connection.scalars(
                    select(Call.id).where(*history_conditions(caller=query)).order_by(Call.id)
                ).all()
                assert result == expected, query
    finally:
        engine.dispose()


def test_text_search_matches_transcripts_summaries_and_object_lookup():
    from sqlalchemy import JSON

    engine = create_engine("sqlite://")
    try:
        with engine.begin() as connection:
            Call.__table__.create(connection)
            # SQLite не поддерживает JSONB напрямую — пересоздаём summary как JSON для теста.
            summary_col = RecordingJob.__table__.c.summary
            original_type = summary_col.type
            summary_col.type = JSON()
            try:
                RecordingJob.__table__.create(connection)
            finally:
                summary_col.type = original_type
            now = datetime(2026, 12, 15, tzinfo=UTC)
            connection.execute(Call.__table__.insert(), [
                {
                    "id": 1, "linkedid": "1", "started_at": now,
                    "object_lookup": {"status": "found", "number": "26_001"},
                },
                {"id": 2, "linkedid": "2", "started_at": now, "object_lookup": None},
                {"id": 3, "linkedid": "3", "started_at": now, "object_lookup": None},
            ])
            connection.execute(RecordingJob.__table__.insert(), [
                {
                    "call_id": 1, "audio_kind": "mix",
                    "transcript": "[00:01] Клиент: Ошибка Е36 на насосе.",
                    "full_transcript": None,
                    "summary": {"topic": "Поломка насоса"},
                },
                {
                    "call_id": 2, "audio_kind": "fullmsg",
                    "transcript": "Перезвоните пожалуйста.",
                    "full_transcript": "Срочно нужен паспорт шкафа. Перезвоните пожалуйста.",
                    "summary": {"topic": "Просьба перезвонить"},
                },
                {
                    "call_id": 3, "audio_kind": "mix",
                    "transcript": "Оплата счёта по бухгалтерии.",
                    "full_transcript": None,
                    "summary": {"topic": "Счёт"},
                },
            ])
            for query, expected in (
                ("насос", [1]),
                ("26_001 насос", [1]),
                ("паспорт", [2]),
                ("бухгалтерии", [3]),
                ("%", []),
                ("   ", [1, 2, 3]),
            ):
                result = connection.scalars(
                    select(Call.id).where(*history_conditions(q=query)).order_by(Call.id)
                ).all()
                assert result == expected, query
    finally:
        engine.dispose()


async def test_manual_retry_endpoints_requeue_failed_jobs_and_deliveries(
    monkeypatch, admin_session,
):
    job = RecordingJob(
        call_id=55,
        audio_kind="mix",
        transcription_status="failed",
        last_error="timeout",
        retry_count=5,
        transcript="Текст разговора.",
        summary_status="failed",
        summary_error="HTTP 502",
        summary_retry_count=5,
        bitrix_routing_status="failed",
        bitrix_route_attempts=5,
    )
    failed_delivery = BitrixDelivery(
        call_id=55, destination="chat", target_id=10, part=1, parts=1,
        status="failed", attempts=5, last_error="HTTP 500",
    )
    uncertain_delivery = BitrixDelivery(
        call_id=55, destination="deal", target_id=20, part=1, parts=1,
        status="uncertain", attempts=5, last_error="timeout",
    )

    class Transaction:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *args):
            return False

    def select_deliveries(stmt):
        text = str(stmt.compile(compile_kwargs={"literal_binds": True}))
        if "uncertain" in text:
            return Mock(all=lambda: [failed_delivery, uncertain_delivery])
        return Mock(all=lambda: [failed_delivery])

    async def db_session():
        yield AsyncMock(
            begin=Mock(return_value=Transaction()),
            get=AsyncMock(return_value=job),
            scalars=AsyncMock(side_effect=select_deliveries),
        )

    monkeypatch.setitem(app.dependency_overrides, get_session, db_session)
    headers = {"X-SAVT-CSRF": "1"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as api:
        # 1. Retry transcription
        resp = await api.post("/api/calls/55/retry-transcription", headers=headers)
        assert resp.status_code == 204
        assert job.transcription_status == "pending"
        assert job.retry_count == 0 and job.last_error is None

        # 2. Retry summary fails while transcription is pending, succeeds once completed
        assert (await api.post("/api/calls/55/retry-summary", headers=headers)).status_code == 409
        job.transcription_status = "completed"
        assert (await api.post("/api/calls/55/retry-summary", headers=headers)).status_code == 204
        assert job.summary_status == "pending" and job.summary_retry_count == 0

        # 3. Retry Bitrix (default skips uncertain)
        assert (await api.post("/api/calls/55/retry-bitrix", headers=headers)).status_code == 204
        assert job.bitrix_routing_status == "pending"
        assert failed_delivery.status == "pending"
        assert uncertain_delivery.status == "uncertain"

        # 4. Retry Bitrix with include_uncertain=true requeues uncertain too
        assert (
            await api.post("/api/calls/55/retry-bitrix?include_uncertain=true", headers=headers)
        ).status_code == 204
        assert uncertain_delivery.status == "pending"


async def test_calls_list_uses_cached_recording_metadata_without_reading_disk(
    monkeypatch, admin_session,
):
    now = datetime(2026, 12, 15, tzinfo=UTC)
    call = Call(
        id=88, direction="incoming", started_at=now, ended_at=now, sector_by_default=False,
        outcome=Outcome.BOT_ANSWERED, recording="/recordings/call-88",
        has_recording=True, has_message=False, recording_duration_seconds=42,
    )

    def fail_disk(*args, **kwargs):
        raise AssertionError("GET /api/calls не должен читать WAV с диска при заполненном кеше")

    monkeypatch.setattr("app.api.calls.ready_recording", fail_disk)
    monkeypatch.setattr("app.api.calls.recording_info", fail_disk)

    async def db_session():
        yield AsyncMock(
            scalar=AsyncMock(return_value=1),
            execute=AsyncMock(return_value=Mock(all=lambda: [(call, False)])),
        )

    monkeypatch.setitem(app.dependency_overrides, get_session, db_session)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as api:
        resp = await api.get("/api/calls")

    assert resp.status_code == 200
    item = resp.json()["items"][0]
    assert item["has_recording"] is True
    assert item["has_message"] is False
    assert item["talk_seconds"] == 42
