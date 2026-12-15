"""Test the schedule of WD5-series thermostats on the gateway.

CAPTURED is the command OJ's gateway sent an MWD5 thermostat with firmware
1013W220 when its owner saved a schedule in the vendor's app, as captured
in issue 500 of the Home Assistant integration (without frame start and
length). The thermostat acknowledged it, and every full upload after that
held the same schedule place for place, with only 8.1 changed. The factory
schedule the thermostat uploaded before that change, and an upload two weeks
after it, are from the same issue.

Schedules that the thermostat uploads in these tests are made up in the same
layout, some with fields this library does not know: those have to go back to
the thermostat byte for byte.
"""

from __future__ import annotations

import asyncio
import copy
from datetime import timedelta
from typing import TYPE_CHECKING, Any

import pytest

from ojmicroline_thermostat import (
    OJMicrolineConnectionError,
    OJMicrolineError,
    OJMicrolineTimeoutError,
    OJMicrolineUnconfirmedError,
)
from ojmicroline_thermostat.const import REGULATION_SCHEDULE
from ojmicroline_thermostat.gateway import (
    WD5_R1099,
    GatewayEndpoint,
    GatewayMode,
    WD5Gateway,
    server_ssl_context,
)
from ojmicroline_thermostat.gateway import server as gateway_server
from ojmicroline_thermostat.gateway import wd5_gateway as gateway_wd5
from ojmicroline_thermostat.gateway.protobuf import (
    Message,
    encode_field,
    encode_frame,
    set_field,
)
from ojmicroline_thermostat.gateway.schedule import Slot
from ojmicroline_thermostat.gateway.wd5 import (
    changed_schedule,
    check_schedule,
    decode_schedule,
    decode_schedule_fields,
    describe,
    schedule_command,
)
from ojmicroline_thermostat.gateway.wg4 import EPOCH, device_time
from ojmicroline_thermostat.models import Schedule

from .gateway_fakes import (
    Events,
    FakeCloud,
    FakeThermostat,
    acknowledgement,
    schedule_wire,
    until,
)
from .test_gateway_wd5_server import INFO, SERIAL, STATE, login

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable
    from pathlib import Path

CAPTURED = bytes.fromhex(
    "0805200142f10508d9caf6940312e6050a680801120f0a06080610001800108812180120"
    "00120f0a0608081000180010a50918012000120f0a0608121000180010f9111801200012"
    "0f0a0608171000180010b00918012000120f0a0608111000180010c41318002000120f0a"
    "0608171000180010d00f180020000a680802120f0a060806100018001088121801200012"
    "0f0a0608081000180010a50918012000120f0a0608121000180010f91118012000120f0a"
    "0608171000180010b00918012000120f0a0608111000180010c41318002000120f0a0608"
    "171000180010d00f180020000a680803120f0a0608061000180010881218012000120f0a"
    "0608081000180010a50918012000120f0a0608121000180010f91118012000120f0a0608"
    "171000180010b00918012000120f0a0608111000180010c41318002000120f0a06081710"
    "00180010d00f180020000a680804120f0a0608061000180010881218012000120f0a0608"
    "081000180010a50918012000120f0a0608121000180010f91118012000120f0a06081710"
    "00180010b00918012000120f0a0608111000180010c41318002000120f0a060817100018"
    "0010d00f180020000a680805120f0a0608061000180010881218012000120f0a06080810"
    "00180010a50918012000120f0a0608121000180010f91118012000120f0a060817100018"
    "0010b00918012000120f0a0608111000180010c41318002000120f0a0608171000180010"
    "d00f180020000a680806120f0a0608071000180010881218012000120f0a06080a100018"
    "00108b0e18012000120f0a0608121000180010f91118012000120f0a0608171000180010"
    "b00918012000120f0a0608111000180010c41318002000120f0a0608171000180010d00f"
    "180020000a680807120f0a0608071000180010881218012000120f0a06080a1000180010"
    "8b0e18012000120f0a0608121000180010f91118012000120f0a0608171000180010b009"
    "18012000120f0a0608111000180010c41318002000120f0a0608171000180010d00f1800"
    "20001800"
)
CAPTURED_SCHEDULE = Message.parse(CAPTURED).data(8) or b""
CAPTURED_TIME = 849192281
LIMITS = (500, 4000)

