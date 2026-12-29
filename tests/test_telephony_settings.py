from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from app.ami.astdb import AstDB
from app.db.models import Call, CallOutputSettings
from app.db.session import get_session
from app.main import app
from app.services.telephony_settings import StationSettings


class Station:
    connected = True

    def __init__(self) -> None:
        self.values = {
            ("savt", "work_days"): "fri-mon&wed",
            ("savt", "work_hours"): "2200-0559",
            ("savt", "queue_wait"): "180",
            ("savt", "department_routes"): "keep",
            ("savt-holiday", "20261231"): "1",
        }
        self.writes = []

    async def list_action(self, fields):
        family = fields["Family"]
        if fields["Action"] == "DBGet":
            value = self.values.get((family, fields["Key"]))
            if value is None:
                return {"Response": "Error", "Message": "Database entry not found"}, []
            return {"Response": "Success"}, [{"Event": "DBGetResponse", "Val": value}]
        assert fields["Action"] == "DBGetTree"
        return {"Response": "Success"}, [
            {"Event": "DBGetTreeResponse", "Key": f"/{family}/{key}", "Val": value}
            for (section, key), value in self.values.items() if section == family
        ]

    async def send_action(self, fields):
        self.writes.append(fields)
        key = (fields["Family"], fields["Key"])
        if fields["Action"] == "DBPut":
            self.values[key] = fields["Val"]
        else:
            assert fields["Action"] == "DBDel"
            if self.values.pop(key, None) is None:
                return {"Response": "Error", "Message": "Database entry could not be deleted"}
        return {"Response": "Success"}


@pytest.fixture
def station(monkeypatch) -> Station:
    station = Station()
    monkeypatch.setattr(
        app.state, "station_settings", StationSettings(AstDB(station)), raising=False
    )
    return station


@pytest.mark.usefixtures("admin_session")
async def test_settings_api_reads_existing_values_and_saves_one_update(station: Station) -> None:
    url = "/api/settings/telephony"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as api:
        current = await api.get(url)
        assert current.status_code == 200
        settings = current.json()
        assert settings["work_days"] == ["mon", "wed", "fri", "sat", "sun"]
        assert (settings["opens_at"], settings["closes_at"]) == ("22:00", "06:00")
        assert settings["queue_wait_seconds"] == 180

        invalid = await api.put(url, json={**settings, "default_sector": 6})
        assert invalid.status_code == 422
        assert not station.writes

        updated = {
            **settings, "work_days": ["mon", "wed"], "opens_at": "08:00",
            "closes_at": "17:00", "queue_wait_seconds": None, "ring_time_seconds": 23,
        }
        saved = await api.put(url, json=updated)
        assert saved.status_code == 200
        assert saved.json() == updated
        assert len(station.writes) == 1
        assert station.values["savt", "telephony_settings"] == (
            "mon&wed|0800-1659|3|6|1|0|23|120|5"
        )
        assert station.values["savt", "department_routes"] == "keep"
        assert (await api.get(url)).json() == updated


@pytest.mark.usefixtures("admin_session")
async def test_voice_bot_switch_uses_the_existing_astdb_flag(station: Station) -> None:
    url = "/api/settings/voice-bot"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as api:
        assert (await api.get(url)).json() == {"mode": "off", "enabled": False}
        assert (await api.put(url, json={"enabled": "false"})).status_code == 422
        assert not station.writes

        for mode, value in (
            ("always", "1"),
            ("workhours", "workhours"),
            ("afterhours", "afterhours"),
            ("off", "0"),
        ):
            response = await api.put(url, json={"mode": mode})
            assert response.status_code == 200
            assert station.values["savt", "voice_bot_enabled"] == value
            assert (await api.get(url)).json() == {"mode": mode, "enabled": mode != "off"}

        assert (await api.put(url, json={"enabled": True})).json()["mode"] == "always"

        assert station.values["savt", "department_routes"] == "keep"
        station.connected = False
        assert (await api.get(url)).status_code == 503


