"""The weekly schedule (field 8), as the WG4 and the WD5 series both send it.

Both series write the schedule in the same layout: 8.1 the time of the
change, in seconds since 2000-01-01 UTC, and 8.2 the week, which has a day in
every field 1. A day is 1 its number (1 Monday to 7 Sunday) and 2 an event,
once per place. An event is 1 the clock (1 hour, 2 minute, 3 second), 2 the
temperature in 1/100 °C and 3 whether it is active. A WD5 event also has 4,
whether it is on the next day; a WG4 day has no event on the next day. The
thermostats that were looked at have six places a day, which keep their
values when they are switched off.

What the series do with a schedule differs: how they report it, and which
part of it a command holds. That is in the module of each series.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, NamedTuple

from .protobuf import LENGTH_DELIMITED, Message, set_field, set_repeated

if TYPE_CHECKING:
    from collections.abc import Callable

# The schedule, its week, a day of the week, and an event of a day.
SCHEDULE_TIME = 1
SCHEDULE_WEEK = 2
WEEK_DAY = 1
DAY_NUMBER = 1
DAY_EVENT = 2
EVENT_CLOCK = 1
EVENT_TEMPERATURE = 2
EVENT_ACTIVE = 3
# Only in the WD5 series.
EVENT_NEXT_DAY = 4
# The fields of a clock: hour, minute and second.
CLOCK_FIELDS = (1, 2, 3)

# The events a day of the schedule has, active or not.
SCHEDULE_SLOTS = 6
# The times of the events, in seconds since midnight, are quarters of an hour.
SCHEDULE_STEP = 900
DAY = 86400


class Slot(NamedTuple):
    """An event of a day of the schedule, at its place in the day."""

    seconds: int
    temperature: int
    active: bool
    next_day: bool = False


def week(schedule: bytes) -> bytes:
    """Return the week of a schedule.

    Raises
    ------
        ValueError: The schedule is malformed or has no week.

    """
    days = Message.parse(schedule).data(SCHEDULE_WEEK)
    if days is None:
        msg = "The schedule has no week"
        raise ValueError(msg)
    return days


def contents(message: Message, number: int) -> list[bytes]:
    """Return the content of every occurrence of a field that holds a message.

    Raises
    ------
        ValueError: An occurrence does not hold a message.

    """
    found = []
    for field in message.fields:
        if field.number != number:
            continue
        if field.wire_type != LENGTH_DELIMITED or not isinstance(field.value, bytes):
            msg = f"Field {number} of the schedule does not hold a message"
            raise ValueError(msg)
        found.append(field.value)
    return found


def read_days(days: bytes, *, next_day: bool = False) -> dict[int, list[Slot]]:
    """Read the days of a week by their number, 1 for Monday to 7 for Sunday.

    Args:
    ----
        days: The week of a schedule, see week().
        next_day: Whether an event tells that it is on the next day (field
            4), as it does in the WD5 series. Without it, field 4 is not read.

    Returns:
    -------
        The six places of every day.

    Raises:
    ------
        ValueError: The week is malformed, or does not have seven days of six
            events each.

    """
    read: dict[int, list[Slot]] = {}
    for day in contents(Message.parse(days), WEEK_DAY):
        fields = Message.parse(day)
        number = fields.varint(DAY_NUMBER)
        if number is None or not 1 <= number <= 7 or number in read:
            msg = f"The schedule has a day numbered {number}"
            raise ValueError(msg)
        slots = [
            read_slot(event, next_day=next_day) for event in contents(fields, DAY_EVENT)
        ]
        if len(slots) != SCHEDULE_SLOTS:
            msg = f"A day of the schedule has {len(slots)} events"
            raise ValueError(msg)
        read[number] = slots
    if len(read) != 7:
        msg = f"The schedule has {len(read)} days"
        raise ValueError(msg)
    return read


def read_slot(event: bytes, *, next_day: bool = False) -> Slot:
    """Read an event of a day.

    The thermostat writes every field, also one that is 0; a field that is
    left out counts as 0 all the same, as protobuf has it.

    Raises
    ------
        ValueError: The event is malformed.

    """
    fields = Message.parse(event)
    clock_data = fields.data(EVENT_CLOCK)
    if clock_data is None:
        msg = "An event of the schedule has no time"
        raise ValueError(msg)
    clock = Message.parse(clock_data)
    hour, minute, second = (clock.varint(number) or 0 for number in CLOCK_FIELDS)
    temperature = fields.varint(EVENT_TEMPERATURE) or 0
    active = fields.varint(EVENT_ACTIVE) or 0
    later = (fields.varint(EVENT_NEXT_DAY) or 0) if next_day else 0
    if hour >= 24 or minute >= 60 or second >= 60 or active > 1 or later > 1:
        msg = "An event of the schedule is not understood"
        raise ValueError(msg)
    return Slot(
        hour * 3600 + minute * 60 + second, temperature, bool(active), bool(later)
    )


def changed_days(
    schedule: bytes,
    change: Callable[[int, bytes, list[Slot]], bytes],
    changed_at: int,
    *,
    next_day: bool = False,
) -> bytes:
    """Return a schedule with some of its days changed.

    Only the days that change are written: every other byte stays as the
    thermostat sent it. The schedule gets a new time if anything changed.

    Args:
    ----
        schedule: The schedule (field 8) the thermostat sent last.
        change: Returns a day as it has to be, given its number, its encoded
            form and its places, see read_days().
        changed_at: The time of the change, in seconds since 2000-01-01 UTC.
        next_day: Whether the events tell that they are on the next day, see
            read_days().

    Returns:
    -------
        The encoded schedule; the same bytes if nothing changes.

    Raises:
    ------
        ValueError: The schedule is not understood, see read_days().

    """
    days = week(schedule)
    current = read_days(days, next_day=next_day)
    new_days = []
    for day in contents(Message.parse(days), WEEK_DAY):
        number = Message.parse(day).varint(DAY_NUMBER)
        # read_days() made sure every day has a number.
        new_days.append(day if number is None else change(number, day, current[number]))
    new_week = set_repeated(days, WEEK_DAY, new_days)
    if new_week == days:
        return schedule
    changed = set_field(schedule, SCHEDULE_WEEK, new_week)
    return set_field(changed, SCHEDULE_TIME, changed_at)


def changed_event(
    event: bytes,
    *,
    active: bool,
    at: tuple[int, int] | None = None,
    next_day: bool | None = None,
) -> bytes:
    """Return an event switched on or off, and at another time and temperature.

    Only a field that changes is written.

    Args:
    ----
        event: The encoded event.
        active: Whether the event is switched on.
        at: The new time in seconds since midnight and the new temperature in
            1/100 °C; None keeps both.
        next_day: Whether the event is on the next day (WD5 only); None keeps
            what the event has.

    Returns:
    -------
        The encoded event.

    """
    fields = Message.parse(event)
    if at is not None:
        seconds, temperature = at
        clock = fields.data(EVENT_CLOCK) or b""
        current = Message.parse(clock)
        new_clock = clock
        values = (seconds // 3600, seconds % 3600 // 60, seconds % 60)
        for number, value in zip(CLOCK_FIELDS, values, strict=True):
            if (current.varint(number) or 0) != value:
                new_clock = set_field(new_clock, number, value)
        if new_clock != clock:
            event = set_field(event, EVENT_CLOCK, new_clock)
        if (fields.varint(EVENT_TEMPERATURE) or 0) != temperature:
            event = set_field(event, EVENT_TEMPERATURE, temperature)
    if bool(fields.varint(EVENT_ACTIVE)) != active:
        event = set_field(event, EVENT_ACTIVE, int(active))
    if next_day is not None and bool(fields.varint(EVENT_NEXT_DAY)) != next_day:
        event = set_field(event, EVENT_NEXT_DAY, int(next_day))
    return event


def check_temperature(
    temperature: int, minimum: int | None, maximum: int | None
) -> None:
    """Check the temperature of an event against the limits that are known.

    Raises
    ------
        ValueError: The temperature is outside the limits, or 0 °C or below.

    """
    if minimum is not None and maximum is not None:
        limits = f"between {minimum / 100:g} and {maximum / 100:g} °C"
        fits = minimum <= temperature <= maximum
    elif minimum is not None:
        limits = f"at least {minimum / 100:g} °C"
        fits = temperature >= minimum
    elif temperature <= 0:
        limits = "above 0 °C"
        fits = False
    elif maximum is not None:
        limits = f"at most {maximum / 100:g} °C"
        fits = temperature <= maximum
    else:
        return
    if not fits:
        msg = f"{temperature / 100:g} °C: temperatures must be {limits}."
        raise ValueError(msg)


def show_clock(seconds: int) -> str:
    """Show a time of the schedule as HH:MM:SS."""
    return f"{seconds // 3600:02d}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"


def show_hours(seconds: int) -> str:
    """Show a time of the schedule as HH:MM, for a message to a user."""
    return f"{seconds // 3600:02d}:{seconds % 3600 // 60:02d}"