# Field 8 of two full uploads of the same thermostat, with tag and length:
# the factory schedule, before any change in the app, and the schedule of
# CAPTURED on 2026-12-14, two weeks after the app sent it.
FACTORY_UPLOAD = bytes.fromhex(
    "42f10508dad2e8940312e6050a680801120f0a0608061000180010e01218012000120f0a"
    "0608081000180010d00f18012000120f0a06080c1000180010c41318002000120f0a0608"
    "0d1000180010d00f18002000120f0a0608111000180010e01218012000120f0a06081710"
    "00180010d00f180120000a680802120f0a0608061000180010e01218012000120f0a0608"
    "081000180010d00f18012000120f0a06080c1000180010c41318002000120f0a06080d10"
    "00180010d00f18002000120f0a0608111000180010e01218012000120f0a060817100018"
    "0010d00f180120000a680803120f0a0608061000180010e01218012000120f0a06080810"
    "00180010d00f18012000120f0a06080c1000180010c41318002000120f0a06080d100018"
    "0010d00f18002000120f0a0608111000180010e01218012000120f0a0608171000180010"
    "d00f180120000a680804120f0a0608061000180010e01218012000120f0a060808100018"
    "0010d00f18012000120f0a06080c1000180010c41318002000120f0a06080d1000180010"
    "d00f18002000120f0a0608111000180010e01218012000120f0a0608171000180010d00f"
    "180120000a680805120f0a0608061000180010e01218012000120f0a0608081000180010"
    "d00f18012000120f0a06080c1000180010c41318002000120f0a06080d1000180010d00f"
    "18002000120f0a0608111000180010e01218012000120f0a0608171000180010d00f1801"
    "20000a680806120f0a0608081000180010c41318012000120f0a0608001000180010f403"
    "18002000120f0a0608001000180010f40318002000120f0a0608001000180010f4031800"
    "2000120f0a0608001000180010f40318002000120f0a0608171000180010d00f18012000"
    "0a680807120f0a0608081000180010c41318012000120f0a0608001000180010f4031800"
    "2000120f0a0608001000180010f40318002000120f0a0608001000180010f40318002000"
    "120f0a0608001000180010f40318002000120f0a0608171000180010d00f180120001800"
)
APP_UPLOAD = bytes.fromhex(
    "42f10508b9aff7940312e6050a680801120f0a0608061000180010881218012000120f0a"
    "0608081000180010a50918012000120f0a0608121000180010f91118012000120f0a0608"
    "171000180010b00918012000120f0a0608111000180010c41318002000120f0a06081710"
    "00180010d00f180020000a680802120f0a0608061000180010881218012000120f0a0608"
    "081000180010a50918012000120f0a0608121000180010f91118012000120f0a06081710"
    "00180010b00918012000120f0a0608111000180010c41318002000120f0a060817100018"
    "0010d00f180020000a680803120f0a0608061000180010881218012000120f0a06080810"
    "00180010a50918012000120f0a0608121000180010f91118012000120f0a060817100018"
    "0010b00918012000120f0a0608111000180010c41318002000120f0a0608171000180010"
    "d00f180020000a680804120f0a0608061000180010881218012000120f0a060808100018"
    "0010a50918012000120f0a0608121000180010f91118012000120f0a0608171000180010"
    "b00918012000120f0a0608111000180010c41318002000120f0a0608171000180010d00f"
    "180020000a680805120f0a0608061000180010881218012000120f0a0608081000180010"
    "a50918012000120f0a0608121000180010f91118012000120f0a0608171000180010b009"
    "18012000120f0a0608111000180010c41318002000120f0a0608171000180010d00f1800"
    "20000a680806120f0a0608071000180010881218012000120f0a06080a10001800108b0e"
    "18012000120f0a0608121000180010f91118012000120f0a0608171000180010b0091801"
    "2000120f0a0608111000180010c41318002000120f0a0608171000180010d00f18002000"
    "0a680807120f0a0608071000180010881218012000120f0a06080a10001800108b0e1801"
    "2000120f0a0608121000180010f91118012000120f0a0608171000180010b00918012000"
    "120f0a0608111000180010c41318002000120f0a0608171000180010d00f180020001800"
)
FACTORY_SCHEDULE = Message.parse(FACTORY_UPLOAD).data(8) or b""
APP_SCHEDULE = Message.parse(APP_UPLOAD).data(8) or b""


def _events(*events: tuple[str, int, bool]) -> list[dict[str, Any]]:
    """Build the events of a day as the cloud API has them."""
    return [
        {
            "ScheduleType": place,
            "Clock": clock,
            "Temperature": temperature,
            "Active": active,
            "EventIsOnNextDay": False,
        }
        for place, (clock, temperature, active) in enumerate(events)
    ]


