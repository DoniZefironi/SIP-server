import base64
import io
import wave
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx

from app.config import Settings, get_settings
from app.db.models import BitrixContact, BitrixDelivery, Call, CallEvent, RecordingJob
from app.db.session import get_session
from app.main import app
from app.services.journal import Outcome


def _wav(pcm: bytes) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
        wav.writeframes(pcm)
    return buffer.getvalue()


async def test_export_single_call_txt_and_json_includes_transcript_and_bot_turns(
    monkeypatch, admin_session,
) -> None:
    started = datetime(2026, 12, 18, 6, 0, 0, tzinfo=UTC)
    ended = datetime(2026, 12, 18, 6, 1, 15, tzinfo=UTC)
    call = Call(
        id=42, linkedid="1700.42", direction="incoming", started_at=started, ended_at=ended,
        caller="+375296081350", sector=3, sector_by_default=False,
        outcome=Outcome.BOT_ANSWERED, bot_started_at=started, bot_resolved=False,
        recording_duration_seconds=75,
        object_lookup={
            "number": "1103_2026_128", "kind": "cabinet", "status": "found",
            "match": {
                "kind": "project", "cabinet_id": None, "cabinet_number": None,
                "project_id": 210, "project_number": "26_128", "bitrix_deal_id": "5001",
            },
        },
    )
    job = RecordingJob(
        call_id=42, audio_kind="mix", transcription_status="completed",
        transcript="[00:00] Сотрудник: Здравствуйте, я Ася.\n[00:04] Клиент: Шкаф 1103 2026 128.",
        summary_status="completed",
        summary={"topic": "Вопрос по шкафу 26_128", "agreements": [], "next_steps": []},
        bitrix_routing_status="resolved",
    )
    delivery = BitrixDelivery(
        call_id=42, destination="deal", target_id=5001, part=1, parts=1,
        status="sent", external_id=987,
    )
    turn_event = CallEvent(
        id=1, received_at=started, event="SavtBotTurn", linkedid="1700.42",
        payload={
            "endpoint": "voice-turn",
            "stage": "reference",
            "heard": "Шкаф 1103 2026 128",
            "status": "confirm_reference",
            "reference": "1103_2026_128",
            "reference_kind": "cabinet",
        },
    )
    ami_event = CallEvent(
        id=2, received_at=ended, event="UserEvent", linkedid="1700.42",
        payload={"UserEvent": "SavtBot", "Stage": "confirm_reference"},
    )
    contact = BitrixContact(
        id=7, name="Тест SAVTAssist", phones=["+375296081350"], skip_bot=False, synced_at=started,
    )

    def _result(items):
        return SimpleNamespace(all=lambda: items)

    async def fake_scalars(stmt):
        sql = str(stmt)
        if "FROM recording_jobs" in sql:
            return _result([job])
        if "FROM bitrix_deliveries" in sql:
            return _result([delivery])
        if "FROM call_events" in sql:
            return _result([turn_event, ami_event])
        if "FROM bitrix_contacts" in sql:
            return _result([contact])
        return _result([call])

    session = SimpleNamespace(
        get=AsyncMock(side_effect=lambda model, call_id: call if call_id == 42 else None),
        scalars=AsyncMock(side_effect=fake_scalars),
    )

    async def db_session():
        yield session

    monkeypatch.setitem(app.dependency_overrides, get_session, db_session)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as api:
        txt_resp = await api.get("/api/calls/42/export")
        assert txt_resp.status_code == 200
        assert 'filename="call-42.txt"' in txt_resp.headers["content-disposition"]
        text = txt_resp.text
        assert "=== Звонок #42 ===" in text
        assert "Тест SAVTAssist (+375296081350)" in text
        assert "[00:00] Ася: Здравствуйте, я Ася." in text
        assert (
            "STT: «Шкаф 1103 2026 128» -> confirm_reference (ref=1103_2026_128, kind=cabinet)"
            in text
        )
        assert "project=26_128 (id=210)" in text
        assert "deal #5001: sent, external_id=987" in text

        json_resp = await api.get("/api/calls/42/export", params={"format": "json"})
        assert json_resp.status_code == 200
        assert 'filename="call-42.json"' in json_resp.headers["content-disposition"]
        data = json_resp.json()
        assert data["count"] == 1
        assert data["items"][0]["id"] == 42
        assert data["items"][0]["bot_turns"][0]["heard"] == "Шкаф 1103 2026 128"

        missing = await api.get("/api/calls/999/export")
        assert missing.status_code == 404

        batch = await api.get("/api/calls/export", params={"ids": "42", "format": "json"})
        assert batch.status_code == 200
        assert 'filename="calls-export.json"' in batch.headers["content-disposition"]
        assert batch.json()["count"] == 1

        bad_ids = await api.get("/api/calls/export", params={"ids": "abc"})
        assert bad_ids.status_code == 422


