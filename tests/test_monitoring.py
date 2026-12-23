import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.config import Settings
from app.db.session import get_session
from app.main import app
from app.services.monitoring import (
    AlertTracker,
    DiskStatus,
    QueueHealth,
    SipTrunkStatus,
    SystemStatus,
    TelegramAlertError,
    TelegramNotifier,
    fetch_sip_trunks,
    worker_statuses,
)


async def test_fetch_sip_trunks_parses_registered_degraded_and_empty() -> None:
    assert await fetch_sip_trunks(None) == ("unknown", [])

    disconnected = SimpleNamespace(connected=False)
    assert await fetch_sip_trunks(disconnected) == ("unknown", [])

    empty = SimpleNamespace(
        connected=True,
        list_action=AsyncMock(
            return_value=({"Response": "Error", "Message": "No objects found"}, [])
        ),
    )
    assert await fetch_sip_trunks(empty) == ("ok", [])

    healthy = SimpleNamespace(
        connected=True,
        list_action=AsyncMock(return_value=(
            {"Response": "Success"},
            [{
                "Event": "OutboundRegistrationDetail",
                "ObjectName": "life-trunk",
                "Status": "Registered",
                "ServerUri": "sip:sip.life.com.by",
            }],
        )),
    )
    state, trunks = await fetch_sip_trunks(healthy)
    assert state == "ok"
    assert trunks == [
        SipTrunkStatus(name="life-trunk", status="Registered", server_uri="sip:sip.life.com.by")
    ]

    rejected = SimpleNamespace(
        connected=True,
        list_action=AsyncMock(return_value=(
            {"Response": "Success"},
            [{
                "Event": "OutboundRegistrationDetail",
                "ObjectName": "life-trunk",
                "Status": "Rejected",
                "ServerUri": "sip:sip.life.com.by",
            }],
        )),
    )
    state, trunks = await fetch_sip_trunks(rejected)
    assert state == "degraded"
    assert trunks[0].status == "Rejected"


async def test_fetch_sip_trunks_detects_ip_trunk_endpoints_and_ignores_extensions() -> None:
    def make_ami(life_state: str, include_life: bool = True) -> SimpleNamespace:
        endpoint_events = [
            {
                "Event": "EndpointList",
                "ObjectName": "101",
                "DeviceState": "Not in use",
                "Contacts": "101/sip:101@10.1.0.234:5060",
            },
            {
                "Event": "EndpointList",
                "ObjectName": "102",
                "DeviceState": "Unavailable",
                "Contacts": "",
            },
        ]
        if include_life:
            endpoint_events.append({
                "Event": "EndpointList",
                "ObjectName": "life-trunk",
                "DeviceState": life_state,
                "Contacts": "life-aor/sip:81.30.80.9:5060",
            })

        async def list_action(fields: dict[str, str]):
            if fields["Action"] == "PJSIPShowRegistrationsOutbound":
                return {"Response": "Error", "Message": "No objects found"}, []
            if fields["Action"] == "PJSIPShowEndpoints":
                return {"Response": "Success"}, endpoint_events
            raise AssertionError(fields)

        return SimpleNamespace(connected=True, list_action=AsyncMock(side_effect=list_action))

    # Автообнаружение: life-trunk (Not in use / In use) → ok (Registered для UI), 102 игнорируется.
    state, trunks = await fetch_sip_trunks(make_ami("Not in use"))
    assert state == "ok"
    assert trunks == [
        SipTrunkStatus(name="life-trunk", status="Registered", server_uri="sip:81.30.80.9:5060")
    ]

    state, trunks = await fetch_sip_trunks(make_ami("In use"))
    assert state == "ok"
    assert trunks[0].status == "Registered"

    # Отвал IP-транка → degraded.
    state, trunks = await fetch_sip_trunks(make_ami("Unavailable"))
    assert state == "degraded"
    assert trunks == [
        SipTrunkStatus(name="life-trunk", status="Unavailable", server_uri="sip:81.30.80.9:5060")
    ]

    # Явный список эндпоинтов: пропавший транк тоже даёт degraded (NotFound).
    state, trunks = await fetch_sip_trunks(
        make_ami("Not in use", include_life=False),
        endpoint_names=("life-trunk",),
    )
    assert state == "degraded"
    assert trunks == [SipTrunkStatus(name="life-trunk", status="NotFound")]