# What the app sent, as the issue lists it.
WORKDAY = _events(
    ("06:00:00", 2312, True),
    ("08:00:00", 1189, True),
    ("18:00:00", 2297, True),
    ("23:00:00", 1200, True),
    ("17:00:00", 2500, False),
    ("23:00:00", 2000, False),
)
WEEKEND = _events(
    ("07:00:00", 2312, True),
    ("10:00:00", 1803, True),
    ("18:00:00", 2297, True),
    ("23:00:00", 1200, True),
    ("17:00:00", 2500, False),
    ("23:00:00", 2000, False),
)
CAPTURED_DAYS: dict[str, Any] = {
    "Days": [
        {"WeekDayGrpNo": number, "Events": WORKDAY if number <= 5 else WEEKEND}
        for number in range(1, 8)
    ]
}


# The factory schedule: switched-off places between active ones.
FACTORY_WORKDAY = _events(
    ("06:00:00", 2400, True),
    ("08:00:00", 2000, True),
    ("12:00:00", 2500, False),
    ("13:00:00", 2000, False),
    ("17:00:00", 2400, True),
    ("23:00:00", 2000, True),
)
FACTORY_WEEKEND = _events(
    ("08:00:00", 2500, True),
    ("00:00:00", 500, False),
    ("00:00:00", 500, False),
    ("00:00:00", 500, False),
    ("00:00:00", 500, False),
    ("23:00:00", 2000, True),
)
FACTORY_DAYS: dict[str, Any] = {
    "Days": [
        {
            "WeekDayGrpNo": number,
            "Events": FACTORY_WORKDAY if number <= 5 else FACTORY_WEEKEND,
        }
        for number in range(1, 8)
    ]
}


def _requested(**changes: Any) -> dict[str, Any]:
    """Return the captured schedule with the first event of every day changed."""
    schedule = copy.deepcopy(CAPTURED_DAYS)
    for day in schedule["Days"]:
        day["Events"][0].update(changes)
    return schedule


def _upload(schedule: bytes, sequence: int = 4) -> bytes:
    """Build the part of the full upload that holds the schedule."""
    return encode_field(1, sequence) + encode_field(4, 1) + encode_field(8, schedule)


# --- Reading the schedule -----------------------------------------------------


def test_decode_captured_schedule() -> None:
    """The schedule the app sent reads as the cloud API has it, Monday first."""
    assert decode_schedule(CAPTURED_SCHEDULE) == CAPTURED_DAYS
    # The time of the change, and an 8.3 that is not understood.
    root = Message.parse(CAPTURED_SCHEDULE)
    assert root.varint(1) == CAPTURED_TIME
    assert root.varint(3) == 0


def test_captured_schedule_is_a_schedule_of_the_model() -> None:
    """The model reads it as it reads the schedule of the cloud API."""
    schedule = Schedule.from_json(decode_schedule(CAPTURED_SCHEDULE))
    assert [event.temperature for event in schedule.days[0]] == [
        2312,
        1189,
        2297,
        1200,
    ]
    assert [event.date.hour for event in schedule.days[6]] == [7, 10, 18, 23]
    assert schedule.get_lowest_temperature() == 1189


def test_thermostat_keeps_the_schedule_of_the_app() -> None:
    """Two weeks on, the thermostat uploads what the app sent, apart from 8.1."""
    uploaded = Message.parse(APP_SCHEDULE)
    sent = Message.parse(CAPTURED_SCHEDULE)
    assert uploaded.varint(1) != sent.varint(1)
    assert uploaded.fields[1:] == sent.fields[1:]
    assert decode_schedule(APP_SCHEDULE) == CAPTURED_DAYS


def test_decode_factory_schedule() -> None:
    """The factory schedule has switched-off places between active ones."""
    assert decode_schedule(FACTORY_SCHEDULE) == FACTORY_DAYS
    days = check_schedule(FACTORY_DAYS, *LIMITS)
    assert [slot.active for slot in days[1]] == [True, True, False, False, True, True]
    assert changed_schedule(FACTORY_SCHEDULE, days) == FACTORY_SCHEDULE

    # The model, like the integration, skips the places that are switched off.
    schedule = Schedule.from_json(decode_schedule(FACTORY_SCHEDULE))
    assert [event.date.hour for event in schedule.days[0]] == [6, 8, 17, 23]
    assert [event.temperature for event in schedule.days[6]] == [2500, 2000]


def test_decode_schedule_reads_the_next_day() -> None:
    """An event after midnight tells so in field 4."""
    days = check_schedule(CAPTURED_DAYS)
    days[1] = [*days[1][:4], Slot(3600, 1500, active=True, next_day=True), days[1][5]]
    late = changed_schedule(CAPTURED_SCHEDULE, days)
    assert decode_schedule(late)["Days"][0]["Events"][4] == {
        "ScheduleType": 4,
        "Clock": "01:00:00",
        "Temperature": 1500,
        "Active": True,
        "EventIsOnNextDay": True,
    }