@pytest.mark.usefixtures("admin_session")
async def test_blacklist_manages_normalized_numbers_and_existing_keys(station: Station) -> None:
    url = "/api/settings/blacklist"
    station.values["savt-blacklist", "80291112233"] = "1"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as api:
        for invalid in ("1001", "+375291234567\nAction: DBPut"):
            assert (await api.post(url, json={"number": invalid})).status_code == 422
        assert not station.writes

        for formatted in ("+375 (29) 123-45-67", "80291234567"):
            added = await api.post(url, json={"number": formatted})
            assert added.status_code == 200
            assert added.json() == {"number": "375291234567"}
        assert (await api.get(url)).json() == {"numbers": ["375291234567", "80291112233"]}

        for key in ("375291234567", "375291234567", "80291112233"):
            assert (await api.delete(f"{url}/{key}")).status_code == 204
        assert (await api.get(url)).json() == {"numbers": []}
        station.connected = False
        assert (await api.get(url)).status_code == 503


@pytest.mark.usefixtures("admin_session")
async def test_history_modal_reads_block_for_its_caller(station, monkeypatch) -> None:
    async def session():
        yield AsyncMock(get=AsyncMock(return_value=Call(
            caller="+375291234567", caller_raw="80291234567",
        )))

    station.values["savt-blacklist", "80291234567"] = "1"
    station.values["savt-blacklist", "375291112233"] = "1"
    monkeypatch.setitem(app.dependency_overrides, get_session, session)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as api:
        response = await api.get("/api/calls/135/blacklist")
    assert response.status_code == 200
    assert response.json() == {"number": "+375291234567", "blocked_keys": ["80291234567"]}


@pytest.mark.usefixtures("admin_session")
async def test_call_outputs_switch_uses_database_without_asterisk(monkeypatch) -> None:
    database = AsyncMock()

    async def session():
        yield database

    monkeypatch.setitem(app.dependency_overrides, get_session, session)
    monkeypatch.setattr(app.state, "station_settings", None, raising=False)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as api:
        url = "/api/settings/call-outputs"
        database.scalar.return_value = CallOutputSettings(
            summary_enabled=True, bitrix_enabled=True, bitrix_content="summary",
        )
        assert (await api.get(url)).json() == {
            "enabled": True, "summary_enabled": True, "bitrix_enabled": True,
            "bitrix_content": "summary",
        }
        assert (await api.put(url, json={"enabled": "false"})).status_code == 422
        assert (await api.put(url, json={"summary_enabled": None})).status_code == 422
        assert (await api.put(url, json={})).status_code == 422
        database.scalars.assert_not_awaited()

        database.scalars.return_value = Mock(one=lambda: CallOutputSettings(
            summary_enabled=False, bitrix_enabled=True, bitrix_content="transcript",
        ))
        result = await api.put(url, json={"summary_enabled": False, "bitrix_content": "transcript"})
        assert result.status_code == 200
        assert result.json() == {
            "enabled": False, "summary_enabled": False, "bitrix_enabled": True,
            "bitrix_content": "transcript",
        }
        statement = database.scalars.call_args.args[0]
        assert "bitrix_enabled = excluded.bitrix_enabled" not in str(statement)
        assert statement.compile().params["summary_enabled"] is False
        database.commit.assert_awaited_once()


@pytest.mark.usefixtures("admin_session")
async def test_holiday_api_applies_to_existing_astdb_calendar(station: Station) -> None:
    url = "/api/settings/holidays"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as api:
        assert (await api.get(url)).json() == {"dates": ["2026-12-31"]}
        assert (await api.put(f"{url}/2026-12-30")).status_code == 204
        assert station.values["savt-holiday", "20261230"] == "1"
        assert (await api.get(url)).json() == {"dates": ["2026-12-30", "2026-12-31"]}
        for _ in range(2):
            deleted = await api.delete(f"{url}/2026-12-31")
            assert deleted.status_code == 204
            assert not deleted.content
        assert (await api.get(url)).json() == {"dates": ["2026-12-30"]}
        assert (await api.put(f"{url}/2026-02-30")).status_code == 422

        station.connected = False
        assert (await api.get(url)).status_code == 503