def test_settings_parse_sip_trunk_endpoints(monkeypatch) -> None:
    monkeypatch.setenv("TELEPHONY_SIP_TRUNK_ENDPOINTS", "")
    assert Settings(_env_file=None).sip_trunk_endpoints == ()

    monkeypatch.setenv("TELEPHONY_SIP_TRUNK_ENDPOINTS", "life-trunk, backup-sip ")
    assert Settings(_env_file=None).sip_trunk_endpoints == ("life-trunk", "backup-sip")

    monkeypatch.setenv("TELEPHONY_SIP_TRUNK_ENDPOINTS", '["life-trunk"]')
    assert Settings(_env_file=None).sip_trunk_endpoints == ("life-trunk",)


def test_alert_tracker_handles_ip_trunk_availability_transitions() -> None:
    tracker = AlertTracker(disk_threshold=85.0)
    base = SystemStatus(
        status="ok",
        db="ok",
        ami="connected",
        sip_trunks_status="ok",
        sip_trunks=[
            SipTrunkStatus(name="life-trunk", status="Not in use", server_uri="sip:81.30.80.9:5060")
        ],
        workers={"ami": "running"},
        disk=DiskStatus(
            path="/srv/recordings", available=True,
            total_bytes=100 * 1024**3, free_bytes=50 * 1024**3, used_percent=50.0,
        ),
        queues=QueueHealth(),
    )
    # Обычный переход Not in use <-> In use во время звонков не вызывает ложных алертов.
    assert tracker.evaluate(base) == []
    in_call = base.model_copy(update={
        "sip_trunks": [SipTrunkStatus(name="life-trunk", status="In use")],
    })
    assert tracker.evaluate(in_call) == []

    # Переход в Unavailable — немедленное предупреждение, повтор без спама.
    down = base.model_copy(update={
        "status": "degraded",
        "sip_trunks_status": "degraded",
        "sip_trunks": [SipTrunkStatus(name="life-trunk", status="Unavailable")],
    })
    alerts = tracker.evaluate(down)
    assert len(alerts) == 1
    assert "life-trunk: Unavailable" in alerts[0]
    assert tracker.evaluate(down) == []

    # Восстановление после перезагрузки роутера.
    recovered = tracker.evaluate(base)
    assert len(recovered) == 1
    assert "восстановлено (sip_trunks)" in recovered[0]