def test_decode_schedule_fields() -> None:
    """A schedule that is not understood is left out, not refused."""
    assert decode_schedule_fields(Message.parse(CAPTURED)) == {
        "Schedule": CAPTURED_DAYS
    }
    assert not decode_schedule_fields(Message.parse(STATE))
    assert not decode_schedule_fields(Message.parse(_upload(b"\x08\x01")))
    # A flag for the next day that is neither 0 nor 1 is not understood.
    odd = CAPTURED_SCHEDULE.replace(b"\x20\x00", b"\x20\x02", 1)
    assert odd != CAPTURED_SCHEDULE
    assert not decode_schedule_fields(Message.parse(_upload(odd)))


def test_decode_schedule_without_the_next_day() -> None:
    """A thermostat that leaves field 4 out has no event on the next day."""
    days = decode_schedule(schedule_wire())["Days"]
    assert days[0]["Events"][0] == {
        "ScheduleType": 0,
        "Clock": "06:00:00",
        "Temperature": 1710,
        "Active": True,
        "EventIsOnNextDay": False,
    }


# --- Checking a schedule ------------------------------------------------------


def test_check_schedule() -> None:
    """A schedule of the cloud API is read place for place."""
    days = check_schedule(CAPTURED_DAYS, *LIMITS)
    assert sorted(days) == [1, 2, 3, 4, 5, 6, 7]
    assert days[1][0] == Slot(6 * 3600, 2312, active=True, next_day=False)
    assert days[7][4] == Slot(17 * 3600, 2500, active=False, next_day=False)


def test_check_schedule_is_lenient_where_the_cloud_is() -> None:
    """Sunday may be 0, the order of the days and HH:MM do not matter."""
    schedule = _requested(Clock="06:15")
    schedule["Days"].reverse()
    schedule["Days"][0]["WeekDayGrpNo"] = 0
    del schedule["Days"][0]["Events"][1]["EventIsOnNextDay"]
    # What a place that is switched off holds is not checked.
    schedule["Days"][0]["Events"][5]["Clock"] = "23:10:00"
    schedule["Days"][0]["Events"][5]["Temperature"] = 9000
    days = check_schedule(schedule, *LIMITS)
    assert days[7][0].seconds == 6 * 3600 + 900
    assert days[7][1].next_day is False
    assert days[7][5].seconds == 23 * 3600 + 600

    # The last events of a day may be after midnight.
    late = copy.deepcopy(CAPTURED_DAYS)
    late["Days"][0]["Events"][4].update(Active=True, Clock="01:00:00")
    late["Days"][0]["Events"][4]["EventIsOnNextDay"] = True
    assert check_schedule(late)[1][4] == Slot(3600, 2500, active=True, next_day=True)


def _with_day(**changes: Any) -> dict[str, Any]:
    """Return the captured schedule with Monday changed."""
    schedule = copy.deepcopy(CAPTURED_DAYS)
    schedule["Days"][0].update(changes)
    return schedule


def _with_event(place: int, **changes: Any) -> dict[str, Any]:
    """Return the captured schedule with an event of Monday changed."""
    schedule = copy.deepcopy(CAPTURED_DAYS)
    schedule["Days"][0]["Events"][place].update(changes)
    return schedule


SEVEN_DAYS = "seven days, each once"


@pytest.mark.parametrize(
    ("schedule", "error"),
    [
        ([], SEVEN_DAYS),
        ({}, SEVEN_DAYS),
        ({"Days": "1234567"}, SEVEN_DAYS),
        ({"Days": 7}, SEVEN_DAYS),
        ({"Days": CAPTURED_DAYS["Days"][:6]}, SEVEN_DAYS),
        ({"Days": [*CAPTURED_DAYS["Days"], CAPTURED_DAYS["Days"][0]]}, SEVEN_DAYS),
        ({"Days": [None] * 7}, SEVEN_DAYS),
        (_with_day(WeekDayGrpNo=2), SEVEN_DAYS),
        (_with_day(WeekDayGrpNo=8), SEVEN_DAYS),
        (_with_day(WeekDayGrpNo=True), SEVEN_DAYS),
        (_with_day(WeekDayGrpNo="1"), SEVEN_DAYS),
        (_with_day(Events=WORKDAY[:5]), "Monday: a day needs 6 events"),
        (_with_day(Events="events"), "Monday: a day needs 6 events"),
        (_with_day(Events=None), "Monday: a day needs 6 events"),
        (_with_day(Events=[None, *WORKDAY[1:]]), "Monday: event 1 is not"),
        (_with_event(1, Clock="6 uur"), "Monday: event 2 is not understood"),
        (_with_event(1, Clock=600), "Monday: event 2 is not understood"),
        (_with_event(1, Clock="08:00:00.5"), "Monday: event 2 is not"),
        (_with_event(1, Clock="08:00:00+01:00"), "Monday: event 2 is not"),
        (_with_event(1, Temperature=-100), "Monday: event 2 is not understood"),
        (_with_event(1, Temperature=20.5), "Monday: event 2 is not understood"),
        (_with_event(1, Temperature=True), "Monday: event 2 is not understood"),
        (_with_event(1, Active=1), "Monday: event 2 is not understood"),
        (_with_event(1, EventIsOnNextDay=None), "Monday: event 2 is not"),
        (_with_event(0, Active=False), "Monday: the first event of a day must"),
        (_with_event(0, EventIsOnNextDay=True), "Monday: the first event"),
        (_with_event(1, Clock="08:10:00"), "Monday 08:10: times must be on a"),
        (_with_event(1, Clock="05:00:00"), "Monday 05:00: the active events"),
        (_with_event(1, Clock="06:00:00"), "Monday 06:00: the active events"),
        (_with_event(1, Temperature=450), r"Monday 08:00: 4\.5 °C: temperatures"),
        (_with_event(1, Temperature=4050), r"Monday 08:00: 40\.5 °C: temper"),
    ],
)
def test_check_schedule_rejects(schedule: Any, error: str) -> None:
    """A schedule that is not in the form of the cloud API, or breaks a rule."""
    with pytest.raises(ValueError, match=error):
        check_schedule(schedule, *LIMITS)


