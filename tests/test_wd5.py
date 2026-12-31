# pylint: disable=protected-access
# mypy: disable-error-code=attr-defined
"""Integration test for the WD5API class."""

import json
from unittest.mock import patch

import aiohttp
import pytest
from aresponses import Response, ResponsesMockServer

from ojmicroline_thermostat import (
    WD5API,
    WG4API,
    OJMicroline,
    OJMicrolineAuthError,
    OJMicrolineError,
    OJMicrolineResultsError,
    Thermostat,
)
from ojmicroline_thermostat.const import REGULATION_COMFORT, REGULATION_MANUAL

from . import load_fixtures


@pytest.mark.asyncio
async def test_login(aresponses: ResponsesMockServer) -> None:
    """Test the login method."""
    aresponses.add(
        "ojmicroline.test.host",
        "/api/UserProfile/SignIn",
        "POST",
        Response(
            status=200,
            headers={"Content-Type": "application/json"},
            text=json.dumps({"SessionId": "f00br4", "UserName": "py", "ErrorCode": 0}),
        ),
    )
    async with aiohttp.ClientSession() as session:
        api = WD5API(
            host="ojmicroline.test.host",
            api_key="ap1-k3y-v3ry-s3cret",
            customer_id=1337,
            username="py",
            password="test",
        )
        client = OJMicroline(api=api, session=session)

        await client.login()
        assert api._session_calls_left == api._session_calls
        assert api._session_id == "f00br4"


@pytest.mark.asyncio
async def test_login_failed(aresponses: ResponsesMockServer) -> None:
    """Test the login method when it fails."""
    aresponses.add(
        "ojmicroline.test.host",
        "/api/UserProfile/SignIn",
        "POST",
        Response(
            status=200,
            headers={"Content-Type": "application/json"},
            text=json.dumps({"ErrorCode": 1}),
        ),
    )
    async with aiohttp.ClientSession() as session:
        api = WD5API(
            host="ojmicroline.test.host",
            api_key="ap1-k3y-v3ry-s3cret",
            customer_id=1337,
            username="py",
            password="test",
        )
        client = OJMicroline(api=api, session=session)

        with pytest.raises(OJMicrolineAuthError):
            await client.login()

        assert api._session_calls_left == -1
        assert api._session_id is None


@pytest.mark.asyncio
async def test_get_thermostats(aresponses: ResponsesMockServer) -> None:
    """Test get thermostats function and make sure fields are set."""
    aresponses.add(
        "ojmicroline.test.host",
        "/api/Group/GroupContents",
        "GET",
        Response(
            status=200,
            headers={"Content-Type": "application/json"},
            text=load_fixtures("wd5_group.json"),
        ),
    )
    aresponses.add(
        "ojmicroline.test.host",
        "/api/EnergyUsage/GetEnergyUsage",
        "POST",
        Response(
            status=200,
            headers={"Content-Type": "application/json"},
            text=load_fixtures("energy.json"),
        ),
    )
    aresponses.add(
        "ojmicroline.test.host",
        "/api/EnergyUsage/GetEnergyUsage",
        "POST",
        Response(
            status=200,
            headers={"Content-Type": "application/json"},
            text=load_fixtures("energy.json"),
        ),
    )

    async with aiohttp.ClientSession() as session:
        api = WD5API(
            host="ojmicroline.test.host",
            api_key="ap1-k3y-v3ry-s3cret",
            customer_id=1337,
            username="py",
            password="test",
        )
        api._session_calls_left = 300
        api._session_id = "f00b4r"
        client = OJMicroline(api=api, session=session)

        thermostats: list[Thermostat] = await client.get_thermostats()

        assert thermostats is not None
        for item in thermostats:
            assert item.serial_number is not None


@pytest.mark.asyncio
async def test_get_thermostats_json(aresponses: ResponsesMockServer) -> None:
    """The thermostats are also available as the API returns them."""
    for body in (load_fixtures("wd5_group.json"), json.dumps({"ErrorCode": 1})):
        aresponses.add(
            "ojmicroline.test.host",
            "/api/Group/GroupContents",
            "GET",
            Response(
                status=200,
                headers={"Content-Type": "application/json"},
                text=body,
            ),
        )

    async with aiohttp.ClientSession() as session:
        api = WD5API(
            host="ojmicroline.test.host",
            api_key="ap1-k3y-v3ry-s3cret",
            customer_id=1337,
            username="py",
            password="test",
        )
        api._session_calls_left = 300
        api._session_id = "f00b4r"
        OJMicroline(api=api, session=session)

        result = await api.get_thermostats_json()
        expected = json.loads(load_fixtures("wd5_group.json"))
        items = [
            item
            for group in expected["GroupContents"]
            for item in group["Thermostats"]
            if item
        ]
        assert result == {str(item["SerialNumber"]): item for item in items}
        # Each of them is what the thermostat model is built from.
        for serial, item in result.items():
            assert Thermostat.from_wd5_json(item).serial_number == serial

        with pytest.raises(OJMicrolineResultsError):
            await api.get_thermostats_json()


