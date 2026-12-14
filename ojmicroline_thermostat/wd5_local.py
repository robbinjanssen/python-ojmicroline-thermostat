"""Implementation of OJMicrolineAPI for WD5-series thermostats on a local gateway."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .const import (
    REGULATION_BOOST,
    REGULATION_COMFORT,
    REGULATION_ECO,
    REGULATION_FROST_PROTECTION,
    REGULATION_MANUAL,
    REGULATION_SCHEDULE,
)
from .exceptions import OJMicrolineError, OJMicrolineScheduleError
from .gateway import WD5Gateway
from .gateway.wd5 import check_schedule, local_in
from .local import VOLATILE_FIELDS, LocalAPI
from .models import Thermostat
from .wd5 import WD5API

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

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

    The schedule follows the same rule, see set_schedule(). A thermostat on
    the gateway reports the schedule it holds, which Thermostat.schedule
    has in place of the copy of the cloud.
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
            # The thermostat counts in its own time zone, which the cloud API
            # tells for every thermostat, and the thermostat itself as well.
            time_zone = known.get("TimeZone")
            if not isinstance(time_zone, int):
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

    def can_set_schedule(self, serial: str) -> bool:
        """Tell whether set_schedule() can change a schedule right now.

        It can for a thermostat that is connected to the gateway, and for one
        that the cloud reaches, given a way to change it there.
        """
        return serial in self._gateway.connected or self.cloud_reaches(serial)

    def sets_schedule_on_gateway(self, serial: str) -> bool:
        """Tell whether set_schedule() sends a schedule to the gateway.

        That is a thermostat on the gateway that the cloud does not reach: in
        local mode, or while OJ's gateway is unreachable. A thermostat that
        the gateway relays gets its schedule through the cloud, as its mode,
        so the vendor's app shows it.
        """
        return self.on_gateway(serial) and not self._gateway.is_relayed(serial)

    async def set_schedule(
        self,
        resource: Thermostat,
        schedule: Mapping[str, Any],
        *,
        through_cloud: Callable[[], Awaitable[object]] | None = None,
    ) -> None:
        """Give a thermostat another weekly schedule.

        The schedule is in the form of the cloud API, as Thermostat.schedule
        has it: seven days of six events each, see check_schedule() in
        gateway.wd5. The thermostat takes over every event, as it does from
        the vendor's app.

        Where the schedule goes is decided as for a mode. A thermostat that
        the cloud does not reach gets it from the gateway, see
        WD5Gateway.set_schedule(): it is confirmed once the thermostat
        uploads it on a new connection, which takes up to a minute and a
        half, during which the thermostat connects anew. Any other thermostat
        gets it through the cloud, with through_cloud: that changes the
        schedule of its group, as the app does. When the cloud cannot be
        reached, or does not answer in time, the gateway sends the schedule
        to a relayed thermostat itself, to that thermostat only; the cloud
        does not learn of it then. A request the cloud refuses is an error.

        Args:
        ----
            resource: The Thermostat model.
            schedule: The schedule to give the thermostat.
            through_cloud: Changes the schedule in the cloud in the caller's
                own way, where this API decides to go through the cloud. This
                API has no way of its own: the cloud changes a schedule with
                the settings of a whole group.

        Raises:
        ------
            OJMicrolineScheduleError: The schedule does not fit the rules of
                the thermostat, or a temperature is outside its limits.
            OJMicrolineUnconfirmedError: The thermostat accepted the schedule
                from the gateway, but did not confirm that it kept it. It may
                have.
            OJMicrolineError: The thermostat is not connected to the gateway
                while only the gateway reaches it, no through_cloud was given
                where the schedule goes through the cloud, or the thermostat
                or the cloud did not take the schedule over.

        """
        try:
            check_schedule(schedule, resource.min_temperature, resource.max_temperature)
        except ValueError as error:
            raise OJMicrolineScheduleError(str(error)) from error
        serial = resource.serial_number

        async def on_gateway() -> None:
            await self._gateway.set_schedule(serial, schedule)

        if self.sets_schedule_on_gateway(serial):
            if serial not in self._gateway.connected:
                msg = (
                    "The schedule can only be changed while the thermostat is "
                    "connected to the gateway."
                )
                raise OJMicrolineError(msg)
            await on_gateway()
            return
        if through_cloud is None:
            msg = (
                "The schedule of this thermostat goes through the cloud; pass "
                "through_cloud to change it there."
            )
            raise OJMicrolineError(msg)
        cloud = through_cloud

        async def in_the_cloud() -> bool:
            await cloud()
            return True

        if serial not in self._gateway.connected:
            # Only the cloud can do this.
            await in_the_cloud()
            return
        await self._cloud_or_gateway(serial, in_the_cloud, on_gateway)