def test_check_schedule_next_day_counts_in_the_order() -> None:
    """An event after midnight comes after every event of the day itself."""
    schedule = _with_event(3, Clock="00:30:00", EventIsOnNextDay=True)
    check_schedule(schedule)
    schedule["Days"][0]["Events"][4].update(Active=True, Clock="00:15:00")
    schedule["Days"][0]["Events"][4]["EventIsOnNextDay"] = True
    with pytest.raises(ValueError, match="Monday 00:15: the active events"):
        check_schedule(schedule)


# --- Changing the schedule ----------------------------------------------------


def test_captured_command_has_the_shape_of_ours() -> None:
    """The command of OJ's gateway is the one this library builds."""
    assert schedule_command(5, CAPTURED_SCHEDULE) == CAPTURED
    assert Message.parse(schedule_command(101, CAPTURED_SCHEDULE)).numbers == {
        1,
        4,
        8,
    }
    assert describe(Message.parse(CAPTURED)) == "seq=5 fields=1,4,8"


def test_unchanged_schedule_is_the_same() -> None:
    """Asking for the schedule the thermostat has changes nothing."""
    days = check_schedule(CAPTURED_DAYS)
    assert changed_schedule(CAPTURED_SCHEDULE, days) == CAPTURED_SCHEDULE


def test_changed_schedule_is_what_ojs_gateway_sends() -> None:
    """From another schedule, the app's schedule is built byte for byte."""
    before = changed_schedule(
        CAPTURED_SCHEDULE,
        check_schedule(_requested(Clock="05:30:00", Temperature=2000)),
        EPOCH + timedelta(seconds=CAPTURED_TIME - 3600),
    )
    assert before != CAPTURED_SCHEDULE
    moment = EPOCH + timedelta(seconds=CAPTURED_TIME)
    days = check_schedule(CAPTURED_DAYS)
    assert changed_schedule(before, days, moment) == CAPTURED_SCHEDULE


def test_changed_factory_schedule_is_what_ojs_gateway_sent() -> None:
    """From the factory schedule, the app's change is built byte for byte.

    The app's change of CAPTURED was the first change of the thermostat.
    """
    moment = EPOCH + timedelta(seconds=CAPTURED_TIME)
    days = check_schedule(CAPTURED_DAYS)
    assert changed_schedule(FACTORY_SCHEDULE, days, moment) == CAPTURED_SCHEDULE


def test_changed_schedule_keeps_what_it_does_not_know() -> None:
    """Only the fields that change are written, every other byte stays."""
    schedule = schedule_wire()
    days = check_schedule(decode_schedule(schedule))
    late = Slot(30 * 60, 1600, active=True, next_day=True)
    days[7] = [*days[7][:5], late]
    changed = changed_schedule(schedule, days, EPOCH)

    root = Message.parse(changed)
    assert root.varint(1) == device_time(EPOCH)
    assert root.varint(9) == 77
    before = Message.parse(Message.parse(schedule).data(2) or b"").fields
    after = Message.parse(root.data(2) or b"").fields
    assert after[:6] == before[:6]
    sunday = Message.parse(after[6].value if isinstance(after[6].value, bytes) else b"")
    last = Message.parse(sunday.fields[6].value)  # type: ignore[arg-type]
    # The flag that was missing is written in its place; the rest stays.
    assert [field.number for field in last.fields] == [1, 2, 3, 4, 11]
    assert last.varint(4) == 1
    assert last.data(11) == b"unknown event"
    assert decode_schedule(changed)["Days"][6]["Events"][5] == {
        "ScheduleType": 5,
        "Clock": "00:30:00",
        "Temperature": 1600,
        "Active": True,
        "EventIsOnNextDay": True,
    }