@pytest.mark.asyncio
async def test_get_thermostats_failed(aresponses: ResponsesMockServer) -> None:
    """Test get thermostats function to handle an error."""
    aresponses.add(
        "ojmicroline.test.host",
        "/api/Group/GroupContents",
        "GET",
        Response(
            status=200,
            headers={"Content-Type": "application/json"},
            text=json.dumps({"ErrorCode": 1}),
        ),
    )
    async with aiohttp.ClientSession() as session:
        api = WD5API(
            host="ojmicroline.test.host",
            api_key="ap1-k3y-v3ry-s3cret",
            customer_id=1337,
            username="py",
            password="test",
        )
        api._session_calls_left = 300
        api._session_id = "f00b4r"
        client = OJMicroline(api=api, session=session)

        with pytest.raises(OJMicrolineResultsError) as raised:
            await client.get_thermostats()
        # The answer stays out of the error, which ends up in logs.
        assert raised.value.args == ("Unable to get thermostats via API.",)


@pytest.mark.asyncio
async def test_set_regulation_mode(aresponses: ResponsesMockServer) -> None:
    """Test updating the regulation mode."""
    aresponses.add(
        "ojmicroline.test.host",
        "/api/Group/UpdateGroup",
        "POST",
        Response(
            status=200,
            headers={"Content-Type": "application/json"},
            text=json.dumps({"ErrorCode": 0}),
        ),
    )
    async with aiohttp.ClientSession() as session:
        data = load_fixtures("wd5_thermostat.json")
        thermostat = Thermostat.from_wd5_json(json.loads(data))

        api = WD5API(
            host="ojmicroline.test.host",
            api_key="ap1-k3y-v3ry-s3cret",
            customer_id=1337,
            username="py",
            password="test",
        )
        api._session_calls_left = 300
        api._session_id = "f00b4r"
        client = OJMicroline(api=api, session=session)

        result = await client.set_regulation_mode(thermostat, REGULATION_MANUAL, 2500)

        assert result is True


@pytest.mark.asyncio
async def test_set_regulation_mode_expect_login(
    aresponses: ResponsesMockServer,
) -> None:
    """Test update the regulation mode with login method fired."""
    aresponses.add(
        "ojmicroline.test.host",
        "/api/Group/UpdateGroup",
        "POST",
        Response(
            status=200,
            headers={"Content-Type": "application/json"},
            text=json.dumps({"ErrorCode": 0}),
        ),
    )
    async with aiohttp.ClientSession() as session:
        api = WD5API(
            host="ojmicroline.test.host",
            api_key="ap1-k3y-v3ry-s3cret",
            customer_id=1337,
            username="py",
            password="test",
        )

        data = load_fixtures("wd5_thermostat.json")
        thermostat = Thermostat.from_wd5_json(json.loads(data))

        def set_session_id() -> None:
            api._session_id = "f00b4r"

        with patch.object(
            OJMicroline, "login", side_effect=set_session_id
        ) as mock_login:
            client = OJMicroline(api=api, session=session)
            await client.set_regulation_mode(thermostat, REGULATION_MANUAL, None)

        mock_login.assert_called_once()


@pytest.mark.asyncio
async def test_get_energy_usage_failed(aresponses: ResponsesMockServer) -> None:
    """Test energy usage when the API returns an error."""
    aresponses.add(
        "ojmicroline.test.host",
        "/api/EnergyUsage/GetEnergyUsage",
        "POST",
        Response(
            status=200,
            headers={"Content-Type": "application/json"},
            text=json.dumps({"ErrorCode": 1}),
        ),
    )
    async with aiohttp.ClientSession() as session:
        data = load_fixtures("wd5_thermostat.json")
        thermostat = Thermostat.from_wd5_json(json.loads(data))

        api = WD5API(
            host="ojmicroline.test.host",
            api_key="ap1-k3y-v3ry-s3cret",
            customer_id=1337,
            username="py",
            password="test",
        )
        api._session_calls_left = 300
        api._session_id = "f00b4r"
        client = OJMicroline(api=api, session=session)

        with pytest.raises(OJMicrolineResultsError) as raised:
            await client.get_energy_usage(thermostat)
        assert raised.value.args == ("Unable to get energy usage via API.",)


@pytest.mark.asyncio
async def test_set_regulation_mode_failed(aresponses: ResponsesMockServer) -> None:
    """Test update the regulation mode when an error occurs."""
    aresponses.add(
        "ojmicroline.test.host",
        "/api/Group/UpdateGroup",
        "POST",
        Response(
            status=200,
            headers={"Content-Type": "application/json"},
            text=json.dumps({"ErrorCode": 1}),
        ),
    )
    async with aiohttp.ClientSession() as session:
        data = load_fixtures("wd5_thermostat.json")
        thermostat = Thermostat.from_wd5_json(json.loads(data))

        api = WD5API(
            host="ojmicroline.test.host",
            api_key="ap1-k3y-v3ry-s3cret",
            customer_id=1337,
            username="py",
            password="test",
        )
        api._session_calls_left = 300
        api._session_id = "f00b4r"
        client = OJMicroline(api=api, session=session)

        with pytest.raises(OJMicrolineError):
            await client.set_regulation_mode(thermostat, REGULATION_COMFORT, 2500, 360)


