import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from app.config import Settings
from app.db.models import BitrixDelivery, Call, CallOutputSettings, RecordingJob
from app.services.bitrix import Bitrix, BitrixError, CallerCard
from app.services.bitrix_delivery import (
    _delivery_message,
    _message,
    _reconcile,
    deliver_next,
    destinations,
    route_next,
)
from app.services.yandexgpt import CallSummary

_WEBHOOK = "https://portal.example/rest/1/test-hook/"
_SUMMARY = CallSummary(topic="Уточнение сроков", agreements=[], next_steps=[], deal_code="26_127")


@pytest.mark.parametrize("bot_id", [None, 339])
@pytest.mark.parametrize("status", [200, 403])
async def test_bitrix_delivery_stores_receipt_or_rejection(monkeypatch, status, bot_id) -> None:
    call = Call(id=75, started_at=datetime.now(UTC))
    delivery = BitrixDelivery(call_id=75, destination="chat", target_id=245, part=1,
                              status="pending")
    state = CallOutputSettings(summary_enabled=True, bitrix_enabled=True, bitrix_content="summary")
    session = SimpleNamespace(
        scalar=AsyncMock(return_value=state),
        execute=AsyncMock(return_value=Mock(first=lambda: (delivery, call, _SUMMARY.model_dump()))),
        get=AsyncMock(return_value=delivery),
    )

    @asynccontextmanager
    async def begin():
        yield session

    monkeypatch.setattr("app.services.bitrix_delivery.SessionLocal", SimpleNamespace(begin=begin))

    def respond(request):
        body = json.loads(request.content)
        if bot_id is None:
            assert request.url.path.endswith("/im.message.add.json")
            assert body["DIALOG_ID"] == "245"
            message, result = body["MESSAGE"], 363295
        else:
            assert request.url.path.endswith("/imbot.v2.Chat.Message.send.json")
            assert (body["botId"], body["botToken"], body["dialogId"]) == (339, "test-bot", "245")
            message, result = body["fields"]["message"], {"id": 363295}
        assert message.startswith("SAVT-CALL-75-")
        assert "Уточнение сроков" in message
        response = {"result": result} if status == 200 else {"error": "DENIED"}
        return httpx.Response(status, json=response)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = Bitrix(http, _WEBHOOK, bot_id=bot_id, bot_token="test-bot" if bot_id else "")
        assert await deliver_next(client, call_id=75)

    session.get.assert_awaited_once_with(BitrixDelivery, (75, "chat", 245, 1), with_for_update=True)
    assert 75 in session.execute.call_args.args[0].compile().params.values()
    assert delivery.sender_bot_id == bot_id
    if status == 200:
        assert delivery.status == "sent"
        assert delivery.external_id == 363295 and delivery.last_error is None
    else:
        assert delivery.status == "failed" and delivery.external_id is None
        assert "HTTP 403" in delivery.last_error


async def test_bot_delivery_without_receipt_stays_uncertain() -> None:
    delivery = BitrixDelivery(
        destination="chat", target_id=245, sender_bot_id=339, status="sending",
    )
    bitrix = AsyncMock(spec=Bitrix)
    await _reconcile(delivery, bitrix, "SAVT-CALL-75-1")
    assert delivery.status == "uncertain"
    bitrix.find_sent.assert_not_awaited()


@pytest.mark.parametrize("kind", ["contact", "deal"])
async def test_service_webhook_posts_and_checks_crm_comment(kind) -> None:
    def respond(request):
        assert request.url.path.startswith("/rest/7/test-service/")
        if request.url.path.endswith("crm.timeline.comment.add.json"):
            assert json.loads(request.content)["fields"] == {
                "ENTITY_TYPE": kind, "ENTITY_ID": 8903, "COMMENT": "marker\nТекст",
            }
            return httpx.Response(200, json={"result": 71})
        assert request.url.path.endswith("crm.timeline.comment.list.json")
        return httpx.Response(200, json={"result": [{"ID": 71, "COMMENT": "marker\nТекст"}]})

    service = "https://portal.example/rest/7/test-service/"
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        bitrix = Bitrix(
            http, _WEBHOOK, bot_id=339, bot_token="test-bot", crm_write_webhook=service,
        )
        assert await bitrix.send(kind, 8903, "marker\nТекст") == 71
        assert await bitrix.find_sent(kind, 8903, "marker") == 71