def test_changed_schedule_refuses() -> None:
    """A schedule that is not understood, or a day without six places."""
    days = check_schedule(CAPTURED_DAYS)
    with pytest.raises(ValueError, match="no week"):
        changed_schedule(b"\x08\x01", days)
    days[3] = days[3][:5]
    with pytest.raises(ValueError, match="A day needs 6 places, not 5"):
        changed_schedule(CAPTURED_SCHEDULE, days)


# --- The gateway ----------------------------------------------------------------


@pytest.fixture(name="gateway")
async def gateway_fixture(
    certificate: tuple[Path, Path], events: Events
) -> AsyncIterator[WD5Gateway]:
    """Run a gateway on a free port that answers one thermostat itself."""
    gateway = WD5Gateway(
        server_ssl_context(*certificate),
        mode=GatewayMode.LOCAL,
        listen_host="127.0.0.1",
        listen_port=0,
    )
    gateway.allowed_serials = {SERIAL}
    gateway.on_state = lambda serial, fields: events.append((serial, fields))
    await gateway.start()
    yield gateway
    await gateway.stop()


async def _connected(
    connect: Callable[[], Any], schedule: bytes | None = CAPTURED_SCHEDULE
) -> FakeThermostat:
    """Connect a thermostat that has logged in and uploaded what it holds."""
    thermostat: FakeThermostat = await connect()
    await thermostat.send(login())
    await thermostat.receive()
    # The request for the full upload.
    await thermostat.receive()
    uploads = [INFO, STATE] if schedule is None else [INFO, _upload(schedule), STATE]
    for message in uploads:
        await thermostat.send(message)
        await thermostat.receive()
    return thermostat


NEW = _requested(Clock="05:30:00", Temperature=2050)


async def _send_schedule(
    gateway: WD5Gateway, thermostat: FakeThermostat
) -> tuple[asyncio.Task[None], bytes]:
    """Start a change of the schedule, and accept it as the thermostat.

    Returns the task of the change and the schedule the thermostat was sent.
    """
    task = asyncio.create_task(gateway.set_schedule(SERIAL, NEW))
    sent = await thermostat.receive()
    schedule = sent.data(8)
    assert schedule is not None
    await thermostat.send(acknowledgement(sent.varint(1) or 0))
    # The gateway makes the thermostat connect anew.
    assert await thermostat.was_closed()
    return task, schedule


def _logged(gateway: WD5Gateway) -> list[str]:
    """Return the history of the gateway without the times."""
    return [line.split(" UTC ", 1)[1] for line in gateway.history]


def _schedules(events: Events) -> list[dict[str, Any]]:
    """Return the schedules the gateway reported, in order."""
    return [fields["Schedule"] for _, fields in events if "Schedule" in fields]


async def test_upload_reports_the_schedule(
    gateway: WD5Gateway, events: Events, connect: Callable[[], Any]
) -> None:
    """The schedule a thermostat uploads is reported as the cloud API has it."""
    await _connected(connect)
    assert _schedules(events) == [CAPTURED_DAYS]
    assert SERIAL in gateway.connected


async def test_set_schedule(
    gateway: WD5Gateway, events: Events, connect: Callable[[], Any]
) -> None:
    """A schedule counts once the thermostat uploads it on a new connection."""
    thermostat = await _connected(connect)

    task = asyncio.create_task(gateway.set_schedule(SERIAL, NEW))
    sent = await thermostat.receive()
    # The complete week, as OJ's gateway sends it, and no state: the mode
    # stays as it is.
    assert sent.numbers == {1, 4, 8}
    assert sent.varint(1) == 101
    schedule = sent.data(8)
    assert schedule is not None
    assert decode_schedule(schedule) == NEW
    assert Message.parse(schedule).varint(3) == 0
    assert Message.parse(schedule).varint(1) != CAPTURED_TIME
    assert not task.done()

    await thermostat.send(acknowledgement(101))
    # The thermostat reports the schedule it accepted right away.
    await until(lambda: _schedules(events)[-1] == NEW)
    assert await thermostat.was_closed()
    await until(lambda: SERIAL not in gateway.connected)
    assert not task.done()

    # The thermostat stores it with another time of the change.
    await _connected(connect, set_field(schedule, 1, CAPTURED_TIME + 60))
    await task
    # The schedule comes before the state in the upload.
    assert f"Thermostat {SERIAL} kept the new schedule" in _logged(gateway)
    assert SERIAL not in gateway._readbacks  # pylint: disable=protected-access

    # The next change starts from the schedule the thermostat uploaded.
    await gateway.set_schedule(SERIAL, NEW)
    assert gateway.history[-1].endswith(
        f"The schedule of thermostat {SERIAL} does not change"
    )


