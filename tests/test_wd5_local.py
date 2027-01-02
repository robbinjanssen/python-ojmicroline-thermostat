"""Test the API for WD5-series thermostats on a local gateway.

The cloud API is mocked with aresponses. The gateway is not started: the tests
report in the place of a thermostat, and stand in for its commands. What the
series share is tested in test_wg4_local.py.
"""

from __future__ import annotations

import asyncio
import json
import ssl
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, Mock

import aiohttp
import pytest
from aresponses import Response, ResponsesMockServer

from ojmicroline_thermostat import (
    WD5API,
    GatewayMode,
    OJMicroline,
    OJMicrolineConnectionError,
    OJMicrolineError,
    OJMicrolineHTTPError,
    OJMicrolineScheduleError,
    Thermostat,
    WD5Gateway,
    WD5LocalAPI,
    wd5_local,
)
from ojmicroline_thermostat import local as local_api
from ojmicroline_thermostat.const import (
    REGULATION_BOOST,
    REGULATION_COMFORT,
    REGULATION_FROST_PROTECTION,
    REGULATION_MANUAL,
    REGULATION_SCHEDULE,
    REGULATION_VACATION,
)
from ojmicroline_thermostat.gateway.protobuf import Message, encode_field

from . import load_fixtures
from .test_gateway_wd5_schedule import CAPTURED_DAYS, CAPTURED_SCHEDULE

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

HOST = "ojmicroline.test.host"
# The two thermostats in the fixture of the cloud API. The first is the one
# that connects to the gateway in these tests.
SERIAL = "800747"
OTHER = "800857"
END = datetime(2026, 11, 14, 19, 0, tzinfo=UTC)

SnapshotData = dict[str, dict[str, Any]]


def _snapshot() -> SnapshotData:
    """Return the thermostats of the fixture as a stored snapshot."""
    groups = json.loads(load_fixtures("wd5_group.json"))["GroupContents"]
    return {
        item["SerialNumber"]: item
        for group in groups
        for item in group["Thermostats"]
        if item
    }


def _respond(aresponses: ResponsesMockServer, path: str, body: Any) -> None:
    """Let the cloud API answer the next request for a path with JSON."""
    method = "GET" if path == "/api/Group/GroupContents" else "POST"
    text = body if isinstance(body, str) else json.dumps(body)
    aresponses.add(
        HOST,
        path,
        method,
        Response(status=200, headers={"Content-Type": "application/json"}, text=text),
    )


def _report(gateway: WD5Gateway, serial: str, **fields: Any) -> None:
    """Let the gateway report something, as if a thermostat sent it.

    The thermostat counts as connected, answered locally, until it reports
    that it is offline.
    """
    assert gateway.on_state is not None
    links = gateway._links  # pylint: disable=protected-access
    if fields.get("Online") is False:
        links.pop(serial, None)
    else:
        links.setdefault(serial, Mock(upstream=None))
    gateway.on_state(serial, fields)


@pytest.fixture(name="session")
async def session_fixture() -> AsyncIterator[aiohttp.ClientSession]:
    """Provide the HTTP session for the cloud API."""
    async with aiohttp.ClientSession() as session:
        yield session


@pytest.fixture(name="gateway")
def gateway_fixture(monkeypatch: pytest.MonkeyPatch) -> WD5Gateway:
    """Create a gateway that is not started, and that takes every command."""
    gateway = WD5Gateway(
        ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER), mode=GatewayMode.RELAY
    )
    monkeypatch.setattr(gateway, "set_mode", AsyncMock())
    return gateway


@pytest.fixture(name="api")
def api_fixture(gateway: WD5Gateway, session: aiohttp.ClientSession) -> WD5LocalAPI:
    """Create the API with a stored snapshot, on a client with a session."""
    cloud = WD5API(
        host=HOST,
        api_key="ap1-k3y-v3ry-s3cret",
        customer_id=99,
        username="py",
        password="test",
    )
    api = WD5LocalAPI(cloud, gateway, snapshot=_snapshot())
    OJMicroline(api=api, session=session)
    return api


async def _thermostat(api: WD5LocalAPI, serial: str = SERIAL) -> Thermostat:
    """Return a thermostat as the API describes it, without asking the cloud."""
    thermostats = await api.get_notifications()
    return next(item for item in thermostats if item.serial_number == serial)


