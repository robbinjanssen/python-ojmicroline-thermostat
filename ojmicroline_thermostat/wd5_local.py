"""Implementation of OJMicrolineAPI for WD5-series thermostats on a local gateway."""

from __future__ import annotations

from typing import Any

from .const import (
    REGULATION_BOOST,
    REGULATION_COMFORT,
    REGULATION_ECO,
    REGULATION_FROST_PROTECTION,
    REGULATION_MANUAL,
    REGULATION_SCHEDULE,
)
from .exceptions import OJMicrolineError
from .gateway import WD5Gateway
from .gateway.wd5 import local_in
from .local import VOLATILE_FIELDS, LocalAPI
from .models import Thermostat
from .wd5 import WD5API

# The regulation modes the gateway can set by itself. The vacation is set
# through the cloud API. Frost protection keeps the setpoint the thermostat
# has for it, as a wall controller does; seen on an OWD5 on 17 November.
LOCAL_MODES = (
    REGULATION_SCHEDULE,
    REGULATION_COMFORT,
    REGULATION_MANUAL,
    REGULATION_BOOST,
    REGULATION_ECO,
    REGULATION_FROST_PROTECTION,
)
# A boost lasts an hour, as it does when the cloud API starts one.
BOOST_DURATION = 60
# What summer time adds to the time zone of a thermostat, in seconds.
SUMMER_TIME = 3600
# How far the clock in the login of a thermostat may be from its time zone,
# with or without summer time, to tell which of the two it keeps, in seconds.
CLOCK_TOLERANCE = 120
_SECONDS_PER_DAY = 86400


def thermostat_time_zone(known: dict[str, Any]) -> int | None:
    """Return the offset to UTC of the clock a WD5 thermostat keeps.

    The thermostat reads the end of a comfort hold or a boost in its own
    clock. The cloud API and the thermostat tell its time zone (TimeZone),
    and the cloud API tells in a field of its own whether summer time is on
    (DaylightSavingActive). Whether the time zone then includes summer time
    is not known, so the clock of the thermostat decides: the gateway reports
    how far it is from UTC at the login (ClockOffset). A clock that is
    neither the time zone nor the time zone with summer time, such as one
    that was not set yet, does not count; then the time zone is taken to be
    the standard time.

    Args:
    ----
        known: What is known of the thermostat: the cloud's JSON with what
            the thermostat reported laid over it.

    Returns:
    -------
        The offset in seconds, or None if the time zone is not known.

    """
    zone = known.get("TimeZone")
    if not isinstance(zone, int) or isinstance(zone, bool):
        return None
    summer = zone + SUMMER_TIME
    clock = known.get("ClockOffset")
    if isinstance(clock, int) and not isinstance(clock, bool):
        for candidate in (zone, summer):
            # The login holds the clock without its day.
            apart = (clock - candidate) % _SECONDS_PER_DAY
            if min(apart, _SECONDS_PER_DAY - apart) <= CLOCK_TOLERANCE:
                return candidate
    return summer if known.get("DaylightSavingActive") is True else zone


class WD5LocalAPI(LocalAPI[WD5API, WD5Gateway]):
    """Controls WD5-series thermostats through a local gateway.

    A thermostat that connects to the gateway reports to this API directly and
    takes its commands from it. The cloud API still supplies what a thermostat
    does not report itself, such as its temperature limits and its group, and
    it serves the thermostats of the account that never connected to the
    gateway.

    The last answer of the cloud API is kept as a snapshot, so the thermostats
    on the gateway keep working when the cloud cannot be reached. Pass the
    stored snapshot in, and store the one on_snapshot is called with.

    A mode goes through the cloud API while the gateway relays the
    thermostat, because the cloud keeps the mode of a group and does not take
    over what the thermostat reports: a mode the gateway set alone would not
    show in the vendor's app. That sets the mode for every thermostat in the
    group, as the app does.

    The modes in LOCAL_MODES go straight to a thermostat that the cloud does
    not reach, in local mode or while OJ's gateway is unreachable, and to that
    thermostat only. They do as well when the cloud API cannot be reached.
    Other modes go through the cloud API only.
    """

    local_modes = LOCAL_MODES
    cloud_first = True
    measured_fields = frozenset({"FloorTemperature", "RoomTemperature"})
    volatile_fields = VOLATILE_FIELDS | measured_fields

    def _parse(self, data: dict[str, Any]) -> Thermostat:
        return Thermostat.from_wd5_json(data)

    def _load(self, serial: str) -> int | None:
        # Only the thermostat tells its load, in the device info it uploads
        # after it logged in; the cloud API does not have it.
        load = self._live.get(serial, {}).get("LoadWatts")
        return load if isinstance(load, int) else None

    async def _set_on_gateway(
        self,
        resource: Thermostat,
        regulation_mode: int,
        temperature: int | None,
        duration: int,
    ) -> None:
        serial = resource.serial_number
        known = {**self._snapshot.get(serial, {}), **self._live.get(serial, {})}
        minutes = {REGULATION_COMFORT: duration, REGULATION_BOOST: BOOST_DURATION}.get(
            regulation_mode
        )
        end = None
        if minutes is not None:
            time_zone = thermostat_time_zone(known)
            if time_zone is None:
                msg = "The time zone of the thermostat is not known."
                raise OJMicrolineError(msg)
            try:
                end = local_in(minutes, time_zone)
            except ValueError as error:
                msg = f"The thermostat reports an impossible time zone: {error}"
                raise OJMicrolineError(msg) from error
        await self._gateway.set_mode(
            serial, regulation_mode, temperature, end=end, known=known
        )