async def test_set_schedule_that_does_not_change(
    gateway: WD5Gateway, connect: Callable[[], Any]
) -> None:
    """Nothing is sent when the thermostat already has the schedule."""
    thermostat = await _connected(connect)
    await gateway.set_schedule(SERIAL, CAPTURED_DAYS)
    assert gateway.history[-1].endswith(
        f"The schedule of thermostat {SERIAL} does not change"
    )

    # The next command is the first one the thermostat gets.
    task = asyncio.create_task(gateway.set_mode(SERIAL, REGULATION_SCHEDULE))
    sent = await thermostat.receive()
    assert sent.varint(1) == 101
    assert 8 not in sent
    await thermostat.send(acknowledgement(101))
    await task


async def test_set_schedule_that_was_not_kept(
    gateway: WD5Gateway, connect: Callable[[], Any]
) -> None:
    """A thermostat that uploads the old schedule did not keep the new one."""
    thermostat = await _connected(connect)
    task, _ = await _send_schedule(gateway, thermostat)
    await _connected(connect)
    with pytest.raises(OJMicrolineError, match="did not keep the schedule"):
        await task
    assert f"Thermostat {SERIAL} uploaded another schedule than it accepted" in _logged(
        gateway
    )


async def test_set_schedule_compares_only_active_events(
    gateway: WD5Gateway, connect: Callable[[], Any]
) -> None:
    """What a place that is switched off holds does not count."""
    thermostat = await _connected(connect)
    task, schedule = await _send_schedule(gateway, thermostat)
    cleared = copy.deepcopy(NEW)
    for day in cleared["Days"]:
        day["Events"][5].update(Clock="00:00:00", Temperature=500)
    stored = changed_schedule(schedule, check_schedule(cleared))
    assert stored != schedule
    await _connected(connect, stored)
    await task


