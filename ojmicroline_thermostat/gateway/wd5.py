"""Adapted from patricknitsch/ioBroker.schlueter-thermostat (MIT): WD5 messages.

Messages between a WD5-series thermostat (OWD5, MWD5) and its device gateway.
There is no published specification. The field numbers and their meaning are
as that project observed them on an OWD5 thermostat with firmware 1013W220;
see the LICENSE file in this package. The frames and the TLS connection are
those of the WG4 series; the fields are not.

Every message has a sequence number in field 1. An acknowledgement repeats
that number with field 3 set to 1. A message that wants an answer has field 4
set to 1.

From the thermostat:

    field 5          login: 5.1 the serial number, 5.2 the device type, 5.3
                     the firmware, 5.5 the clock {1 hour, 2 minute, 3 second}
    field 6          heartbeat, about once a minute: 6.1 the time, 6.2 the
                     room temperature, 6.3 the floor temperature, 6.5 whether
                     the floor is heating; 6.4, 6.6 and 6.7 are not known
    field 7          device info: 7.2 the name, 7.3 the time zone in seconds,
                     7.16 the MAC address, 7.17 the load in W
    field 8          schedule: 8.1 the time of the change, 8.2 the week,
                     which has a day in every field 1 {1 the number of the
                     day, 2 an event, once per place}; an event is {1 the
                     clock, 2 the temperature, 3 whether it is active, 4
                     whether it is on the next day}. 8.3 was 0.
    field 9          state, with only the fields that matter in its mode
    field 12         clock: 12.1 the time, 12.2 the time zone in seconds;
                     12.3 is not known
    fields 1 and 3   acknowledgement of a command

To the thermostat:

    field 12         in the answer to a login, and to every other message
                     that wants an answer: 12.1 the server time
    field 10         after the answer to a login: 10.1 the server time and
                     10.2 = 1, the request for the full upload
    field 9          a command: the complete state the thermostat has to
                     take over
    field 8          a command: the complete schedule the thermostat has to
                     take over, seven days of six places

State (field 9): 9.1 the time of the change, 9.2 the regulation mode (the
codes of the cloud API: 1 schedule, 2 comfort, 3 manual, 4 vacation, 6 frost
protection, 8 boost, 9 eco), 9.3 comfort {1 setpoint, 2 end}, 9.4 manual
{1 setpoint}, 9.5 vacation {1 enabled, 2 first day, 3 last day, 4 setpoint},
9.6 boost {1 end} and 9.7 frost protection {1 setpoint}. What 9.8 and 9.9 mean
is not known.

The schedule has the layout of the WG4 series, see schedule.py, with an event
on the next day as well. Seen in a capture of an MWD5 with firmware 1013W220
(issue 500 of the Home Assistant integration): the thermostat has six places a
day, the active events come first in the order of their times, and a place
that is switched off keeps its time and temperature.

Setpoints on the wire are in 1/200 °C, the measured temperatures and those of
the schedule in 1/100 °C. This library uses 1/100 °C everywhere. The times in
6.1, 9.1, 10.1 and 12.1 are seconds since 2000-01-01 UTC. A day is {1 year,
2 month, 3 day} and an end is {1 a day, 2 {1 hour, 2 minute, 3 second}}. Both
are in the local time of the thermostat, and 1970-01-01 means "not set".
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, timezone
from typing import Any, cast

from ojmicroline_thermostat.const import (
    REGULATION_BOOST,
    REGULATION_COMFORT,
    REGULATION_ECO,
    REGULATION_FROST_PROTECTION,
    REGULATION_MANUAL,
    REGULATION_SCHEDULE,
    REGULATION_VACATION,
)

from .protobuf import (
    LENGTH_DELIMITED,
    VARINT,
    Message,
    brief,
    encode_field,
    from_wire,
    set_field,
    set_repeated,
    to_wire,
)
from .schedule import (
    DAY,
    DAY_EVENT,
    SCHEDULE_SLOTS,
    SCHEDULE_STEP,
    Slot,
    changed_days,
    changed_event,
    check_temperature,
    contents,
    read_days,
    show_clock,
    show_hours,
    week,
)
from .wg4 import device_time

FIELD_SEQUENCE = 1
FIELD_ACKNOWLEDGED = 3
FIELD_WANTS_ANSWER = 4
FIELD_LOGIN = 5
FIELD_TELEMETRY = 6
FIELD_DEVICE_INFO = 7
FIELD_SCHEDULE = 8
FIELD_STATE = 9
FIELD_UPLOAD_REQUEST = 10
FIELD_SERVER_TIME = 12

# What a day or an end that is not set decodes to.
NOT_SET = "1970-01-01T00:00:00"

_LOGIN_SERIAL = 1
_LOGIN_DEVICE_TYPE = 2
_LOGIN_FIRMWARE = 3
_LOGIN_CLOCK = 5
_TELEMETRY_TIME = 1
_TELEMETRY_ROOM = 2
_TELEMETRY_FLOOR = 3
# Seen on an OWD5 with firmware 1013W213, next to the power meter of the
# house: 6.5 is 1 while the floor draws power and 0 while it does not. 6.4,
# which the project this comes from reads as heating, stayed 0 there.
_TELEMETRY_HEATING = 5
_INFO_NAME = 2
_INFO_TIME_ZONE = 3
_INFO_LOAD = 17
_STATE_TIME = 1
_STATE_MODE = 2
_STATE_COMFORT = 3
_STATE_MANUAL = 4
_STATE_VACATION = 5
_STATE_BOOST = 6
_STATE_FROST_PROTECTION = 7
# Field 1 of comfort, manual and frost protection is their setpoint.
_SETPOINT = 1
_COMFORT_END = 2
_VACATION_ENABLED = 1
_VACATION_BEGIN = 2
_VACATION_END = 3
_VACATION_SETPOINT = 4
_BOOST_END = 1
_UPLOAD_TIME = 1
_UPLOAD_FULL = 2
_SERVER_TIME = 1
_END_DAY = 1
_END_CLOCK = 2

# The parts of a state that hold several values of their own.
_STATE_PARTS = frozenset(
    {
        _STATE_COMFORT,
        _STATE_MANUAL,
        _STATE_VACATION,
        _STATE_BOOST,
        _STATE_FROST_PROTECTION,
    }
)
# The wire types set_field() writes.
_SETTABLE = frozenset({VARINT, LENGTH_DELIMITED})

# The names of the days of the schedule, by their number, for a message to a
# user.
_DAY_NAMES = {
    1: "Monday",
    2: "Tuesday",
    3: "Wednesday",
    4: "Thursday",
    5: "Friday",
    6: "Saturday",
    7: "Sunday",
}

_EMPTY = Message(())
_UNSET_DAY = date(1970, 1, 1)
_SECONDS_PER_DAY = 86400

# The setpoints of a state that default_state() builds, by their name in the
# cloud API, and what each one is as long as it is not known. The defaults are
# those of the adapter this module is adapted from.
_DEFAULT_SETPOINTS = {
    "ComfortSetpoint": 2100,
    "ManualModeSetpoint": 0,
    "VacationTemperature": 500,
    "FrostProtectionTemperature": 500,
}

_MODE_NAMES = {
    REGULATION_SCHEDULE: "schedule",
    REGULATION_COMFORT: "comfort",
    REGULATION_MANUAL: "manual",
    REGULATION_VACATION: "vacation",
    REGULATION_FROST_PROTECTION: "frost protection",
    REGULATION_BOOST: "boost",
    REGULATION_ECO: "eco",
}

# What describe() shows of a decoded message, and under which name. The name
# of the thermostat is chosen by its owner and stays out of the log.
_LABELS = {
    "RoomTemperature": "room",
    "FloorTemperature": "floor",
    "Heating": "heating",
    "ComfortSetpoint": "comfort",
    "ComfortEndTime": "comfort-end",
    "ManualModeSetpoint": "manual",
    "VacationEnabled": "vacation",
    "VacationBeginDay": "vacation-begin",
    "VacationEndDay": "vacation-end",
    "VacationTemperature": "vacation-setpoint",
    "BoostEndTime": "boost-end",
    "FrostProtectionTemperature": "frost-protection",
    "TimeZone": "zone",
    "LoadWatts": "load",
}
_TEMPERATURES = frozenset(
    {
        "RoomTemperature",
        "FloorTemperature",
        "ComfortSetpoint",
        "ManualModeSetpoint",
        "VacationTemperature",
        "FrostProtectionTemperature",
    }
)
# The fields of a heartbeat and of a state that describe() interprets or, as
# their time, leaves out.
_TELEMETRY_SHOWN = frozenset(
    {_TELEMETRY_TIME, _TELEMETRY_ROOM, _TELEMETRY_FLOOR, _TELEMETRY_HEATING}
)
_STATE_SHOWN = frozenset(
    {
        _STATE_TIME,
        _STATE_MODE,
        _STATE_COMFORT,
        _STATE_MANUAL,
        _STATE_VACATION,
        _STATE_BOOST,
        _STATE_FROST_PROTECTION,
    }
)
# The fields of the device info and of the clock that describe() shows when
# they hold a number, to find where a thermostat tells that summer time is on:
# the device info fields that are not known, and the time zone of the clock
# with the field after it (12.3 was 0 in a heartbeat of an OWD5 in November).
# Only these: another field may hold something about the owner, and the
# history ends up in diagnostics.
_INFO_CANDIDATES = frozenset({6, 7, 10, 11, 13, 14})
_CLOCK_CANDIDATES = frozenset({2, 3})


@dataclass(frozen=True)
class Login:
    """What a thermostat tells about itself when it logs in.

    The serial number is SerialNumber in the cloud API and the firmware is
    SWversion. The clock is the local time of the thermostat. A part that the
    login does not hold, or that is not what it should be, is None.
    """

    serial: str
    device_type: int | None
    firmware: str | None
    clock: time | None


@dataclass(frozen=True)
class Vacation:
    """A vacation: whether it is enabled, and its first and last day.

    The days are in the local time of the thermostat. A day that is None is
    not set, which the thermostat stores as 1970-01-01.
    """

    enabled: bool
    begin: date | None = None
    end: date | None = None


def decode_login(message: Message) -> Login | None:
    """Return what a thermostat tells about itself in its login.

    Unlike the login of the WG4 series, this one holds no email address.

    Args:
    ----
        message: The first message of a connection.

    Returns:
    -------
        The login, or None if the message is not one: it has no field 5 that
        holds a serial number of printable characters.

    Raises:
    ------
        ValueError: The login is malformed.

    """
    login = message.message(FIELD_LOGIN)
    if login is None:
        return None
    serial = _text(login.data(_LOGIN_SERIAL))
    if serial is None:
        return None
    return Login(
        serial=serial,
        device_type=login.varint(_LOGIN_DEVICE_TYPE),
        firmware=_text(login.data(_LOGIN_FIRMWARE)),
        clock=_clock(login.message(_LOGIN_CLOCK)),
    )


def is_answer(message: Message) -> bool:
    """Tell whether a message acknowledges a message that was sent."""
    return FIELD_ACKNOWLEDGED in message and FIELD_WANTS_ANSWER not in message


def wants_answer(message: Message) -> bool:
    """Tell whether a message wants an answer, see answer()."""
    return message.varint(FIELD_WANTS_ANSWER) == 1 and FIELD_ACKNOWLEDGED not in message


def answer(sequence: int, moment: datetime | None = None) -> bytes:
    """Build the answer to a message that wants one, as OJ's gateway sends it.

    Args:
    ----
        sequence: The sequence number of the message.
        moment: The server time as a timezone-aware moment; now when omitted.

    Returns:
    -------
        The encoded message.

    """
    return (
        encode_field(FIELD_SEQUENCE, sequence)
        + encode_field(FIELD_ACKNOWLEDGED, 1)
        + _server_time(moment)
    )


def login_answer(sequence: int, moment: datetime | None = None) -> bytes:
    """Build the answer to a login, which also tells the thermostat the time.

    Args:
    ----
        sequence: The sequence number of the login.
        moment: The server time as a timezone-aware moment; now when omitted.

    Returns:
    -------
        The encoded message.

    """
    return (
        encode_field(FIELD_SEQUENCE, sequence)
        + encode_field(FIELD_ACKNOWLEDGED, 1)
        + encode_field(FIELD_WANTS_ANSWER, 1)
        + _server_time(moment)
    )


def upload_request(moment: datetime | None = None) -> bytes:
    """Build the request for the full upload, sent after the answer to a login.

    The thermostat acknowledges it, and then uploads its device info, its
    schedule and its state.

    Args:
    ----
        moment: The server time as a timezone-aware moment; now when omitted.

    Returns:
    -------
        The encoded message. Its sequence number is 0.

    """
    request = encode_field(_UPLOAD_TIME, device_time(moment)) + encode_field(
        _UPLOAD_FULL, 1
    )
    return (
        encode_field(FIELD_SEQUENCE, 0)
        + encode_field(FIELD_WANTS_ANSWER, 1)
        + encode_field(FIELD_UPLOAD_REQUEST, request)
    )


def decode_telemetry(message: Message) -> dict[str, Any]:
    """Translate the heartbeat of a message to cloud API fields.

    Args:
    ----
        message: A message from the thermostat.

    Returns:
    -------
        The room and floor temperature in 1/100 °C and whether the floor is
        heating, as far as the message reports them.

    Raises:
    ------
        ValueError: The heartbeat is malformed.

    """
    telemetry = _nested(message, FIELD_TELEMETRY)
    return _reported(
        {
            "RoomTemperature": telemetry.varint(_TELEMETRY_ROOM),
            "FloorTemperature": telemetry.varint(_TELEMETRY_FLOOR),
            "Heating": _flag(telemetry, _TELEMETRY_HEATING),
        }
    )


def decode_state(message: Message) -> dict[str, Any]:
    """Translate the state and device info of a message to cloud API fields.

    The result uses the names and units of the thermostat JSON of the cloud
    API, so it can be laid over that JSON. Only LoadWatts is not in that JSON.
    A thermostat reports the fields that matter in its mode, so most messages
    give some of these fields.

    A day or an end that is not set is NOT_SET, as the thermostat sends it.
    One that is no date at all is left out.

    Args:
    ----
        message: A message from the thermostat, or a command sent to it.

    Returns:
    -------
        The fields the message reports; empty if it has neither state nor
        device info.

    Raises:
    ------
        ValueError: The state or the device info is malformed.

    """
    state = _nested(message, FIELD_STATE)
    comfort = _nested(state, _STATE_COMFORT)
    vacation = _nested(state, _STATE_VACATION)
    boost = _nested(state, _STATE_BOOST)
    info = _nested(message, FIELD_DEVICE_INFO)
    name = info.data(_INFO_NAME)
    return _reported(
        {
            "RegulationMode": state.varint(_STATE_MODE),
            "ComfortSetpoint": _setpoint(comfort, _SETPOINT),
            "ComfortEndTime": decode_date_time(comfort.message(_COMFORT_END)),
            "ManualModeSetpoint": _setpoint(_nested(state, _STATE_MANUAL), _SETPOINT),
            "VacationEnabled": _flag(vacation, _VACATION_ENABLED),
            "VacationBeginDay": decode_date(vacation.message(_VACATION_BEGIN)),
            "VacationEndDay": decode_date(vacation.message(_VACATION_END)),
            "VacationTemperature": _setpoint(vacation, _VACATION_SETPOINT),
            "BoostEndTime": decode_date_time(boost.message(_BOOST_END)),
            "FrostProtectionTemperature": _setpoint(
                _nested(state, _STATE_FROST_PROTECTION), _SETPOINT
            ),
            # A thermostat may have no name of its own while the cloud API
            # gives it one (seen on an OWD5), so an empty name is not reported.
            "ThermostatName": name.decode(errors="replace") if name else None,
            "TimeZone": _signed(info.varint(_INFO_TIME_ZONE)),
            "LoadWatts": info.varint(_INFO_LOAD),
        }
    )


def decode_date_time(fields: Message | None) -> str | None:
    """Return an end, {1 a day, 2 a time}, the way the cloud API writes it.

    Args:
    ----
        fields: The end, or None if the thermostat sent none.

    Returns:
    -------
        The local time of the thermostat as YYYY-MM-DDTHH:MM:SS, which is
        NOT_SET for an end that is not set. None without an end, or if it is
        not a date and a time.

    Raises:
    ------
        ValueError: The end is malformed.

    """
    if fields is None:
        return None
    day = _day(fields.message(_END_DAY))
    clock = _clock(fields.message(_END_CLOCK))
    if day is None or clock is None:
        return None
    return f"{day.isoformat()}T{clock.isoformat()}"


def decode_date(fields: Message | None) -> str | None:
    """Return a day, {1 year, 2 month, 3 day}, the way the cloud API writes it.

    Args:
    ----
        fields: The day, or None if the thermostat sent none.

    Returns:
    -------
        The day as YYYY-MM-DDT00:00:00, which is NOT_SET for a day that is not
        set. None without a day, or if it is not a date.

    """
    day = _day(fields)
    return None if day is None else f"{day.isoformat()}T00:00:00"


def encode_date(day: date | None) -> bytes:
    """Encode a day as {1 year, 2 month, 3 day}; None is a day that is not set."""
    return _with_day(b"", day)


def encode_date_time(local: datetime | None) -> bytes:
    """Encode an end as {1 a day, 2 a time}.

    Args:
    ----
        local: The end in the local time of the thermostat, see local_in().
            Its date and time are written as they are, whatever its time zone.
            None is an end that is not set.

    Returns:
    -------
        The encoded end.

    """
    return _with_end(b"", local)


def clock_offset(clock: time, moment: datetime | None = None) -> int:
    """Return how far the clock of a thermostat is ahead of UTC.

    The login holds the clock without its day, so the offset is taken to be
    less than half a day either way.

    Args:
    ----
        clock: The clock of the thermostat, as its login tells it.
        moment: The timezone-aware moment of the login; now when omitted.

    Returns:
    -------
        The offset in seconds, from -43200 up to but not including 43200.

    """
    if moment is None:
        moment = datetime.now(tz=UTC)
    moment = moment.astimezone(UTC)
    local = clock.hour * 3600 + clock.minute * 60 + clock.second
    utc = moment.hour * 3600 + moment.minute * 60 + moment.second
    half_day = _SECONDS_PER_DAY // 2
    return (local - utc + half_day) % _SECONDS_PER_DAY - half_day


def local_in(minutes: int, time_zone: int, moment: datetime | None = None) -> datetime:
    """Return the local time of a thermostat, some minutes from a moment.

    Args:
    ----
        minutes: The number of minutes after the moment.
        time_zone: The offset of the thermostat to UTC in seconds, which is
            TimeZone in what decode_state() returns.
        moment: A timezone-aware moment; now when omitted.

    Returns:
    -------
        That time in the time zone of the thermostat, for changed_state().

    Raises:
    ------
        ValueError: The time zone is a day or more away from UTC.

    """
    if abs(time_zone) >= _SECONDS_PER_DAY:
        msg = f"A time zone of {time_zone} seconds is a day or more away from UTC"
        raise ValueError(msg)
    if moment is None:
        moment = datetime.now(tz=UTC)
    zone = timezone(timedelta(seconds=time_zone))
    return (moment + timedelta(minutes=minutes)).astimezone(zone)


def default_state(
    fields: Mapping[str, Any] | None = None, moment: datetime | None = None
) -> bytes:
    """Build a complete state as OJ's gateway sends it, from what is known.

    A thermostat reports only the fields that matter in its mode, while a
    command holds a complete state. This state is the base of a command,
    see changed_state(), as long as no command of OJ's gateway was seen that
    can be the base. It is in the schedule mode, has no vacation, and no end of
    a comfort hold or of a boost.

    A thermostat that takes this state over loses what it has stored in the
    fields that are not known here, so pass every setpoint that is known.

    Args:
    ----
        fields: What is known of the thermostat, by the names of the cloud
            API: decode_state() results, or the thermostat JSON of that API.
            Of these, ComfortSetpoint, ManualModeSetpoint, VacationTemperature
            and FrostProtectionTemperature are used. A setpoint that is not
            known becomes 21 °C for comfort, 0 °C for manual and 5 °C for
            the other two.
        moment: The time of the change as a timezone-aware moment; now when
            omitted.

    Returns:
    -------
        The encoded state.

    """
    known = {} if fields is None else fields
    wire = {
        name: to_wire(default if known.get(name) is None else known[name])
        for name, default in _DEFAULT_SETPOINTS.items()
    }
    not_set = encode_date_time(None)
    comfort = encode_field(_SETPOINT, wire["ComfortSetpoint"]) + encode_field(
        _COMFORT_END, not_set
    )
    vacation = (
        encode_field(_VACATION_ENABLED, 0)
        + encode_field(_VACATION_BEGIN, encode_date(None))
        + encode_field(_VACATION_END, encode_date(None))
        + encode_field(_VACATION_SETPOINT, wire["VacationTemperature"])
    )
    return (
        encode_field(_STATE_TIME, device_time(moment))
        + encode_field(_STATE_MODE, REGULATION_SCHEDULE)
        + encode_field(_STATE_COMFORT, comfort)
        + encode_field(
            _STATE_MANUAL, encode_field(_SETPOINT, wire["ManualModeSetpoint"])
        )
        + encode_field(_STATE_VACATION, vacation)
        + encode_field(_STATE_BOOST, encode_field(_BOOST_END, not_set))
        + encode_field(
            _STATE_FROST_PROTECTION,
            encode_field(_SETPOINT, wire["FrostProtectionTemperature"]),
        )
        # OJ's gateway sends 9.8 = 1 and 9.9 = 0; what they mean is not known.
        + encode_field(8, 1)
        + encode_field(9, 0)
    )


# Each argument after the state is a separate part of the change.
def changed_state(  # noqa: PLR0913 # pylint: disable=too-many-arguments
    state: bytes,
    mode: int | None = None,
    temperature: int | None = None,
    moment: datetime | None = None,
    *,
    end: datetime | None = None,
    vacation: Vacation | None = None,
) -> bytes:
    """Return a complete state with another mode, setpoint, end or vacation.

    The result is the state with a new time. Only the fields named here are
    changed, each in its place: everything else, down to the parts of a day
    or an end that are not understood, stays as it was sent.

    Args:
    ----
        state: A complete state (field 9): the last one OJ's gateway or this
            gateway sent the thermostat, or default_state().
        mode: The regulation mode to switch to; None keeps the mode.
        temperature: The setpoint in 1/100 °C, if the mode given here is the
            comfort or the manual mode; it goes into the field of that mode.
            None keeps the setpoint. With another mode, or without one, it is
            ignored.
        moment: The time of the change as a timezone-aware moment; now when
            omitted.
        end: The end of the hold or the boost, if the mode given here is the
            comfort or the boost mode, in the local time of the thermostat,
            see local_in(). None keeps the end the state has, which has
            passed unless the thermostat is in that mode. With another mode,
            or without one, it is ignored.
        vacation: The vacation to store. Its setpoint stays as it is, as in
            the commands of OJ's gateway. A vacation that has begun goes with
            the vacation mode, which this does not set.

    Returns:
    -------
        The encoded state.

    Raises:
    ------
        ValueError: The state is malformed, or the temperature is negative.

    """
    changed = set_field(state, _STATE_TIME, device_time(moment))
    if mode is not None:
        changed = set_field(changed, _STATE_MODE, mode)
    if vacation is not None:
        stored = _content(state, _STATE_VACATION)
        begin = _with_day(_content(stored, _VACATION_BEGIN), vacation.begin)
        last = _with_day(_content(stored, _VACATION_END), vacation.end)
        stored = set_field(stored, _VACATION_ENABLED, int(vacation.enabled))
        stored = set_field(stored, _VACATION_BEGIN, begin)
        stored = set_field(stored, _VACATION_END, last)
        changed = set_field(changed, _STATE_VACATION, stored)
    if mode == REGULATION_MANUAL and temperature is not None:
        manual = _content(state, _STATE_MANUAL)
        manual = set_field(manual, _SETPOINT, to_wire(temperature))
        changed = set_field(changed, _STATE_MANUAL, manual)
    if mode == REGULATION_COMFORT:
        comfort = _content(state, _STATE_COMFORT)
        if temperature is not None:
            comfort = set_field(comfort, _SETPOINT, to_wire(temperature))
        if end is not None:
            until = _with_end(_content(comfort, _COMFORT_END), end)
            comfort = set_field(comfort, _COMFORT_END, until)
        if temperature is not None or end is not None:
            changed = set_field(changed, _STATE_COMFORT, comfort)
    if mode == REGULATION_BOOST and end is not None:
        boost = _content(state, _STATE_BOOST)
        until = _with_end(_content(boost, _BOOST_END), end)
        changed = set_field(changed, _STATE_BOOST, set_field(boost, _BOOST_END, until))
    return changed


def merged_state(state: bytes, reported: bytes) -> bytes:
    """Return a state with what another state holds laid over it.

    A thermostat only reports the part of its state that matters in its mode,
    and a command of OJ's gateway may leave parts out. Every value the other
    state holds replaces that of the state; everything else stays as it is.

    Args:
    ----
        state: A state (field 9), such as the last command a thermostat took.
        reported: The state to lay over it, such as what the thermostat
            reported since.

    Returns:
    -------
        The encoded state.

    Raises:
    ------
        ValueError: One of the states is malformed.

    """
    for part in Message.parse(reported).fields:
        if part.number in _STATE_PARTS:
            if part.wire_type != LENGTH_DELIMITED:
                # Not the part this library knows; the state keeps its own.
                continue
            # A setpoint that is reported must not erase the end beside it.
            content = _content(state, part.number)
            for value in Message.parse(cast("bytes", part.value)).fields:
                if value.wire_type in _SETTABLE:
                    content = set_field(content, value.number, value.value)
            state = set_field(state, part.number, content)
        elif part.wire_type in _SETTABLE:
            state = set_field(state, part.number, part.value)
    return state


def completed_state(state: bytes, known: bytes) -> bytes:
    """Return a state with what it leaves out taken from another state.

    A command of OJ's gateway may leave parts out, while a thermostat takes a
    command over as a whole. Nothing the state holds changes, down to what is
    not understood in it: only what is missing comes from the other state.

    Args:
    ----
        state: A state (field 9), such as the last command a thermostat took.
        known: A complete state built from what is known, see default_state().

    Returns:
    -------
        The encoded state.

    Raises:
    ------
        ValueError: One of the states is malformed.

    """
    held = Message.parse(state)
    for part in Message.parse(known).fields:
        if part.wire_type not in _SETTABLE:
            continue
        if part.number not in held:
            state = set_field(state, part.number, part.value)
            continue
        content = held.data(part.number)
        if (
            part.number not in _STATE_PARTS
            or part.wire_type != LENGTH_DELIMITED
            # Not the part this library knows; the state keeps its own.
            or content is None
            or held.count(part.number) > 1
        ):
            continue
        values = Message.parse(content)
        completed = content
        for value in Message.parse(cast("bytes", part.value)).fields:
            if value.wire_type in _SETTABLE and value.number not in values:
                completed = set_field(completed, value.number, value.value)
        if completed != content:
            state = set_field(state, part.number, completed)
    return state


def command(sequence: int, state: bytes) -> bytes:
    """Build the message that makes the thermostat take over a state.

    Args:
    ----
        sequence: The sequence number, which the thermostat acknowledges.
        state: The complete state (field 9) to take over, see changed_state().

    Returns:
    -------
        The encoded message.

    """
    return (
        encode_field(FIELD_SEQUENCE, sequence)
        + encode_field(FIELD_WANTS_ANSWER, 1)
        + encode_field(FIELD_STATE, state)
    )


def decode_schedule(schedule: bytes) -> dict[str, Any]:
    """Translate a schedule to the Schedule field of the cloud API.

    Args:
    ----
        schedule: The schedule (field 8) of a thermostat.

    Returns:
    -------
        The schedule as the cloud API has it: under Days every day, Monday
        (WeekDayGrpNo 1) first, each with its six places under Events.
        ScheduleType is the place of the event in the day, Clock its time as
        HH:MM:SS, Temperature its temperature in 1/100 °C, Active whether it
        is switched on, and EventIsOnNextDay whether it is after midnight.

    Raises:
    ------
        ValueError: The schedule is malformed, or does not have seven days
            of six events each.

    """
    days = read_days(week(schedule), next_day=True)
    return {
        "Days": [
            {
                "WeekDayGrpNo": number,
                "Events": [
                    {
                        "ScheduleType": place,
                        "Clock": show_clock(slot.seconds),
                        "Temperature": slot.temperature,
                        "Active": slot.active,
                        "EventIsOnNextDay": slot.next_day,
                    }
                    for place, slot in enumerate(days[number])
                ],
            }
            for number in sorted(days)
        ]
    }


def decode_schedule_fields(message: Message) -> dict[str, Any]:
    """Translate the schedule of a message to the Schedule field of the cloud API.

    A schedule that is not understood is left out rather than refused: the
    gateway passes it back to the thermostat as it is, and the rest of the
    message still counts.

    Returns
    -------
        The Schedule field, see decode_schedule(); empty if the message has
        no schedule, or one that is not understood.

    """
    schedule = message.data(FIELD_SCHEDULE)
    if schedule is None:
        return {}
    try:
        return {"Schedule": decode_schedule(schedule)}
    except ValueError:
        return {}


def check_schedule(
    schedule: Mapping[str, Any],
    minimum: int | None = None,
    maximum: int | None = None,
) -> dict[int, list[Slot]]:
    """Check a schedule in the form of the cloud API, and read its places.

    The schedule has seven days, each once, numbered 1 for Monday to 7 for
    Sunday; 0 counts as Sunday too. A day has six events, its places, in the
    order of the places. An event has Clock (HH:MM:SS), Temperature (in
    1/100 °C), Active and, if it is after midnight, EventIsOnNextDay. That is
    what decode_schedule() returns, and the Schedule of the cloud API.

    The first event of a day is active and on that day. The active events
    are on quarters of an hour, in the order of their times, and within the
    limits of the thermostat. These are the rules of the vendor's apps, as
    far as they do not depend on the place: the apps also give every place a
    window of times, which is not checked here. What a place that is
    switched off holds is not checked, as the thermostat keeps any value
    there.

    Args:
    ----
        schedule: The schedule.
        minimum: The lowest temperature the thermostat allows, if known.
        maximum: The highest temperature the thermostat allows, if known.

    Returns:
    -------
        The six places of every day, by its number.

    Raises:
    ------
        ValueError: The schedule is not in the form of the cloud API, or does
            not fit the rules.

    """
    days = _requested_days(schedule)
    for number, slots in days.items():
        name = _DAY_NAMES[number]
        if not slots[0].active or slots[0].next_day:
            msg = f"{name}: the first event of a day must be active, on that day."
            raise ValueError(msg)
        previous = -1
        for slot in slots:
            if not slot.active:
                continue
            at = f"{name} {show_hours(slot.seconds)}"
            if slot.seconds % SCHEDULE_STEP:
                msg = f"{at}: times must be on a quarter of an hour."
                raise ValueError(msg)
            position = slot.seconds + DAY * slot.next_day
            if position <= previous:
                msg = f"{at}: the active events of a day must be in order."
                raise ValueError(msg)
            previous = position
            try:
                check_temperature(slot.temperature, minimum, maximum)
            except ValueError as error:
                msg = f"{at}: {error}"
                raise ValueError(msg) from error
    return days


def changed_schedule(
    schedule: bytes,
    days: Mapping[int, Sequence[Slot]],
    moment: datetime | None = None,
) -> bytes:
    """Return a schedule with the places of every day replaced.

    Every place gets what is asked for it, as OJ's gateway sends the whole
    week. Only the fields that change are written: every other byte stays as
    the thermostat sent it, down to what is not understood, such as 8.3. The
    schedule gets a new time if anything changed.

    Args:
    ----
        schedule: The schedule (field 8) the thermostat sent last.
        days: The six places of every day, by its number, see
            check_schedule().
        moment: The time of the change as a timezone-aware moment; now when
            omitted.

    Returns:
    -------
        The encoded schedule; the same bytes if nothing changes.

    Raises:
    ------
        ValueError: The schedule is not understood, see decode_schedule(), or
            a day does not have six places.

    """

    def change(number: int, day: bytes, _current: list[Slot]) -> bytes:
        wanted = days[number]
        events = contents(Message.parse(day), DAY_EVENT)
        if len(wanted) != len(events):
            msg = f"A day needs {len(events)} places, not {len(wanted)}"
            raise ValueError(msg)
        return set_repeated(
            day,
            DAY_EVENT,
            [
                changed_event(
                    event,
                    active=slot.active,
                    at=(slot.seconds, slot.temperature),
                    next_day=slot.next_day,
                )
                for event, slot in zip(events, wanted, strict=True)
            ],
        )

    return changed_days(schedule, change, device_time(moment), next_day=True)


def schedule_command(sequence: int, schedule: bytes) -> bytes:
    """Build the message that makes the thermostat take over a schedule.

    It has the shape of the command of OJ's gateway: the sequence number,
    4 = 1, and the schedule. It holds no state, so the mode and the setpoints
    stay as they are.

    Args:
    ----
        sequence: The sequence number, which the thermostat acknowledges.
        schedule: The complete schedule (field 8), see changed_schedule().

    Returns:
    -------
        The encoded message.

    """
    return (
        encode_field(FIELD_SEQUENCE, sequence)
        + encode_field(FIELD_WANTS_ANSWER, 1)
        + encode_field(FIELD_SCHEDULE, schedule)
    )


def describe(message: Message) -> str:
    """Summarise a message for debug logs.

    A login is named but not shown, and neither is the name of the thermostat.
    """
    if FIELD_LOGIN in message:
        return "login"
    parts = [
        f"seq={message.varint(FIELD_SEQUENCE)}",
        "fields=" + ",".join(str(number) for number in sorted(message.numbers)),
    ]
    acknowledged = message.varint(FIELD_ACKNOWLEDGED)
    if acknowledged is not None:
        parts.append(f"answer={acknowledged}")
    try:
        fields = decode_telemetry(message) | decode_state(message)
        unknown = [
            *_uninterpreted(message, FIELD_TELEMETRY, _TELEMETRY_SHOWN),
            *_uninterpreted(message, FIELD_STATE, _STATE_SHOWN),
            *_numbers_of(message, FIELD_DEVICE_INFO, _INFO_CANDIDATES),
            *_numbers_of(message, FIELD_SERVER_TIME, _CLOCK_CANDIDATES),
        ]
    except ValueError:
        return " ".join([*parts, "undecodable"])
    mode = fields.get("RegulationMode")
    if mode is not None:
        parts.append(f"mode={mode} ({_MODE_NAMES.get(mode, 'unknown')})")
    parts += [
        f"{label}={_shown(name, fields[name])}"
        for name, label in _LABELS.items()
        if name in fields
    ]
    return " ".join(parts + unknown)


def _requested_days(schedule: Mapping[str, Any]) -> dict[int, list[Slot]]:
    """Read the places of a schedule in the form of the cloud API.

    Raises
    ------
        ValueError: The schedule is not in that form.

    """
    days = schedule.get("Days") if isinstance(schedule, Mapping) else None
    by_number: dict[int, Mapping[str, Any]] = {}
    count = 0
    if isinstance(days, Sequence) and not isinstance(days, str):
        count = len(days)
        for day in days:
            number = _day_number(day)
            if number is not None:
                by_number.setdefault(number, day)
    if count != 7 or sorted(by_number) != list(range(1, 8)):
        msg = (
            "A schedule needs seven days, each once, numbered 1 for Monday to "
            "7 for Sunday."
        )
        raise ValueError(msg)
    read = {}
    for number, day in sorted(by_number.items()):
        name = _DAY_NAMES[number]
        events = day.get("Events")
        if (
            not isinstance(events, Sequence)
            or isinstance(events, str)
            or len(events) != SCHEDULE_SLOTS
        ):
            msg = f"{name}: a day needs {SCHEDULE_SLOTS} events, active or not."
            raise ValueError(msg)
        slots = []
        for place, event in enumerate(events, start=1):
            slot = _requested_slot(event)
            if slot is None:
                msg = f"{name}: event {place} is not understood."
                raise ValueError(msg)
            slots.append(slot)
        read[number] = slots
    return read


def _day_number(day: Any) -> int | None:
    """Return the number of a day of the cloud API, 0 for Sunday counting as 7."""
    if not isinstance(day, Mapping):
        return None
    number = day.get("WeekDayGrpNo")
    if not isinstance(number, int) or isinstance(number, bool):
        return None
    return 7 if number == 0 else number


def _requested_slot(event: Any) -> Slot | None:
    """Read an event of the cloud API; None if it is not understood."""
    if not isinstance(event, Mapping):
        return None
    clock = event.get("Clock")
    temperature = event.get("Temperature")
    active = event.get("Active")
    next_day = event.get("EventIsOnNextDay", False)
    if not isinstance(temperature, int) or isinstance(temperature, bool):
        return None
    if (
        not isinstance(clock, str)
        or temperature < 0
        or not isinstance(active, bool)
        or not isinstance(next_day, bool)
    ):
        return None
    try:
        moment = time.fromisoformat(clock)
    except ValueError:
        return None
    if moment.microsecond or moment.tzinfo is not None:
        return None
    seconds = moment.hour * 3600 + moment.minute * 60 + moment.second
    return Slot(seconds, temperature, active, next_day)


def _server_time(moment: datetime | None) -> bytes:
    """Encode the field that tells the thermostat the time."""
    return encode_field(
        FIELD_SERVER_TIME, encode_field(_SERVER_TIME, device_time(moment))
    )


def _text(data: bytes | None) -> str | None:
    """Return the text of a field, if it is printable ASCII and not empty."""
    if not data or not all(0x20 <= byte <= 0x7E for byte in data):
        return None
    return data.decode("ascii")


def _nested(fields: Message, number: int) -> Message:
    """Return a nested message, which is empty if the field is not there."""
    nested = fields.message(number)
    return _EMPTY if nested is None else nested


def _content(data: bytes, number: int) -> bytes:
    """Return the content of a nested message, empty if the field is not there."""
    return Message.parse(data).data(number) or b""


def _reported(fields: dict[str, Any]) -> dict[str, Any]:
    """Leave out what a message does not report."""
    return {name: value for name, value in fields.items() if value is not None}


def _signed(value: int | None) -> int | None:
    """Read a number that may be negative, such as a time zone west of UTC.

    The wire format writes a negative number as its 64-bit two's complement.
    No thermostat west of UTC was looked at, so this is how the format works
    and not something that was seen.
    """
    if value is None or value < 1 << 63:
        return value
    return value - (1 << 64)


def _flag(fields: Message, number: int) -> bool | None:
    """Return whether a field is 1, or None if it is not there."""
    value = fields.varint(number)
    return None if value is None else value == 1


def _setpoint(fields: Message, number: int) -> int | None:
    """Return a setpoint in 1/100 °C, or None if it is not there."""
    value = fields.varint(number)
    return None if value is None else from_wire(value)


def _numbers(fields: Message) -> tuple[int, int, int]:
    """Return fields 1 to 3; one that is missing counts as 0, as in protobuf."""
    return (fields.varint(1) or 0, fields.varint(2) or 0, fields.varint(3) or 0)


def _day(fields: Message | None) -> date | None:
    """Return the day in {1 year, 2 month, 3 day}; None if it is not a date."""
    if fields is None:
        return None
    try:
        return date(*_numbers(fields))
    except (ValueError, OverflowError):
        return None


def _clock(fields: Message | None) -> time | None:
    """Return the time in {1 hour, 2 minute, 3 second}; None if it is not one."""
    if fields is None:
        return None
    try:
        return time(*_numbers(fields))
    except (ValueError, OverflowError):
        return None


def _with_numbers(data: bytes, *numbers: int) -> bytes:
    """Set fields 1, 2 and so on, and keep whatever else the message holds."""
    for number, value in enumerate(numbers, start=1):
        data = set_field(data, number, value)
    return data


def _with_day(data: bytes, day: date | None) -> bytes:
    """Set the day in {1 year, 2 month, 3 day}; None is a day that is not set."""
    if day is None:
        day = _UNSET_DAY
    return _with_numbers(data, day.year, day.month, day.day)


def _with_end(data: bytes, local: datetime | None) -> bytes:
    """Set the day and the time in {1 a day, 2 a time}; None is not set."""
    clock = (0, 0, 0) if local is None else (local.hour, local.minute, local.second)
    data = set_field(data, _END_DAY, _with_day(_content(data, _END_DAY), local))
    return set_field(
        data, _END_CLOCK, _with_numbers(_content(data, _END_CLOCK), *clock)
    )


def _shown(name: str, value: Any) -> str:
    """Show a decoded value; a temperature in °C."""
    if name in _TEMPERATURES:
        return f"{value / 100:.2f}C"
    if isinstance(value, bool):
        return str(int(value))
    return str(value)


def _numbers_of(message: Message, number: int, candidates: frozenset[int]) -> list[str]:
    """Show some fields of a nested message, only those that hold a number."""
    nested = _nested(message, number)
    return [
        f"{number}.{field}={value}"
        for field in sorted(candidates)
        if (value := nested.varint(field)) is not None
    ]


def _uninterpreted(
    message: Message, number: int, interpreted: frozenset[int]
) -> list[str]:
    """Show the fields of a nested message that are not interpreted."""
    parts = []
    shown = set(interpreted)
    nested = _nested(message, number)
    for field in sorted(nested.fields, key=lambda field: field.number):
        if field.number not in shown:
            shown.add(field.number)
            parts.append(f"{number}.{field.number}={brief(field.value)}")
    return parts