def test_alert_tracker_notifies_only_on_transitions_and_new_bitrix_failures() -> None:
    tracker = AlertTracker(disk_threshold=85.0)
    ok = SystemStatus(
        status="ok",
        db="ok",
        ami="connected",
        sip_trunks_status="ok",
        sip_trunks=[SipTrunkStatus(name="life-trunk", status="Registered")],
        workers={"ami": "running", "bitrix-delivery": "running"},
        disk=DiskStatus(
            path="/srv/recordings", available=True,
            total_bytes=100 * 1024**3, free_bytes=50 * 1024**3, used_percent=50.0,
        ),
        queues=QueueHealth(bitrix_failed=1, bitrix_uncertain=0),
    )
    assert tracker.evaluate(ok) == []

    # Первая проверка с отключённым AMI ещё не шлёт алерт (защита от краткого реконнекта).
    ami_drop_1 = ok.model_copy(update={"status": "degraded", "ami": "disconnected"})
    assert tracker.evaluate(ami_drop_1) == []

    # Вторая подряд — шлёт предупреждение, третья — не спамит.
    alerts = tracker.evaluate(ami_drop_1)
    assert len(alerts) == 1 and "AMI" in alerts[0]
    assert tracker.evaluate(ami_drop_1) == []

    # Проблемы с транком, диском, воркером и новая ошибка Bitrix24.
    broken = ok.model_copy(update={
        "status": "degraded",
        "sip_trunks_status": "degraded",
        "sip_trunks": [SipTrunkStatus(name="life-trunk", status="Rejected")],
        "workers": {"ami": "running", "bitrix-delivery": "failed"},
        "disk": DiskStatus(
            path="/srv/recordings", available=True,
            total_bytes=100 * 1024**3, free_bytes=10 * 1024**3, used_percent=90.0,
        ),
        "queues": QueueHealth(bitrix_failed=2, bitrix_uncertain=1),
    })
    messages = tracker.evaluate(broken)
    joined = "\n".join(messages)
    assert "восстановлено (ami)" in joined
    assert "life-trunk: Rejected" in joined
    assert "bitrix-delivery" in joined
    assert "90.0%" in joined
    assert "ошибок 2, неопределённых 1" in joined

    # Повторный снимок того же состояния не дублирует сообщения.
    assert tracker.evaluate(broken) == []

    # Восстановление всех компонентов.
    recovered = tracker.evaluate(
        ok.model_copy(update={"queues": QueueHealth(bitrix_failed=2, bitrix_uncertain=1)})
    )
    assert len(recovered) == 3
    assert all("восстановлено" in msg for msg in recovered)


async def test_worker_statuses_reports_running_and_failed_tasks() -> None:
    async def sleeper() -> None:
        await asyncio.sleep(10)

    async def crasher() -> None:
        raise RuntimeError("boom")

    running = asyncio.create_task(sleeper())
    failed = asyncio.create_task(crasher())
    await asyncio.sleep(0)
    try:
        assert worker_statuses({"a": running, "b": failed}) == {"a": "running", "b": "failed"}
    finally:
        running.cancel()
        try:
            await running
        except asyncio.CancelledError:
            pass


async def test_system_status_endpoint_requires_admin_and_returns_snapshot(
    monkeypatch, admin_session, tmp_path,
) -> None:
    ami = SimpleNamespace(
        connected=True,
        list_action=AsyncMock(return_value=(
            {"Response": "Success"},
            [{
                "Event": "OutboundRegistrationDetail",
                "ObjectName": "life-trunk",
                "Status": "Registered",
                "ServerUri": "sip:life.by",
            }],
        )),
    )
    monkeypatch.setattr(app.state, "ami", ami, raising=False)
    monkeypatch.setattr(app.state, "tasks", {}, raising=False)
    monkeypatch.setattr("app.services.monitoring.database_is_up", AsyncMock(return_value=True))
    monkeypatch.setattr(
        "app.services.monitoring.recordings_disk_status",
        lambda path: DiskStatus(
            path=str(path), available=True,
            total_bytes=100 * 1024**3, free_bytes=60 * 1024**3, used_percent=40.0,
        ),
    )
    monkeypatch.setattr("app.api.system.get_settings", lambda: Settings(recordings_dir=tmp_path))

    jobs_row = SimpleNamespace(transcription_pending=2, transcription_failed=1, summary_failed=0)
    deliveries_row = SimpleNamespace(bitrix_failed=1, bitrix_uncertain=2)

    async def db_session():
        yield AsyncMock(
            execute=AsyncMock(side_effect=[
                SimpleNamespace(one=lambda: jobs_row),
                SimpleNamespace(one=lambda: deliveries_row),
            ])
        )

    monkeypatch.setitem(app.dependency_overrides, get_session, db_session)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as api:
        response = await api.get("/api/system/status")

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "ok"
    assert data["db"] == "ok"
    assert data["ami"] == "connected"
    assert data["sip_trunks_status"] == "ok"
    assert data["sip_trunks"][0]["name"] == "life-trunk"
    assert data["disk"]["available"] is True
    assert data["queues"] == {
        "transcription_pending": 2,
        "transcription_failed": 1,
        "summary_failed": 0,
        "bitrix_failed": 1,
        "bitrix_uncertain": 2,
    }