async def test_voice_turn_records_live_stt_trace_event(monkeypatch) -> None:
    real_client = httpx.AsyncClient
    recorded: list[CallEvent] = []

    class Transaction:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *args):
            return False

    session = SimpleNamespace(
        begin=lambda: Transaction(),
        add=recorded.append,
        scalar=AsyncMock(return_value=None),
    )

    def provider(request: httpx.Request) -> httpx.Response:
        if request.url.host == "stt.api.cloud.yandex.net":
            return httpx.Response(200, json={"result": "Шкаф управления СОСВ"})
        raise AssertionError(f"Unexpected request {request.url}")

    monkeypatch.setattr(
        "app.api.call_objects.httpx.AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(provider), **kwargs),
    )
    monkeypatch.setitem(app.dependency_overrides, get_session, lambda: session)
    monkeypatch.setitem(
        app.dependency_overrides,
        get_settings,
        lambda: Settings(savtassist_api_secret="test-secret", speechkit_api_key="test-key"),
    )
    pcm = b"\x01\x00" * 8000
    async with real_client(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as api:
        resp = await api.post(
            "/internal/telephony/voice-turn",
            headers={"X-Telephony-Secret": "test-secret"},
            json={
                "audio": base64.b64encode(_wav(pcm)).decode(),
                "stage": "reference",
                "prepare_question": True,
                "linkedid": "1700.99",
            },
        )
    assert resp.status_code == 200
    assert resp.json()["status"] == "ask_reference_digits"
    assert len(recorded) == 1
    assert recorded[0].event == "SavtBotTurn"
    assert recorded[0].linkedid == "1700.99"
    assert recorded[0].payload == {
        "endpoint": "voice-turn",
        "stage": "reference",
        "heard": "Шкаф управления СОСВ",
        "status": "ask_reference_digits",
    }


async def test_call_detail_returns_bot_turns_and_bot_unanswered_lists_gaps(
    monkeypatch, admin_session,
) -> None:
    now = datetime(2026, 12, 18, 7, 15, tzinfo=UTC)
    call = Call(
        id=160, linkedid="1797.160", direction="incoming", started_at=now, ended_at=now,
        caller="+375296081350", sector=2, sector_by_default=False,
        outcome=Outcome.BOT_ANSWERED, bot_started_at=now, bot_resolved=False,
        object_lookup={
            "number": "26_128", "status": "found",
            "match": {
                "kind": "project",
                "cabinet_id": None,
                "cabinet_number": None,
                "project_id": 210,
                "project_number": "26_128",
                "bitrix_deal_id": None,
            },
        },
    )
    job = RecordingJob(call_id=160, audio_kind="mix", transcription_status="completed")
    turn = CallEvent(
        id=10, received_at=now, event="SavtBotTurn", linkedid="1797.160",
        payload={
            "endpoint": "voice-answer",
            "question": "Можно ли мыть панель растворителем?",
            "status": "no_answer",
        },
    )
    ami = CallEvent(
        id=9, received_at=now, event="UserEvent", linkedid="1797.160",
        payload={"UserEvent": "SavtBot", "Stage": "no_answer"},
    )

    def _result(items):
        return SimpleNamespace(all=lambda: items)

    session = SimpleNamespace(
        get=AsyncMock(side_effect=lambda model, cid: call if model is Call else job),
        scalars=AsyncMock(side_effect=[
            _result([]),
            _result([turn, ami]),
            _result([]),
        ]),
        scalar=AsyncMock(return_value=1),
        execute=AsyncMock(return_value=_result([(turn, call)])),
    )

    async def db_session():
        yield session

    monkeypatch.setitem(app.dependency_overrides, get_session, db_session)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as api:
        detail = (await api.get("/api/calls/160")).json()
        assert detail["bot_events"] == [{
            "received_at": "2026-12-18T07:15:00Z",
            "stage": "no_answer", "endpoint": None, "http_status": None,
        }]
        assert detail["bot_turns"] == [{
            "received_at": "2026-12-18T07:15:00Z",
            "endpoint": "voice-answer",
            "stage": None,
            "heard": None,
            "question": "Можно ли мыть панель растворителем?",
            "status": "no_answer",
            "reference": None,
            "reference_kind": None,
            "answer": None,
        }]

        gaps = (await api.get("/api/statistics/bot-unanswered")).json()
        assert gaps == {
            "total": 1,
            "items": [{
                "event_id": 10,
                "received_at": "2026-12-18T07:15:00Z",
                "call_id": 160,
                "caller": "+375296081350",
                "sector": 2,
                "status": "no_answer",
                "question": "Можно ли мыть панель растворителем?",
                "object_number": "26_128",
            }],
        }

        bad = await api.get("/api/statistics/bot-unanswered", params={
            "date_from": "2026-12-18T10:00:00Z", "date_to": "2026-12-18T09:00:00Z",
        })
        assert bad.status_code == 422