async def test_set_schedule_that_is_not_confirmed(
    gateway: WD5Gateway,
    connect: Callable[[], Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A thermostat that does not upload its schedule in time is not confirmed."""
    monkeypatch.setattr(gateway_wd5, "READBACK_TIMEOUT", 0.05)
    thermostat = await _connected(connect)
    task, _ = await _send_schedule(gateway, thermostat)
    with pytest.raises(OJMicrolineUnconfirmedError, match="did not confirm"):
        await task
    assert gateway.history[-1].endswith(
        f"Thermostat {SERIAL} did not upload its schedule within 0.05 seconds"
    )
    assert SERIAL not in gateway._readbacks  # pylint: disable=protected-access


async def test_set_schedule_read_back_is_not_understood(
    gateway: WD5Gateway, connect: Callable[[], Any]
) -> None:
    """A schedule that comes back in a form that is not understood is an error."""
    thermostat = await _connected(connect)
    task, _ = await _send_schedule(gateway, thermostat)
    await _connected(connect, b"\x08\x01")
    with pytest.raises(OJMicrolineError, match="not understood"):
        await task


async def test_set_schedule_refuses(
    gateway: WD5Gateway, connect: Callable[[], Any]
) -> None:
    """A change that cannot be built fails before anything is sent."""
    with pytest.raises(ValueError, match="seven days"):
        await gateway.set_schedule(SERIAL, {"Days": []})
    with pytest.raises(OJMicrolineConnectionError, match="is not connected"):
        await gateway.set_schedule(SERIAL, NEW)

    # Connected, but the schedule is not there yet.
    await _connected(connect, None)
    with pytest.raises(OJMicrolineConnectionError, match="not reported its schedule"):
        await gateway.set_schedule(SERIAL, NEW)

    # A schedule this library does not understand is not changed.
    await _connected(connect, b"\x08\x01")
    with pytest.raises(OJMicrolineError, match="schedule of the thermostat is not"):
        await gateway.set_schedule(SERIAL, NEW)


async def test_late_acknowledgement_of_a_schedule(
    gateway: WD5Gateway,
    events: Events,
    connect: Callable[[], Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A schedule that is accepted after the wait ended keeps the connection."""
    monkeypatch.setattr(gateway_server, "ACKNOWLEDGE_TIMEOUT", 0.05)
    monkeypatch.setattr(gateway_server, "tcp_state", lambda _writer: "")
    thermostat = await _connected(connect)
    with pytest.raises(OJMicrolineTimeoutError, match="did not acknowledge"):
        await gateway.set_schedule(SERIAL, NEW)
    sent = await thermostat.receive()

    await thermostat.send(acknowledgement(sent.varint(1) or 0))
    await until(lambda: _schedules(events)[-1] == NEW)
    assert SERIAL in gateway.connected
    assert SERIAL not in gateway._readbacks  # pylint: disable=protected-access

    # The next change starts from the schedule the thermostat accepted.
    await gateway.set_schedule(SERIAL, NEW)
    assert gateway.history[-1].endswith(
        f"The schedule of thermostat {SERIAL} does not change"
    )


# --- Relayed -------------------------------------------------------------------


@pytest.fixture(name="relay")
async def relay_fixture(
    certificate: tuple[Path, Path], cloud: FakeCloud, events: Events
) -> AsyncIterator[WD5Gateway]:
    """Run a gateway that relays one thermostat to a fake OJ gateway."""
    endpoint = GatewayEndpoint(
        host=WD5_R1099.host,
        port=cloud.port,
        upstream_ip="127.0.0.1",
        pin_sha256=cloud.fingerprint,
    )
    gateway = WD5Gateway(
        server_ssl_context(*certificate),
        mode=GatewayMode.RELAY,
        endpoint=endpoint,
        listen_host="127.0.0.1",
        listen_port=0,
    )
    gateway.allowed_serials = {SERIAL}
    gateway.on_state = lambda serial, fields: events.append((serial, fields))
    await gateway.start()
    yield gateway
    await gateway.stop()


async def _relayed(relay: WD5Gateway, schedule: bytes) -> FakeThermostat:
    """Connect a relayed thermostat that uploaded what it holds."""
    thermostat = await FakeThermostat.connect(relay.port)
    await thermostat.send(login())
    await thermostat.receive()
    assert relay.is_relayed(SERIAL)
    for message in (INFO, _upload(schedule), STATE):
        await thermostat.send(message)
        await thermostat.receive()
    return thermostat


async def test_schedule_of_the_app_is_taken_over(
    relay: WD5Gateway, cloud: FakeCloud, events: Events
) -> None:
    """A schedule of OJ's gateway counts once the thermostat accepted it."""
    before = changed_schedule(CAPTURED_SCHEDULE, check_schedule(NEW))
    thermostat = await _relayed(relay, before)
    try:
        assert _schedules(events) == [NEW]

        await cloud.send(CAPTURED)
        assert await thermostat.receive_frame() == encode_frame(CAPTURED)
        assert _schedules(events) == [NEW]
        await thermostat.send(acknowledgement(5))
        await until(lambda: _schedules(events)[-1] == CAPTURED_DAYS)
        await until(lambda: len(cloud.received) == 5)

        # A change to the same schedule starts from it, and changes nothing.
        await relay.set_schedule(SERIAL, CAPTURED_DAYS)
        assert relay.history[-1].endswith("does not change")
    finally:
        await thermostat.close()


async def test_set_schedule_starts_from_what_ojs_gateway_has_under_way(
    relay: WD5Gateway, cloud: FakeCloud
) -> None:
    """A schedule of the app that is on its way is what a change starts from."""
    thermostat = await _relayed(relay, schedule_wire())
    try:
        await cloud.send(CAPTURED)
        await thermostat.receive_frame()
        # The thermostat has not answered it yet: the change starts from it,
        # so nothing changes.
        await relay.set_schedule(SERIAL, CAPTURED_DAYS)
        assert relay.history[-1].endswith("does not change")

        # Built on the schedule of the app, not on the upload.
        task = asyncio.create_task(relay.set_schedule(SERIAL, NEW))
        sent = await thermostat.receive()
        schedule = sent.data(8)
        assert schedule is not None
        assert Message.parse(schedule).varint(3) == 0
        assert decode_schedule(schedule) == NEW
        await thermostat.send(acknowledgement(5))
        await thermostat.send(acknowledgement(sent.varint(1) or 0))
        assert await thermostat.was_closed()
        # OJ's gateway never sees the command nor its answer.
        assert [message.varint(1) for message in cloud.received][-1] == 5

        again = await _relayed(relay, schedule)
        await task
        await again.close()
    finally:
        await thermostat.close()


async def test_state_command_does_not_touch_the_schedule(
    gateway: WD5Gateway, events: Events, connect: Callable[[], Any]
) -> None:
    """A mode is a state alone: the schedule the thermostat has stays."""
    thermostat = await _connected(connect)
    task = asyncio.create_task(gateway.set_mode(SERIAL, REGULATION_SCHEDULE))
    sent = await thermostat.receive()
    assert sent.numbers == {1, 4, 9}
    await thermostat.send(acknowledgement(101))
    await task
    assert _schedules(events) == [CAPTURED_DAYS]