async def test_fetch_takes_the_snapshot_from_the_cloud(
    aresponses: ResponsesMockServer, api: WD5LocalAPI, gateway: WD5Gateway
) -> None:
    """The thermostats come from the cloud API, with what they report locally."""
    _respond(aresponses, "/api/UserProfile/SignIn", {"SessionId": "s1", "ErrorCode": 0})
    _respond(aresponses, "/api/Group/GroupContents", load_fixtures("wd5_group.json"))
    _report(gateway, SERIAL, Online=True, RoomTemperature=2175, RegulationMode=3)

    thermostats = {item.serial_number: item for item in await api.get_thermostats()}

    assert set(thermostats) == {SERIAL, OTHER}
    assert gateway.allowed_serials == {SERIAL, OTHER}
    assert api.cloud_error is None
    # The one on the gateway has what it reported; the other is the cloud's.
    assert thermostats[SERIAL].temperature_room == 2175
    assert thermostats[SERIAL].regulation_mode == REGULATION_MANUAL
    assert thermostats[SERIAL].online is True
    assert thermostats[OTHER].regulation_mode == REGULATION_FROST_PROTECTION
    assert api.on_gateway(SERIAL)
    assert not api.on_gateway(OTHER)


async def test_thermostat_that_left_the_gateway_is_offline(
    api: WD5LocalAPI, gateway: WD5Gateway
) -> None:
    """In local mode the cloud does not know whether a thermostat is here."""
    gateway.mode = GatewayMode.LOCAL
    _report(gateway, SERIAL, Online=True)
    _report(gateway, SERIAL, Online=False)
    assert (await _thermostat(api)).online is False
    assert api.on_gateway(SERIAL)
    assert not api.cloud_reaches(SERIAL)
    # A thermostat that never connected here is as the cloud describes it.
    assert (await _thermostat_again(api, OTHER)).online is True


async def test_relayed_thermostat_that_left_is_the_clouds(
    api: WD5LocalAPI, gateway: WD5Gateway
) -> None:
    """In relay mode a thermostat that left may talk to OJ's gateway itself.

    Its commands then go through the cloud, which reaches it that way.
    """
    _report(gateway, SERIAL, Online=True)
    assert api.on_gateway(SERIAL)
    _report(gateway, SERIAL, Online=False)
    assert not api.on_gateway(SERIAL)
    assert api.cloud_reaches(SERIAL)
    assert api.can_set(SERIAL, REGULATION_FROST_PROTECTION)


