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
