import base64
import io
import json
import wave
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import create_engine, select, update

from app.config import Settings, get_settings
from app.db.models import Call
from app.db.session import get_session
from app.main import app

_PATH = "/internal/telephony/calls/123.4/resolve-object"
_HEADERS = {"X-Telephony-Secret": "test-secret"}
_MATCH = {
    "kind": "cabinet",
    "cabinet_id": 72,
    "cabinet_number": "25_125_2",
    "project_id": 184,
    "project_number": "25_125",
    "bitrix_deal_id": "4582",
}


@pytest.mark.parametrize("mode", ["direct", "spoken", "dotted", "compact"])
async def test_lookup_persists_confirmed_reference_for_active_call(monkeypatch, mode) -> None:
    engine = create_engine("sqlite://")
    real_http_client = httpx.AsyncClient
    provider_requests = []
    spoken = mode != "direct"
    project = mode in ("dotted", "compact")
    match = dict(_MATCH, kind="project", cabinet_id=None, cabinet_number=None,
                 project_number="26_001") if project else _MATCH
    stored_number = "26_001" if project else "25_125_2"
    transcript = {"dotted": "26.001.", "compact": "26001."}.get(mode, "Номер шкафа 25 125 2")
    provider_reply = {"status": "found", "match": match}

    with engine.connect() as connection:
        with connection.begin():
            Call.__table__.create(connection)
            connection.execute(
                Call.__table__.insert().values(
                    id=1, linkedid="123.4", started_at=datetime.now(UTC), sector=4
                )
            )

        @asynccontextmanager
        async def begin():
            with connection.begin():
                yield

        async def session():
            yield AsyncMock(
                begin=begin,
                execute=AsyncMock(side_effect=connection.execute),
                scalar=AsyncMock(side_effect=connection.scalar),
            )

        def provider(request: httpx.Request) -> httpx.Response:
            if request.url.host == "stt.api.cloud.yandex.net":
                return httpx.Response(200, json={"result": transcript})
            if request.url.host == "tts.api.cloud.yandex.net":
                return httpx.Response(200, content=b"\x01\x00")
            provider_requests.append(request)
            if provider_reply is None:
                return httpx.Response(500)
            if request.url.path.endswith("/answer-question"):
                return httpx.Response(200, json={
                    "status": "answered",
                    "answer": "В автоматическом режиме АСУ управляет насосами.",
                })
            if mode == "compact" and json.loads(request.content)["number"] == "26001":
                return httpx.Response(200, json={"status": "not_found", "match": None})
            return httpx.Response(200, json=provider_reply)

        def mock_client(**kwargs):
            return real_http_client(transport=httpx.MockTransport(provider), **kwargs)

        monkeypatch.setattr("app.api.call_objects.httpx.AsyncClient", mock_client)
        monkeypatch.setitem(app.dependency_overrides, get_session, session)
        monkeypatch.setitem(
            app.dependency_overrides,
            get_settings,
            lambda: Settings(
                savtassist_base_url="https://helper.savt.by",
                savtassist_api_secret="test-secret",
                speechkit_api_key="speechkit-test-key",
            ),
        )

        async with real_http_client(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as api:
            assert (await api.post(_PATH, json={"number": "25_125_2"})).status_code == 403
            assert not provider_requests

            payload = {"number": "26001" if mode == "compact" else stored_number}
            if not project:
                payload["kind"] = "cabinet"
            expected = {"number": stored_number, "status": "found", "match": match}
            if spoken:
                buffer = io.BytesIO()
                with wave.open(buffer, "wb") as wav:
                    wav.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
                    wav.writeframes(b"\x01\x00" * 8000)
                audio = base64.b64encode(buffer.getvalue()).decode()
                voice_path = "/internal/telephony/voice-turn"
                body = {"audio": audio, "stage": "reference", "linkedid": "123.4"}
                candidate = await api.post(voice_path, headers=_HEADERS, json=body)
                assert candidate.status_code == 200
                assert candidate.json()["status"] == "confirm_reference"
                assert candidate.json()["reference"] == payload
                assert not provider_requests
                with connection.begin():
                    assert connection.scalar(select(Call.object_lookup)) is None

                body.update(stage="confirm_reference", reference=payload)
                transcript = "Нет."
                rejected = await api.post(voice_path, headers=_HEADERS, json=body)
                assert rejected.json() == {"status": "ask_question"}
                assert not provider_requests

                transcript = "Угу." if mode == "compact" else "Да, верно."
                response = await api.post(voice_path, headers=_HEADERS, json=body)
                assert response.json() == {"status": "reference_found"}
                with connection.begin():
                    assert connection.scalar(select(Call.object_lookup)) == expected
            else:
                response = await api.post(_PATH, headers=_HEADERS, json=payload)
                assert response.json() == expected
            assert response.status_code == 200
            assert len(provider_requests) == (2 if mode == "compact" else 1)
            if mode == "compact":
                assert json.loads(provider_requests[0].content) == {"number": "26001"}
            outbound = provider_requests[-1]
            assert str(outbound.url) == "https://helper.savt.by/internal/telephony/resolve-object"
            assert outbound.headers["x-telephony-secret"] == "test-secret"
            assert json.loads(outbound.content) == (
                {"number": stored_number} if project else payload
            )

            if spoken:
                question = "Расскажи про автоматический режим АСУ"
                answer = await api.post("/internal/telephony/voice-answer", headers=_HEADERS, json={
                    "question": question, "linkedid": "123.4",
                })
                assert answer.json()["status"] == "answered"
                outbound = provider_requests[-1]
                assert outbound.url.path.endswith("/answer-question")
                data = json.loads(outbound.content)
                assert data["confirmed_object"] == {
                    "kind": "project" if project else "cabinet", "id": 184 if project else 72,
                }
                assert question in data["question"]

            before_unavailable = len(provider_requests)
            provider_reply = None
            if spoken:
                unavailable = await api.post(voice_path, headers=_HEADERS, json=body)
                assert unavailable.json() == {"status": "reference_unavailable"}
            else:
                assert (await api.post(_PATH, headers=_HEADERS, json=payload)).status_code == 502
            with connection.begin():
                assert connection.scalar(select(Call.object_lookup)) == expected
                connection.execute(update(Call).values(ended_at=datetime.now(UTC)))
            assert (await api.post(_PATH, headers=_HEADERS, json=payload)).status_code == 409
            assert len(provider_requests) == before_unavailable + 1
    engine.dispose()


@pytest.mark.parametrize(
    ("provider_status", "provider_reply", "expected_status"),
    [
        (200, {"status": "answered", "answer": "Инструкция доступна в Savt Assist."}, 200),
        (200, {"status": "needs_operator", "answer": None}, 200),
        (200, {"status": "answered", "answer": "   "}, 502),
        (503, {"detail": "Не удалось ответить на вопрос"}, 502),
    ],
)
async def test_general_question_uses_shared_secret_and_provider_contract(
    monkeypatch, provider_status, provider_reply, expected_status
) -> None:
    real_http_client = httpx.AsyncClient
    provider_requests = []
    question = "Где найти инструкцию?"

    def provider(request: httpx.Request) -> httpx.Response:
        provider_requests.append(request)
        return httpx.Response(provider_status, json=provider_reply)

    def mock_client(**kwargs):
        return real_http_client(transport=httpx.MockTransport(provider), **kwargs)

    monkeypatch.setattr("app.api.call_objects.httpx.AsyncClient", mock_client)
    monkeypatch.setitem(
        app.dependency_overrides,
        get_settings,
        lambda: Settings(
            savtassist_base_url="https://helper.savt.by", savtassist_api_secret="test-secret"
        ),
    )

    path = "/internal/telephony/answer-question"
    async with real_http_client(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as api:
        assert (await api.post(path, json={"question": question})).status_code == 403
        assert (await api.post(path, headers=_HEADERS, json={"question": " "})).status_code == 422
        assert not provider_requests

        response = await api.post(path, headers=_HEADERS, json={"question": f" {question} "})
        assert response.status_code == expected_status
        if expected_status == 200:
            assert response.json() == provider_reply

    outbound, = provider_requests
    assert str(outbound.url) == f"https://helper.savt.by{path}"
    assert outbound.headers["x-telephony-secret"] == "test-secret"
    assert json.loads(outbound.content) == {"question": question}


async def test_local_llm_warmup_pings_private_host_once_and_skips_public(monkeypatch) -> None:
    from app.api import call_objects

    calls: list[httpx.Request] = []
    real_http_client = httpx.AsyncClient

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"choices": [{"message": {"content": "ок"}}]})

    monkeypatch.setattr(
        call_objects.httpx,
        "AsyncClient",
        lambda **kwargs: real_http_client(transport=httpx.MockTransport(handler), **kwargs),
    )
    monkeypatch.setattr(call_objects, "_last_warmup_at", 0.0)

    public_settings = Settings(
        aiai_base_url="https://api.aiai.by/v1",
        aiai_api_key="test-key",
        aiai_model="savt-qwen3-vl-30b",
    )
    assert call_objects._maybe_warmup_local_llm(public_settings) is None
    assert not calls

    local_settings = Settings(
        aiai_base_url="http://10.1.0.93:8090/v1",
        aiai_api_key="test-key",
        aiai_model="savt-qwen3-vl-30b",
    )
    task = call_objects._maybe_warmup_local_llm(local_settings)
    assert task is not None
    assert call_objects._maybe_warmup_local_llm(local_settings) is None
    await task
    assert len(calls) == 1
    assert str(calls[0].url) == "http://10.1.0.93:8090/v1/chat/completions"
    assert json.loads(calls[0].content)["model"] == "savt-qwen3-vl-30b"