async def test_reconnecting_thermostat_keeps_what_it_reported(
    api: WD5LocalAPI, gateway: WD5Gateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cloud may call a thermostat offline that the gateway hung up on.

    Its commands go through the cloud until it is back.
    """
    _report(gateway, SERIAL, Online=True, RoomTemperature=1934)
    gateway._links.pop(SERIAL)  # pylint: disable=protected-access
    assert (await _thermostat(api)).temperature_room != 1934
    api._snapshot[SERIAL]["Online"] = False  # pylint: disable=protected-access

    monkeypatch.setattr(gateway, "is_reconnecting", lambda serial: serial == SERIAL)
    thermostat = await _thermostat_again(api, SERIAL)
    assert thermostat.online is True
    assert thermostat.temperature_room == 1934
    assert api.cloud_reaches(SERIAL)


async def _thermostat_again(api: WD5LocalAPI, serial: str) -> Thermostat:
    """Return a thermostat from the snapshot, after the first notification."""
    # pylint: disable-next=protected-access
    return api._thermostat(serial)


async def test_temperature_is_not_known_until_the_thermostat_measured_it(
    api: WD5LocalAPI, gateway: WD5Gateway
) -> None:
    """What the cloud measured last is not what a thermostat here measures.

    The cloud does not hear from a thermostat in local mode; the sensors of
    a tester showed 0 until the thermostat's first report. A thermostat
    reports its temperatures about once a minute, so right after it
    connected they are not known.
    """
    _report(gateway, SERIAL, Online=True, RegulationMode=REGULATION_SCHEDULE)

    thermostat = await _thermostat(api)
    assert thermostat.online is True
    assert thermostat.temperature_room is None
    assert thermostat.temperature_floor is None
    # A thermostat the cloud serves keeps what the cloud measured.
    other = await _thermostat_again(api, OTHER)
    assert other.temperature_room is not None
    assert other.temperature_floor is not None

    _report(gateway, SERIAL, RoomTemperature=2150, FloorTemperature=2300)
    thermostat = await _thermostat_again(api, SERIAL)
    assert thermostat.temperature_room == 2150
    assert thermostat.temperature_floor == 2300


async def test_local_only_offers_the_modes_of_the_gateway(
    api: WD5LocalAPI, gateway: WD5Gateway
) -> None:
    """Without the cloud a thermostat only has the modes the gateway can set."""
    gateway.mode = GatewayMode.LOCAL
    _report(gateway, SERIAL, Online=True)
    thermostat = await _thermostat(api)
    assert thermostat.supported_regulation_modes == list(wd5_local.LOCAL_MODES)


@pytest.mark.parametrize(
    ("mode", "temperature", "minutes"),
    [
        (REGULATION_SCHEDULE, None, None),
        (REGULATION_MANUAL, 2250, None),
        # A comfort hold lasts as long as asked, a boost an hour.
        (REGULATION_COMFORT, 2400, 90),
        (REGULATION_BOOST, None, 60),
        # Frost protection keeps the setpoint the thermostat has for it.
        (REGULATION_FROST_PROTECTION, None, None),
    ],
)
async def test_local_modes_go_to_the_gateway(  # noqa: PLR0913, PLR0917 # pylint: disable=too-many-arguments
    api: WD5LocalAPI,
    gateway: WD5Gateway,
    monkeypatch: pytest.MonkeyPatch,
    mode: int,
    temperature: int | None,
    minutes: int | None,
) -> None:
    """A mode the gateway can set goes straight to the thermostat."""
    asked: list[tuple[int, int]] = []

    def local_in(length: int, time_zone: int) -> datetime:
        asked.append((length, time_zone))
        return END

    monkeypatch.setattr(wd5_local, "local_in", local_in)
    _report(gateway, SERIAL, Online=True, ManualModeSetpoint=2300)
    thermostat = await _thermostat(api)

    assert await api.set_regulation_mode(thermostat, mode, temperature, 90)

    set_mode = gateway.set_mode
    assert isinstance(set_mode, AsyncMock)
    set_mode.assert_awaited_once()
    arguments = set_mode.await_args
    assert arguments is not None
    assert arguments.args == (SERIAL, mode, temperature)
    # The end is in the time zone the cloud API gives for the thermostat.
    assert arguments.kwargs["end"] == (None if minutes is None else END)
    assert asked == ([] if minutes is None else [(minutes, 3600)])
    # What is known: the snapshot, and over it what the thermostat reported.
    known = arguments.kwargs["known"]
    assert known["ComfortSetpoint"] == 2000
    assert known["ManualModeSetpoint"] == 2300


async def test_other_modes_go_through_the_cloud(
    aresponses: ResponsesMockServer,
    api: WD5LocalAPI,
    gateway: WD5Gateway,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The vacation is set in the cloud, which needs the relay."""
    _report(gateway, SERIAL, Online=True)
    thermostat = await _thermostat(api)

    with pytest.raises(OJMicrolineError, match="not connected"):
        await api.set_regulation_mode(thermostat, REGULATION_VACATION, None, 60)

    monkeypatch.setattr(gateway, "is_relayed", lambda _serial: True)
    _respond(aresponses, "/api/UserProfile/SignIn", {"SessionId": "s1", "ErrorCode": 0})
    _respond(aresponses, "/api/Group/UpdateGroup", {"ErrorCode": 0})
    assert await api.set_regulation_mode(thermostat, REGULATION_VACATION, None, 60)
    set_mode = gateway.set_mode
    assert isinstance(set_mode, AsyncMock)
    set_mode.assert_not_awaited()


async def test_temperature_outside_the_limits_is_refused(
    api: WD5LocalAPI, gateway: WD5Gateway
) -> None:
    """The thermostat does not check a setpoint, so the API does."""
    _report(gateway, SERIAL, Online=True)
    thermostat = await _thermostat(api)
    for mode in (REGULATION_COMFORT, REGULATION_MANUAL):
        with pytest.raises(OJMicrolineError, match="outside the limits"):
            await api.set_regulation_mode(thermostat, mode, 9000, 60)
        with pytest.raises(OJMicrolineError, match="outside the limits"):
            await api.set_regulation_mode(thermostat, mode, -500, 60)
    set_mode = gateway.set_mode
    assert isinstance(set_mode, AsyncMock)
    set_mode.assert_not_awaited()


@pytest.mark.parametrize(
    ("summer_time", "time_zone"),
    # The time zone is the standard time; the cloud API tells summer time.
    [(False, 3600), (True, 7200), (None, 3600)],
)
async def test_end_counts_summer_time(
    api: WD5LocalAPI,
    gateway: WD5Gateway,
    monkeypatch: pytest.MonkeyPatch,
    summer_time: bool | None,  # noqa: FBT001 - a parameter of the test
    time_zone: int,
) -> None:
    """A comfort hold ends in the time the thermostat shows, also in summer."""
    asked: list[tuple[int, int]] = []

    def local_in(length: int, zone: int) -> datetime:
        asked.append((length, zone))
        return END

    monkeypatch.setattr(wd5_local, "local_in", local_in)
    _report(gateway, SERIAL, Online=True)
    thermostat = await _thermostat(api)
    snapshot = api._snapshot[SERIAL]  # pylint: disable=protected-access
    if summer_time is None:
        del snapshot["DaylightSavingActive"]
    else:
        snapshot["DaylightSavingActive"] = summer_time

    assert await api.set_regulation_mode(thermostat, REGULATION_COMFORT, 2400, 90)
    assert await api.set_regulation_mode(thermostat, REGULATION_BOOST, None, 90)
    assert asked == [(90, time_zone), (60, time_zone)]


@pytest.mark.parametrize(
    ("known", "time_zone"),
    [
        ({"TimeZone": 3600}, 3600),
        ({"TimeZone": 3600, "DaylightSavingActive": False}, 3600),
        # Without the clock, the time zone is taken to be the standard time.
        ({"TimeZone": 3600, "DaylightSavingActive": True}, 7200),
        # The clock of the thermostat decides between the two.
        ({"TimeZone": 3600, "DaylightSavingActive": True, "ClockOffset": 3600}, 3600),
        ({"TimeZone": 3600, "DaylightSavingActive": False, "ClockOffset": 7200}, 7200),
        ({"TimeZone": 3600, "ClockOffset": 7320}, 7200),
        ({"TimeZone": 3600, "ClockOffset": 3480}, 3600),
        # A clock that is neither does not count, such as one not set yet.
        ({"TimeZone": 3600, "ClockOffset": 7321}, 3600),
        ({"TimeZone": 3600, "DaylightSavingActive": True, "ClockOffset": 0}, 7200),
        ({"TimeZone": 3600, "ClockOffset": True}, 3600),
        ({"TimeZone": 3600, "ClockOffset": "7200"}, 3600),
        # Summer time at UTC+12 is UTC-11 on a clock without its day.
        ({"TimeZone": 43200, "ClockOffset": -39600}, 46800),
        ({"TimeZone": -36000, "ClockOffset": 50400}, -36000),
        ({}, None),
        ({"TimeZone": True, "ClockOffset": 1}, None),
        ({"TimeZone": "3600", "ClockOffset": 3600}, None),
    ],
)
def test_thermostat_time_zone(known: dict[str, Any], time_zone: int | None) -> None:
    """The clock of the thermostat tells whether it keeps summer time."""
    assert wd5_local.thermostat_time_zone(known) == time_zone


async def test_end_follows_the_clock_of_the_thermostat(
    api: WD5LocalAPI, gateway: WD5Gateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The offset the gateway reports at the login decides the end."""
    asked: list[tuple[int, int]] = []

    def local_in(length: int, zone: int) -> datetime:
        asked.append((length, zone))
        return END

    monkeypatch.setattr(wd5_local, "local_in", local_in)
    _report(gateway, SERIAL, Online=True)
    thermostat = await _thermostat(api)
    api._snapshot[SERIAL]["DaylightSavingActive"] = True  # pylint: disable=protected-access
    _report(gateway, SERIAL, ClockOffset=3600)

    assert await api.set_regulation_mode(thermostat, REGULATION_BOOST, None, 90)
    assert asked == [(60, 3600)]


@pytest.mark.parametrize(
    ("time_zone", "error"),
    [(None, "not known"), ("3600", "not known"), (86400, "impossible time zone")],
)
async def test_end_needs_the_time_zone(
    api: WD5LocalAPI, gateway: WD5Gateway, time_zone: Any, error: str
) -> None:
    """A comfort hold or a boost cannot end without the time zone."""
    _report(gateway, SERIAL, Online=True)
    thermostat = await _thermostat(api)
    _report(gateway, SERIAL, TimeZone=time_zone)
    for mode in (REGULATION_COMFORT, REGULATION_BOOST):
        with pytest.raises(OJMicrolineError, match=error):
            await api.set_regulation_mode(thermostat, mode, None, 60)


async def test_cloud_thermostat_leaves_out_what_it_reported(
    api: WD5LocalAPI, gateway: WD5Gateway
) -> None:
    """A group change starts from the cloud's view of the thermostat."""
    _report(gateway, SERIAL, Online=True, RegulationMode=REGULATION_COMFORT)
    assert (await _thermostat(api)).regulation_mode == REGULATION_COMFORT
    cloud = api.cloud_thermostat(SERIAL)
    assert cloud is not None
    assert cloud.regulation_mode == REGULATION_SCHEDULE
    assert api.cloud_thermostat("0") is None


async def test_relayed_thermostat_is_set_through_the_cloud(
    aresponses: ResponsesMockServer,
    api: WD5LocalAPI,
    gateway: WD5Gateway,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The cloud keeps the mode of a group, so the app shows only its changes.

    A mode the gateway set alone would not show in the vendor's app.
    """
    _report(gateway, SERIAL, Online=True)
    monkeypatch.setattr(gateway, "is_relayed", lambda _serial: True)
    thermostat = await _thermostat(api)
    assert not api.sets_on_gateway(SERIAL, REGULATION_MANUAL)

    _respond(aresponses, "/api/UserProfile/SignIn", {"SessionId": "s1", "ErrorCode": 0})
    _respond(aresponses, "/api/Group/UpdateGroup", {"ErrorCode": 0})
    assert await api.set_regulation_mode(thermostat, REGULATION_MANUAL, 2250, 60)

    set_mode = gateway.set_mode
    assert isinstance(set_mode, AsyncMock)
    set_mode.assert_not_awaited()


async def test_gateway_sets_the_mode_when_the_cloud_is_unreachable(
    api: WD5LocalAPI, gateway: WD5Gateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A relayed thermostat still gets a local mode without the cloud API."""
    _report(gateway, SERIAL, Online=True)
    monkeypatch.setattr(gateway, "is_relayed", lambda _serial: True)
    monkeypatch.setattr(api.cloud, "login", AsyncMock())
    monkeypatch.setattr(
        api.cloud,
        "set_regulation_mode",
        AsyncMock(side_effect=OJMicrolineConnectionError("unreachable")),
    )
    thermostat = await _thermostat(api)

    assert await api.set_regulation_mode(thermostat, REGULATION_MANUAL, 2250, 60)
    set_mode = gateway.set_mode
    assert isinstance(set_mode, AsyncMock)
    set_mode.assert_awaited_once()

    # A mode the gateway cannot set still needs the cloud.
    with pytest.raises(OJMicrolineConnectionError):
        await api.set_regulation_mode(thermostat, REGULATION_VACATION, None, 60)


async def test_refusal_of_the_cloud_is_not_overruled(
    api: WD5LocalAPI, gateway: WD5Gateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gateway only steps in when the cloud cannot be reached."""
    _report(gateway, SERIAL, Online=True)
    monkeypatch.setattr(gateway, "is_relayed", lambda _serial: True)
    monkeypatch.setattr(api.cloud, "login", AsyncMock())
    monkeypatch.setattr(
        api.cloud,
        "set_regulation_mode",
        AsyncMock(side_effect=OJMicrolineError("refused")),
    )
    thermostat = await _thermostat(api)

    with pytest.raises(OJMicrolineError, match="refused"):
        await api.set_regulation_mode(thermostat, REGULATION_MANUAL, 2250, 60)
    set_mode = gateway.set_mode
    assert isinstance(set_mode, AsyncMock)
    set_mode.assert_not_awaited()


async def test_set_on_gateway_needs_a_local_mode_on_the_gateway(
    api: WD5LocalAPI, gateway: WD5Gateway
) -> None:
    """Only a thermostat on the gateway takes a mode the gateway can set."""
    other = await _thermostat_again(api, OTHER)
    with pytest.raises(OJMicrolineError, match="not connected"):
        await api.set_on_gateway(other, REGULATION_MANUAL, 2250, 60)

    _report(gateway, SERIAL, Online=True)
    thermostat = await _thermostat(api)
    with pytest.raises(OJMicrolineError, match="cannot set"):
        await api.set_on_gateway(thermostat, REGULATION_VACATION, None, 60)
    assert not api.sets_on_gateway(SERIAL, REGULATION_VACATION)
    assert not api.sets_on_gateway(OTHER, REGULATION_MANUAL)
    assert api.sets_on_gateway(SERIAL, REGULATION_MANUAL)


@pytest.mark.parametrize(
    ("status", "falls_back"),
    # A request the cloud turns down is not overruled; a cloud that is out of
    # order or too busy is as good as one that cannot be reached.
    [(400, False), (403, False), (408, True), (429, True), (500, True), (503, True)],
)
async def test_gateway_only_steps_in_for_a_cloud_that_is_out_of_order(  # noqa: PLR0913, PLR0917 # pylint: disable=too-many-arguments
    aresponses: ResponsesMockServer,
    api: WD5LocalAPI,
    gateway: WD5Gateway,
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    falls_back: bool,  # noqa: FBT001 - a parameter of the test
) -> None:
    """An HTTP error tells a refusal from a cloud that does not work."""
    _report(gateway, SERIAL, Online=True)
    monkeypatch.setattr(gateway, "is_relayed", lambda _serial: True)
    thermostat = await _thermostat(api)
    _respond(aresponses, "/api/UserProfile/SignIn", {"SessionId": "s1", "ErrorCode": 0})
    aresponses.add(HOST, "/api/Group/UpdateGroup", "POST", Response(status=status))
    set_mode = gateway.set_mode
    assert isinstance(set_mode, AsyncMock)

    if falls_back:
        assert await api.set_regulation_mode(thermostat, REGULATION_MANUAL, 2250, 60)
        set_mode.assert_awaited_once()
    else:
        with pytest.raises(OJMicrolineHTTPError) as raised:
            await api.set_regulation_mode(thermostat, REGULATION_MANUAL, 2250, 60)
        assert raised.value.status == status
        set_mode.assert_not_awaited()


async def test_slow_cloud_does_not_hold_a_mode_up(
    api: WD5LocalAPI, gateway: WD5Gateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gateway takes over when the cloud takes too long."""
    monkeypatch.setattr(local_api, "CLOUD_TIMEOUT", 0.05)
    _report(gateway, SERIAL, Online=True)
    monkeypatch.setattr(gateway, "is_relayed", lambda _serial: True)
    thermostat = await _thermostat(api)

    async def slow() -> None:
        await asyncio.sleep(5)

    assert await api.set_regulation_mode(
        thermostat, REGULATION_MANUAL, 2250, 60, through_cloud=slow
    )
    set_mode = gateway.set_mode
    assert isinstance(set_mode, AsyncMock)
    set_mode.assert_awaited_once()


async def test_caller_sets_the_mode_in_the_cloud_its_own_way(
    api: WD5LocalAPI, gateway: WD5Gateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A caller that changes a whole group leaves the choice of route here."""
    through_cloud = AsyncMock()
    set_mode = gateway.set_mode
    assert isinstance(set_mode, AsyncMock)

    # A thermostat that is not on the gateway, and one that is relayed.
    elsewhere = await _thermostat_again(api, OTHER)
    assert await api.set_regulation_mode(
        elsewhere, REGULATION_MANUAL, 2250, 60, through_cloud=through_cloud
    )
    _report(gateway, SERIAL, Online=True)
    monkeypatch.setattr(gateway, "is_relayed", lambda _serial: True)
    thermostat = await _thermostat(api)
    assert await api.set_regulation_mode(
        thermostat, REGULATION_MANUAL, 2250, 60, through_cloud=through_cloud
    )
    assert through_cloud.await_count == 2
    set_mode.assert_not_awaited()

    # Without the relay the gateway sets the mode, and the caller's way is
    # not used.
    monkeypatch.setattr(gateway, "is_relayed", lambda _serial: False)
    assert await api.set_regulation_mode(
        thermostat, REGULATION_MANUAL, 2250, 60, through_cloud=through_cloud
    )
    assert through_cloud.await_count == 2
    set_mode.assert_awaited_once()


async def test_known_thermostat_does_not_reach_the_cloud_after_a_restart(
    gateway: WD5Gateway, session: aiohttp.ClientSession
) -> None:
    """In local mode a thermostat that connected before is the gateway's.

    Nothing of a WD5 thermostat is stored but its serial number, so that is
    what tells after a restart, before the thermostat connects again.
    """
    gateway.mode = GatewayMode.LOCAL
    cloud = WD5API(
        host=HOST,
        api_key="ap1-k3y-v3ry-s3cret",
        customer_id=99,
        username="py",
        password="test",
    )
    api = WD5LocalAPI(cloud, gateway, snapshot=_snapshot(), known=[SERIAL])
    OJMicroline(api=api, session=session)

    assert api.known == {SERIAL}
    assert api.on_gateway(SERIAL)
    assert not api.cloud_reaches(SERIAL)
    assert api.cloud_reaches(OTHER)

    # A thermostat that connects is known from then on.
    _report(gateway, OTHER, Online=True)
    assert api.known == {SERIAL, OTHER}


async def test_refresh_fetches_the_cloud_or_tells_why_not(
    aresponses: ResponsesMockServer, api: WD5LocalAPI
) -> None:
    """A change of a whole group starts from what the cloud knows now."""
    changed = json.loads(load_fixtures("wd5_group.json"))
    changed["GroupContents"][0]["Thermostats"][0]["ManualModeSetpoint"] = 1234
    _respond(aresponses, "/api/UserProfile/SignIn", {"SessionId": "s1", "ErrorCode": 0})
    _respond(aresponses, "/api/Group/GroupContents", changed)

    await api.refresh()
    known = api.cloud_thermostat(SERIAL)
    assert known is not None
    assert known.manual_temperature == 1234

    aresponses.add(HOST, "/api/Group/GroupContents", "GET", Response(status=500))
    with pytest.raises(OJMicrolineHTTPError):
        await api.refresh()


async def test_usage_is_counted_where_the_cloud_does_not_hear_the_thermostat(
    gateway: WD5Gateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A report that OJ's gateway does not get is counted, with the load.

    The cloud counts a whole number of minutes times the load, from the
    reports it gets. Here the time between two reports is counted, which is
    a minute, give or take a second.
    """
    now = [1000.0]
    monkeypatch.setattr(local_api, "monotonic", lambda: now[0])
    used: list[tuple[str, float]] = []
    cloud = WD5API(
        host=HOST,
        api_key="ap1-k3y-v3ry-s3cret",
        customer_id=99,
        username="py",
        password="test",
    )
    api = WD5LocalAPI(
        cloud,
        gateway,
        snapshot=_snapshot(),
        on_usage=lambda serial, energy: used.append((serial, energy)),
    )

    def report(seconds: float, serial: str = SERIAL, **fields: Any) -> None:
        now[0] += seconds
        _report(gateway, serial, **fields)

    # The thermostat tells its load when it uploads its device info. Its
    # first report counts for a minute: nothing tells when it started.
    report(0, LoadWatts=4010)
    assert not used
    report(30, RoomTemperature=2098, Heating=True)
    assert used == [(SERIAL, pytest.approx(4010 * 60 / 3_600_000))]

    # From then on a report counts for the time since the one before it.
    report(59.7, Heating=True)
    assert used[-1] == (SERIAL, pytest.approx(4010 * 59.7 / 3_600_000))
    # A floor that is not heating uses nothing, which is told as well.
    report(60, Heating=False)
    assert used[-1] == (SERIAL, 0.0)
    # A report that says nothing about heating is no heartbeat.
    report(5, RegulationMode=REGULATION_MANUAL)
    assert len(used) == 3

    # After a thermostat was away, nothing tells what it did in between.
    report(600, Heating=True)
    assert used[-1] == (SERIAL, pytest.approx(4010 * 60 / 3_600_000))

    # OJ's gateway gets the reports of a relayed thermostat, and counts them.
    gateway._links[SERIAL] = Mock(upstream=object())  # pylint: disable=protected-access
    report(60, Heating=True)
    assert len(used) == 4
    # Once it is answered locally again, the time since that report counts.
    gateway._links[SERIAL] = Mock(upstream=None)  # pylint: disable=protected-access
    report(61, Heating=True)
    assert used[-1] == (SERIAL, pytest.approx(4010 * 61 / 3_600_000))

    # A thermostat that did not tell its load cannot be counted.
    assert api.load(OTHER) is None
    report(0, serial=OTHER, Heating=True)
    assert len(used) == 5

    # Unless a load is set for it, which also goes before a thermostat's own.
    api.set_load(OTHER, 500)
    report(30, serial=OTHER, Heating=True)
    assert used[-1] == (OTHER, pytest.approx(500 * 30 / 3_600_000))
    assert api.load(SERIAL) == 4010
    api.set_load(SERIAL, 3900)
    assert api.load(SERIAL) == 3900
    report(30, Heating=True)
    assert used[-1] == (SERIAL, pytest.approx(3900 * 60 / 3_600_000))
    # Without it the thermostat's own load counts again.
    api.set_load(SERIAL, None)
    report(60, Heating=True)
    assert used[-1] == (SERIAL, pytest.approx(4010 * 60 / 3_600_000))


async def test_usage_is_not_counted_without_a_listener(
    api: WD5LocalAPI, gateway: WD5Gateway
) -> None:
    """Reports are taken in as before when nobody adds the usage up."""
    _report(gateway, SERIAL, LoadWatts=4010, Heating=True)
    assert (await _thermostat(api)).heating is True


def _schedule(temperature: int = 2050) -> dict[str, Any]:
    """Return the schedule of the fixture with a temperature of its own."""
    schedule = _snapshot()[SERIAL]["Schedule"]
    for day in schedule["Days"]:
        day["Events"][0]["Temperature"] = temperature
    return {"Days": schedule["Days"]}


@pytest.fixture(name="send_schedule")
def send_schedule_fixture(
    gateway: WD5Gateway, monkeypatch: pytest.MonkeyPatch
) -> AsyncMock:
    """Stand in for the gateway when it sends a schedule."""
    send = AsyncMock()
    monkeypatch.setattr(gateway, "set_schedule", send)
    return send


async def test_schedule_from_the_cloud_and_the_thermostat(
    api: WD5LocalAPI, gateway: WD5Gateway
) -> None:
    """The schedule comes from the cloud, until the thermostat reports its own."""
    schedule = (await _thermostat(api)).schedule
    assert schedule is not None
    assert schedule["Days"][0]["Events"][0]["Temperature"] == 2350

    # What the gateway reports of an upload of the thermostat.
    _report(gateway, SERIAL, Online=True)
    link = Mock(serial=SERIAL, values={})
    upload = Message.parse(encode_field(8, CAPTURED_SCHEDULE))
    gateway._report(link, upload)  # pylint: disable=protected-access
    thermostat = await _thermostat_again(api, SERIAL)
    assert thermostat.schedule == CAPTURED_DAYS
    assert thermostat.get_target_temperature() in {2312, 1189, 1803, 2297, 1200}
    # The cloud's copy stays what a change of the group starts from.
    cloud = api.cloud_thermostat(SERIAL)
    assert cloud is not None
    assert cloud.schedule is not None
    assert cloud.schedule["Days"][0]["Events"][0]["Temperature"] == 2350


async def test_set_schedule_on_the_gateway(
    api: WD5LocalAPI, gateway: WD5Gateway, send_schedule: AsyncMock
) -> None:
    """A thermostat that the cloud does not reach gets it from the gateway."""
    _report(gateway, SERIAL, Online=True)
    thermostat = await _thermostat(api)
    assert api.can_set_schedule(SERIAL)
    assert api.sets_schedule_on_gateway(SERIAL)
    through_cloud = AsyncMock()

    await api.set_schedule(thermostat, _schedule(), through_cloud=through_cloud)
    send_schedule.assert_awaited_once_with(SERIAL, _schedule())
    through_cloud.assert_not_awaited()

    # Without a way through the cloud as well.
    await api.set_schedule(thermostat, _schedule())
    assert send_schedule.await_count == 2


async def test_set_schedule_checks_the_rules(
    api: WD5LocalAPI, gateway: WD5Gateway, send_schedule: AsyncMock
) -> None:
    """A schedule that does not fit is refused before it goes anywhere."""
    _report(gateway, SERIAL, Online=True)
    thermostat = await _thermostat(api)
    through_cloud = AsyncMock()
    for schedule, error in (
        (_schedule(4050), r"Monday 06:30: 40\.5 °C: temperatures must be between"),
        (_schedule(450), "between 5 and 40 °C"),
        ({"Days": []}, "seven days"),
    ):
        with pytest.raises(OJMicrolineScheduleError, match=error):
            await api.set_schedule(thermostat, schedule, through_cloud=through_cloud)
    send_schedule.assert_not_awaited()
    through_cloud.assert_not_awaited()


async def test_set_schedule_of_a_relayed_thermostat_through_the_cloud(
    api: WD5LocalAPI,
    gateway: WD5Gateway,
    send_schedule: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The cloud keeps the schedule of a group, as it keeps its mode."""
    _report(gateway, SERIAL, Online=True)
    monkeypatch.setattr(gateway, "is_relayed", lambda _serial: True)
    thermostat = await _thermostat(api)
    assert api.can_set_schedule(SERIAL)
    assert not api.sets_schedule_on_gateway(SERIAL)

    through_cloud = AsyncMock()
    await api.set_schedule(thermostat, _schedule(), through_cloud=through_cloud)
    through_cloud.assert_awaited_once_with()
    send_schedule.assert_not_awaited()

    # This API cannot change a schedule in the cloud by itself.
    with pytest.raises(OJMicrolineError, match="pass through_cloud"):
        await api.set_schedule(thermostat, _schedule())

    # A refusal of the cloud is not overruled.
    through_cloud.side_effect = OJMicrolineHTTPError("refused", 400)
    with pytest.raises(OJMicrolineHTTPError, match="refused"):
        await api.set_schedule(thermostat, _schedule(), through_cloud=through_cloud)
    send_schedule.assert_not_awaited()

    # A cloud that cannot be reached is.
    through_cloud.side_effect = OJMicrolineConnectionError("unreachable")
    await api.set_schedule(thermostat, _schedule(), through_cloud=through_cloud)
    send_schedule.assert_awaited_once_with(SERIAL, _schedule())


async def test_set_schedule_when_the_cloud_is_slow(
    api: WD5LocalAPI,
    gateway: WD5Gateway,
    send_schedule: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The gateway does not wait long for the cloud of a relayed thermostat."""
    monkeypatch.setattr(local_api, "CLOUD_TIMEOUT", 0.01)
    _report(gateway, SERIAL, Online=True)
    monkeypatch.setattr(gateway, "is_relayed", lambda _serial: True)
    thermostat = await _thermostat(api)

    await api.set_schedule(
        thermostat, _schedule(), through_cloud=lambda: asyncio.sleep(1)
    )
    send_schedule.assert_awaited_once_with(SERIAL, _schedule())


async def test_set_schedule_of_a_thermostat_elsewhere(
    api: WD5LocalAPI, gateway: WD5Gateway, send_schedule: AsyncMock
) -> None:
    """A thermostat that is not on the gateway is the cloud's alone."""
    _report(gateway, SERIAL, Online=True)
    other = await _thermostat_again(api, OTHER)
    assert api.can_set_schedule(OTHER)
    assert not api.sets_schedule_on_gateway(OTHER)

    through_cloud = AsyncMock()
    await api.set_schedule(other, _schedule(), through_cloud=through_cloud)
    through_cloud.assert_awaited_once_with()

    # The gateway cannot step in for it.
    through_cloud.side_effect = OJMicrolineConnectionError("unreachable")
    with pytest.raises(OJMicrolineConnectionError, match="unreachable"):
        await api.set_schedule(other, _schedule(), through_cloud=through_cloud)
    send_schedule.assert_not_awaited()


async def test_set_schedule_in_local_mode_needs_the_thermostat(
    api: WD5LocalAPI, gateway: WD5Gateway, send_schedule: AsyncMock
) -> None:
    """In local mode only the gateway reaches a thermostat that connected before."""
    gateway.mode = GatewayMode.LOCAL
    _report(gateway, SERIAL, Online=True)
    _report(gateway, SERIAL, Online=False)
    thermostat = await _thermostat(api)
    assert api.sets_schedule_on_gateway(SERIAL)
    assert not api.can_set_schedule(SERIAL)

    through_cloud = AsyncMock()
    with pytest.raises(OJMicrolineError, match="connected to the gateway"):
        await api.set_schedule(thermostat, _schedule(), through_cloud=through_cloud)
    send_schedule.assert_not_awaited()
    through_cloud.assert_not_awaited()