async def test_bot_config_never_uses_personal_webhook_for_new_crm_comments(monkeypatch) -> None:
    state = CallOutputSettings(summary_enabled=True, bitrix_enabled=True, bitrix_content="summary")
    session = SimpleNamespace(
        scalar=AsyncMock(return_value=state),
        execute=AsyncMock(return_value=Mock(first=lambda: None)),
    )

    @asynccontextmanager
    async def begin():
        yield session

    monkeypatch.setattr("app.services.bitrix_delivery.SessionLocal", SimpleNamespace(begin=begin))
    respond = Mock(
        side_effect=AssertionError("Новый комментарий не должен уйти через личный вебхук"),
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = Bitrix(http, _WEBHOOK, bot_id=339, bot_token="test-bot")
        with pytest.raises(BitrixError, match="вебхук служебного пользователя"):
            await client.send("contact", 8903, "marker")
        assert not await deliver_next(client)
        params = session.execute.call_args.args[0].compile().params
        assert "chat" in params.values()
        assert "sending" in params.values()
    respond.assert_not_called()


async def test_service_webhook_requires_another_user() -> None:
    async with httpx.AsyncClient() as http:
        with pytest.raises(ValueError, match="принадлежать служебному пользователю"):
            Bitrix(http, _WEBHOOK, crm_write_webhook="https://portal.example/rest/1/other-hook/")


async def test_routes_full_transcript_without_summary_and_keeps_all_parts(monkeypatch) -> None:
    transcript = ("[00:02] Клиент: По проекту 26_127.\n" * 500) + "Сотрудник: До свидания."
    call = Call(id=75, started_at=datetime.now(UTC))
    job = RecordingJob(
        call_id=call.id, transcription_status="completed", transcript=transcript,
        summary_status="pending", summary=None, bitrix_routing_status="pending",
    )
    settings = CallOutputSettings(
        summary_enabled=False, bitrix_enabled=True, bitrix_content="transcript",
    )
    in_tx = False
    tx_count = 0
    session = SimpleNamespace(
        scalar=AsyncMock(return_value=settings),
        execute=AsyncMock(return_value=Mock(first=lambda: (job, call))),
        get=AsyncMock(return_value=job),
        add_all=Mock(),
    )

    @asynccontextmanager
    async def begin():
        nonlocal in_tx, tx_count
        tx_count += 1
        in_tx = True
        try:
            yield session
        finally:
            in_tx = False

    monkeypatch.setattr("app.services.bitrix_delivery.SessionLocal", SimpleNamespace(begin=begin))
    client = AsyncMock(spec=Bitrix)

    async def find_deal(*args):
        assert not in_tx, "Сетевой запрос в Bitrix24 не должен идти внутри транзакции БД"
        return 55

    client.find_deal.side_effect = find_deal
    assert await route_next(client, Settings())
    assert tx_count == 2
    client.find_deal.assert_awaited_once_with(Settings().bitrix_deal_code_field, "26_127")
    assert job.bitrix_routing_status == "resolved"
    deliveries = session.add_all.call_args.args[0]
    assert len(deliveries) > 1
    assert "".join(delivery.transcript_part for delivery in deliveries) == transcript
    for part, delivery in enumerate(deliveries, 1):
        assert (delivery.part, delivery.parts, delivery.target_id) == (part, len(deliveries), 55)
        message = _delivery_message(f"SAVT-CALL-75-1-PART-{part}", delivery, call, None)
        assert f"часть {part}/{len(deliveries)}" in message
        assert len(message.encode("utf-16-le")) // 2 < 20_000
    assert "Сотрудник: До свидания." in message

    settings.bitrix_enabled = False
    settings.summary_enabled = True
    session.execute.reset_mock()
    assert not await route_next(client, Settings())
    session.execute.assert_not_awaited()


async def test_deal_and_all_distinct_contact_owners() -> None:
    client = AsyncMock(spec=Bitrix)
    client.find_deal.return_value = 55
    client.find_by_phone.return_value = [11, 12, 13]
    client.caller_cards.return_value = [
        CallerCard(11, "Первый [USER=50]", 7),
        CallerCard(12, "Второй", 7),
        CallerCard(13, "Третий", 8),
    ]
    client.card_url.side_effect = lambda kind, id: (
        f"https://portal.example/crm/{kind}/details/{id}/"
    )
    call = Call(caller="+375291234567", caller_raw="80291234567")

    targets = await destinations(call, _SUMMARY.deal_code, client, Settings())

    assert set(targets) == {("deal", 55), ("chat", 7), ("chat", 8)}
    assert targets["deal", 55] == (
        "Совпадения по номеру: "
        "[URL=https://portal.example/crm/contact/details/11/]Первый ［USER=50］[/URL], "
        "[URL=https://portal.example/crm/contact/details/12/]Второй[/URL], "
        "[URL=https://portal.example/crm/contact/details/13/]Третий[/URL]"
    )
    assert targets["chat", 7] == (
        "Совпадения по номеру: [URL=https://portal.example/crm/contact/details/11/]"
        "Первый ［USER=50］[/URL], [URL=https://portal.example/crm/contact/details/12/]Второй[/URL]"
    )
    assert targets["chat", 8] == (
        "Совпадения по номеру: [URL=https://portal.example/crm/contact/details/13/]Третий[/URL]"
    )
    marker = "SAVT-CALL-1-123"
    assert _message(marker, _SUMMARY, targets["chat", 7]).splitlines()[1] == targets["chat", 7]
    kind, numbers = client.find_by_phone.await_args.args
    assert kind == "contact"
    assert {"+375291234567", "375291234567", "80291234567"}.issubset(numbers)


async def test_confirmed_call_object_takes_priority_over_transcript_code() -> None:
    client = AsyncMock(spec=Bitrix)
    call = Call(
        object_lookup={
            "number": "25_125_2",
            "status": "found",
            "match": {"kind": "cabinet", "bitrix_deal_id": "4582"},
        }
    )

    targets = await destinations(call, _SUMMARY.deal_code, client, Settings())
    assert targets == {("deal", 4582): "Кто звонил: номер скрыт или недоступен"}
    client.find_deal.assert_not_awaited()


async def test_deal_owner_gets_personal_chat_and_deal_comment_includes_caller() -> None:
    client = AsyncMock(spec=Bitrix)
    client.find_by_phone.return_value = []
    client.caller_cards.side_effect = lambda kind, ids: (
        [CallerCard(55, "Сделка 26_126", 22)] if kind == "deal" else []
    )
    call = Call(
        id=90,
        started_at=datetime.now(UTC),
        caller="+375291234567",
        sector=2,
        object_lookup={
            "number": "2026_126-1",
            "status": "found",
            "match": {"kind": "cabinet", "bitrix_deal_id": "55"},
        },
    )

    targets = await destinations(call, None, client, Settings(bitrix_sector_recipients={2: 19}))

    assert targets == {
        ("deal", 55): "Кто звонил: +375291234567",
        ("chat", 22): "Кто звонил: +375291234567",
    }
    deal_delivery = BitrixDelivery(
        call_id=90, destination="deal", target_id=55, part=1, parts=1,
        caller_details=targets["deal", 55],
    )
    comment = _delivery_message("SAVT-CALL-90-1", deal_delivery, call, _SUMMARY.model_dump())
    assert comment.splitlines()[1] == "Кто звонил: +375291234567"


async def test_company_fallback_if_deal_and_contact_do_not_resolve() -> None:
    client = AsyncMock(spec=Bitrix)
    client.find_deal.return_value = None
    client.find_by_phone.side_effect = [[], [31]]
    client.caller_cards.return_value = [CallerCard(31, "Компания", 8)]
    client.card_url.return_value = "https://portal.example/crm/company/details/31/"

    targets = await destinations(
        Call(caller="+375291234567"), _SUMMARY.deal_code, client, Settings(),
    )

    assert targets == {
        ("company", 31): None,
        (
            "chat",
            8,
        ): "Кто звонил: [URL=https://portal.example/crm/company/details/31/]Компания[/URL]",
    }
    assert [args.args[0] for args in client.find_by_phone.await_args_list] == ["contact", "company"]


async def test_hidden_number_uses_sector_recipient_without_creating_crm_card() -> None:
    client = AsyncMock(spec=Bitrix)
    targets = await destinations(
        Call(sector=4), None, client, Settings(bitrix_sector_recipients={4: 19})
    )

    assert targets == {("chat", 19): "Кто звонил: номер скрыт или недоступен"}
    client.find_by_phone.assert_not_awaited()


async def test_unknown_number_appears_in_chat_for_sector_recipient() -> None:
    client = AsyncMock(spec=Bitrix)
    client.find_by_phone.return_value = []
    targets = await destinations(
        Call(caller="+375291234567", sector=4),
        None,
        client,
        Settings(bitrix_sector_recipients={4: 19}),
    )

    assert targets == {("chat", 19): "Кто звонил: +375291234567"}


async def test_contact_details_include_name_and_link_without_webhook_credentials() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        params = json.loads(request.content)
        assert params["select"] == ["id", "assignedById", "name", "lastName"]
        return httpx.Response(
            200,
            json={
                "result": {
                    "items": [
                        {"id": "35", "assignedById": "7", "name": "Тест", "lastName": "Контакт"},
                    ]
                }
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        bitrix = Bitrix(http, _WEBHOOK)
        assert await bitrix.caller_cards("contact", [35]) == [CallerCard(35, "Тест Контакт", 7)]
        assert bitrix.card_url("contact", 35) == "https://portal.example/crm/contact/details/35/"


async def test_deal_search_rejects_an_ambiguous_result() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/crm.item.list.json")
        payload = json.loads(request.content)
        assert payload["filter"] == {"=ufCrm_TEST": "26_127"}
        return httpx.Response(
            200, json={"result": {"items": [{"id": 55, "ufCrm_TEST": "26_127"}]}, "total": 2}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        assert await Bitrix(http, _WEBHOOK).find_deal("UF_CRM_TEST", "26_127") is None


async def test_deal_search_selects_id_and_original_code_in_camel_case() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        field = "ufCrm_1730705809359"
        assert payload["useOriginalUfNames"] == "N"
        assert payload["select"] == ["id", field]
        assert payload["filter"] == {f"={field}": "26_127"}
        return httpx.Response(
            200, json={"result": {"items": [{"id": 55, field: "26_127"}]}, "total": 1}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        assert await Bitrix(http, _WEBHOOK).find_deal("UF_CRM_1730705809359", "26_127") == 55


async def test_send_timeout_has_an_uncertain_result() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/im.message.add.json")
        assert json.loads(request.content)["DIALOG_ID"] == "41"
        raise httpx.ReadTimeout("mock timeout", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        with pytest.raises(BitrixError) as caught:
            await Bitrix(http, _WEBHOOK).send("chat", 41, "Test summary")
    assert caught.value.uncertain
    assert not caught.value.retryable