@pytest.mark.asyncio
async def test_notifications_unsupported() -> None:
    """Test that push notifications are reported as unsupported."""
    api = WD5API(
        host="ojmicroline.test.host",
        api_key="ap1-k3y",
        customer_id=1337,
        username="py",
        password="test",
    )
    assert api.supports_notifications is False
    with pytest.raises(OJMicrolineError):
        await api.get_notifications()


async def _login_and_expect(
    aresponses: ResponsesMockServer, path: str, error_code: int
) -> None:
    """Answer a login and one call on the given path."""
    aresponses.add(
        "ojmicroline.test.host",
        "/api/UserProfile/SignIn",
        "POST",
        Response(
            status=200,
            headers={"Content-Type": "application/json"},
            text=json.dumps({"SessionId": "f00br4", "ErrorCode": 0}),
        ),
    )
    aresponses.add(
        "ojmicroline.test.host",
        path,
        "POST",
        Response(
            status=200,
            headers={"Content-Type": "application/json"},
            text=json.dumps({"ErrorCode": error_code}),
        ),
    )


def _wd5_api() -> WD5API:
    return WD5API(
        host="ojmicroline.test.host",
        api_key="ap1-k3y-v3ry-s3cret",
        customer_id=1337,
        username="py",
        password="test",
    )


@pytest.mark.asyncio
async def test_flash_thermostat(aresponses: ResponsesMockServer) -> None:
    """Test that a thermostat can be made to flash."""
    await _login_and_expect(aresponses, "/api/Thermostat/FlashThermostat", 0)
    thermostat = Thermostat.from_wd5_json(
        json.loads(load_fixtures("wd5_thermostat.json"))
    )
    async with aiohttp.ClientSession() as session:
        client = OJMicroline(api=_wd5_api(), session=session)
        assert await client.flash_thermostat(thermostat, 5) is True


@pytest.mark.asyncio
async def test_flash_thermostat_refused(aresponses: ResponsesMockServer) -> None:
    """Test that a refused flash raises an error."""
    await _login_and_expect(aresponses, "/api/Thermostat/FlashThermostat", 1)
    thermostat = Thermostat.from_wd5_json(
        json.loads(load_fixtures("wd5_thermostat.json"))
    )
    async with aiohttp.ClientSession() as session:
        client = OJMicroline(api=_wd5_api(), session=session)
        with pytest.raises(OJMicrolineError):
            await client.flash_thermostat(thermostat)


@pytest.mark.asyncio
async def test_set_thermostat_regulation_mode(
    aresponses: ResponsesMockServer,
) -> None:
    """Test that one thermostat can be set without its group."""
    await _login_and_expect(aresponses, "/api/Thermostat/UpdateThermostat", 0)
    thermostat = Thermostat.from_wd5_json(
        json.loads(load_fixtures("wd5_thermostat.json"))
    )
    async with aiohttp.ClientSession() as session:
        client = OJMicroline(api=_wd5_api(), session=session)
        assert (
            await client.set_thermostat_regulation_mode(thermostat, REGULATION_MANUAL)
            is True
        )


@pytest.mark.asyncio
async def test_set_thermostat_regulation_mode_refused(
    aresponses: ResponsesMockServer,
) -> None:
    """Test that a refused update of one thermostat raises an error."""
    await _login_and_expect(aresponses, "/api/Thermostat/UpdateThermostat", 1)
    thermostat = Thermostat.from_wd5_json(
        json.loads(load_fixtures("wd5_thermostat.json"))
    )
    async with aiohttp.ClientSession() as session:
        client = OJMicroline(api=_wd5_api(), session=session)
        with pytest.raises(OJMicrolineError):
            await client.set_thermostat_regulation_mode(thermostat, REGULATION_MANUAL)


@pytest.mark.asyncio
async def test_flash_thermostat_other_series() -> None:
    """Test that flashing is refused for a series that does not support it."""
    thermostat = Thermostat.from_wd5_json(
        json.loads(load_fixtures("wd5_thermostat.json"))
    )
    async with aiohttp.ClientSession() as session:
        client = OJMicroline(api=WG4API(username="u", password="p"), session=session)
        with pytest.raises(OJMicrolineError):
            await client.flash_thermostat(thermostat)


def test_wd5_logs_how_many_thermostats(caplog: pytest.LogCaptureFixture) -> None:
    """The debug log tells what an account without thermostats answered.

    Only in numbers, because the answer holds personal details.
    """
    api = WD5API(
        api_key="key", customer_id=1, username="owner@example.com", password="secret"
    )
    data = {
        "ErrorCode": 0,
        "GroupContents": [
            {"GroupName": "Private", "Thermostats": [{}, {}]},
            {"GroupName": "Empty", "Thermostats": []},
        ],
    }
    with caplog.at_level("DEBUG", logger="ojmicroline_thermostat"):
        assert api.thermostat_items(data) == []

    assert "error code 0 and thermostats per group: [2, 0]" in caplog.text
    assert "Private" not in caplog.text
