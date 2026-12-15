import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.db.models import BitrixContact
from app.db.session import get_session
from app.main import app
from app.services.bitrix import Bitrix, BitrixError
from app.services.bitrix_contacts import _contact_values, _station_numbers, import_contacts


async def test_contact_pages_advance_by_id_until_empty():
    pages = {0: [{"id": 17}, {"id": 29}], 29: [{"id": 50}], 50: []}
    visited = []

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("crm.item.list.json")
        params = json.loads(request.content)
        assert params["entityTypeId"] == 3 and params["select"] == ["*"]
        assert params["order"] == {"id": "ASC"} and params["start"] == 0
        cursor = params["filter"][">id"]
        visited.append(cursor)
        return httpx.Response(200, json={"result": {"items": pages[cursor]}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        bitrix = Bitrix(http, "https://crm.test/rest/1/fake-secret/")
        ids = [item["id"] async for page in bitrix.contact_pages() for item in page]
        assert ids == [17, 29, 50]
    assert visited == [0, 29, 50]


async def test_contact_pages_reject_nonadvancing_cursor():
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(
        200, json={"result": {"items": [{"id": 7}, {"id": 7}]}},
    ))) as http:
        bitrix = Bitrix(http, "https://crm.test/rest/1/fake-secret/")
        with pytest.raises(BitrixError):
            await anext(bitrix.contact_pages())


def test_contact_numbers_are_normalized_for_station():
    values = _contact_values({
        "id": "7", "name": "Анна", "lastName": "Иванова",
        "fm": [
            {"typeId": "PHONE", "value": "8 (029) 123-45-67"},
            {"typeId": "PHONE", "value": "+375291234567"},
            {"typeId": "PHONE", "value": "104"},
            {"typeId": "EMAIL", "value": "test@example.test"},
        ],
    }, datetime.now(UTC))
    assert values["name"] == "Иванова Анна"
    assert values["phones"] == ["+375291234567"]
    assert _station_numbers([values["phones"], ["+375291234567", "+74951234567"]]) == {
        "375291234567", "80291234567", "74951234567",
    }


async def test_contact_listing_filters_phone_less_rows_before_count_and_pagination(
    monkeypatch, admin_session,
):
    now = datetime.now(UTC)
    contact = BitrixContact(id=7, name="Анна", phones=["+375291234567"], skip_bot=False)

    @asynccontextmanager
    async def begin():
        yield

    db = SimpleNamespace(
        begin=begin, scalar=AsyncMock(side_effect=[1, now]),
        scalars=AsyncMock(return_value=[contact]),
    )
    monkeypatch.setitem(app.dependency_overrides, get_session, lambda: db)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as api:
        response = await api.get("/api/contacts", params={"q": "Анна", "limit": 1})

    assert response.status_code == 200
    assert response.json()["total"] == 1
    assert [item["id"] for item in response.json()["items"]] == [7]
    for query in (db.scalar.await_args_list[0].args[0], db.scalars.await_args.args[0]):
        sql = str(query.compile(compile_kwargs={"literal_binds": True}))
        assert "cardinality(bitrix_contacts.phones) > 0" in sql


async def test_import_contacts_refuses_to_wipe_nonempty_directory_on_empty_response(
    monkeypatch,
) -> None:
    class EmptyBitrix:
        async def contact_pages(self):
            if False:
                yield []

    existing_id: int | None = 17
    db = SimpleNamespace(
        scalar=AsyncMock(side_effect=lambda *args, **kwargs: existing_id),
        execute=AsyncMock(),
    )

    @asynccontextmanager
    async def begin():
        yield db

    monkeypatch.setattr("app.services.bitrix_contacts.SessionLocal", SimpleNamespace(begin=begin))

    with pytest.raises(BitrixError):
        await import_contacts(EmptyBitrix())
    db.execute.assert_not_awaited()

    existing_id = None
    assert await import_contacts(EmptyBitrix()) == 0
    db.execute.assert_not_awaited()