async def test_telegram_notifier_validates_config_and_sends_messages() -> None:
    token = "123456789:AAH_test_bot_token_1234567890"
    sent = []

    def respond(request: httpx.Request) -> httpx.Response:
        sent.append((str(request.url), json.loads(request.content)))
        if "fail" in sent[-1][1]["text"]:
            return httpx.Response(502)
        return httpx.Response(200, json={"ok": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        with pytest.raises(ValueError):
            TelegramNotifier(http, "bad-token", "12345")
        with pytest.raises(ValueError):
            TelegramNotifier(http, token, "not-a-chat-id")

        notifier = TelegramNotifier(http, token, "-1001234567890")
        await notifier.send("SAVT Телефония — предупреждение: тест")
        with pytest.raises(TelegramAlertError) as exc:
            await notifier.send("fail")
        assert token not in str(exc.value)

    assert sent[0] == (
        f"https://api.telegram.org/bot{token}/sendMessage",
        {
            "chat_id": "-1001234567890",
            "text": "SAVT Телефония — предупреждение: тест",
            "disable_web_page_preview": True,
        },
    )


async def test_system_queue_items_endpoint_returns_failed_summaries_and_bitrix(
    monkeypatch, admin_session,
) -> None:
    from datetime import UTC, datetime

    started = datetime(2026, 12, 18, 5, 50, tzinfo=UTC)
    call = SimpleNamespace(
        id=157,
        started_at=started,
        direction="incoming",
        caller="+375296081350",
        caller_raw="+375296081350",
        sector=2,
        outcome="bot_answered",
    )
    job = SimpleNamespace(
        summary_status="failed",
        summary_error="Превышен таймаут модели",
        summary_retry_count=3,
        transcription_status="completed",
        last_error=None,
        retry_count=0,
    )
    delivery = SimpleNamespace(
        status="uncertain",
        last_error="Таймаут ответа Bitrix24",
        attempts=2,
        destination="deal",
        target_id=4512,
        part=1,
        parts=2,
    )

    session = AsyncMock(
        scalar=AsyncMock(side_effect=[2, 1]),
        execute=AsyncMock(side_effect=[
            SimpleNamespace(all=lambda: [(job, call)]),
            SimpleNamespace(all=lambda: [(delivery, call)]),
        ]),
    )

    async def db_session():
        yield session

    monkeypatch.setitem(app.dependency_overrides, get_session, db_session)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as api:
        summary_resp = await api.get("/api/system/queues/summary_failed")
        bitrix_resp = await api.get("/api/system/queues/bitrix_uncertain")
        invalid_resp = await api.get("/api/system/queues/unknown_kind")

    assert summary_resp.status_code == 200
    assert summary_resp.json() == {
        "kind": "summary_failed",
        "total": 2,
        "items": [{
            "call_id": 157,
            "started_at": "2026-12-18T05:50:00Z",
            "direction": "incoming",
            "caller": "+375296081350",
            "sector": 2,
            "sector_name": "Наладка",
            "outcome": "bot_answered",
            "status": "failed",
            "error": "Превышен таймаут модели",
            "retry_count": 3,
            "destination": None,
            "target_id": None,
            "part": None,
            "parts": None,
        }],
    }

    assert bitrix_resp.status_code == 200
    bitrix_item = bitrix_resp.json()["items"][0]
    assert bitrix_item["status"] == "uncertain"
    assert bitrix_item["destination"] == "deal"
    assert bitrix_item["target_id"] == 4512
    assert bitrix_item["part"] == 1
    assert bitrix_item["parts"] == 2
    assert invalid_resp.status_code == 422
