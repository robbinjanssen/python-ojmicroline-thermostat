# ruff: noqa: PLR0913
# pylint: disable=too-many-arguments
"""Implementation of OJMicrolineAPI for WD5-series thermostats."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from aiohttp import hdrs

from .const import (
    COMFORT_DURATION,
    REGULATION_BOOST,
    REGULATION_COMFORT,
    REGULATION_MANUAL,
    REGULATION_SCHEDULE,
    WD5_DATETIME_FORMAT,
)
from .exceptions import OJMicrolineError, OJMicrolineResultsError
from .models import Thermostat
from .ojmicroline import SessionOJMicrolineAPI

_LOGGER = logging.getLogger(__name__)


@dataclass
class WD5API(SessionOJMicrolineAPI):
    """Controls OJ Microline WD5-series thermostats (OWD5, MWD5, etc.)."""

    def __init__(  # noqa: PLR0917 - public API, keep positional arguments
        self,
        api_key: str,
        customer_id: int,
        username: str,
        password: str,
        client_sw_version: int = 1060,
        host: str = "ocd5.azurewebsites.net",
    ) -> None:
        """Create a new instance of the API object.

        Args:
        ----
            api_key: The API key to use in requests.
            customer_id: The customer ID to use in requests.
            username: The username to log in with.
            password: The password for the username.
            client_sw_version: The client software version.
            host: The host name used for API requests.

        """
        self.api_key = api_key
        self.customer_id = customer_id
        self.username = username
        self.password = password
        self.client_sw_version = client_sw_version
        self.host = host

    login_path: str = "api/UserProfile/SignIn"

    def login_body(self) -> dict[str, Any]:  # noqa: D102
        return {
            "APIKEY": self.api_key,
            "UserName": self.username,
            "Password": self.password,
            "ClientSWVersion": self.client_sw_version,
            "CustomerId": self.customer_id,
        }

    get_thermostats_path: str = "api/Group/GroupContents"

    def get_thermostats_params(self) -> dict[str, Any]:  # noqa: D102
        return {"APIKEY": self.api_key}

    def parse_thermostats_response(self, data: Any) -> list[Thermostat]:  # noqa: D102
        return [Thermostat.from_wd5_json(item) for item in self.thermostat_items(data)]

    def thermostat_items(self, data: Any) -> list[dict[str, Any]]:  # noqa: D102
        if data["ErrorCode"] == 1:
            # The answer stays out of the error, which ends up in logs.
            msg = "Unable to get thermostats via API."
            raise OJMicrolineResultsError(msg)
        # Only numbers: the answer itself tells about the owner.
        _LOGGER.debug(
            "The API answered with error code %s and thermostats per group: %s",
            data["ErrorCode"],
            [len(group["Thermostats"]) for group in data["GroupContents"]],
        )
        return [
            item
            for group in data["GroupContents"]
            for item in group["Thermostats"]
            if len(item)
        ]

    get_energy_usage_path: str = "api/EnergyUsage/GetEnergyUsage"

    def parse_energy_usage_response(self, data: Any) -> list[float]:  # noqa: D102
        if data["ErrorCode"] == 1:
            msg = "Unable to get energy usage via API."
            raise OJMicrolineResultsError(msg)

        return [d["EnergyKWattHour"] for d in data["EnergyUsage"][0]["Usage"]]

    update_regulation_mode_path: str = "api/Group/UpdateGroup"

    def update_regulation_mode_params(  # noqa: D102
        self,
        thermostat: Thermostat,  # noqa: ARG002
    ) -> dict[str, Any]:
        return {}

    def update_regulation_mode_body(  # noqa: D102
        self,
        thermostat: Thermostat,
        regulation_mode: int,
        temperature: int | None,
        duration: int,
    ) -> dict[str, Any]:
        mode = _mode_fields(thermostat, regulation_mode, temperature, duration)

        return {
            "APIKEY": self.api_key,
            "SetGroup": {
                "ExcludeVacationData": False,
                "GroupId": thermostat.zone_id,
                "GroupName": thermostat.zone_name,
                **mode,
                "LastPrimaryModeIsAuto": (
                    thermostat.regulation_mode == REGULATION_SCHEDULE
                ),
                "Schedule": thermostat.schedule,
                "VacationEnabled": thermostat.vacation_mode,
                "VacationBeginDay": _fmt_received(thermostat.vacation_begin_time),
                "VacationEndDay": _fmt_received(thermostat.vacation_end_time),
                "VacationTemperature": thermostat.vacation_temperature,
            },
        }

    def parse_update_regulation_mode_response(self, data: Any) -> bool:  # noqa: D102
        # "== 0" would seem more appropriate here, but as of this writing I
        # don't have a WD5-series thermostat to test with so I am preserving
        # the exact semantics of older code.
        return bool(data["ErrorCode"] != 1)

    update_thermostat_path: str = "api/Thermostat/UpdateThermostat"

    def update_thermostat_body(
        self,
        thermostat: Thermostat,
        regulation_mode: int,
        temperature: int | None,
        duration: int,
    ) -> dict[str, Any]:
        """Compute the body that changes one thermostat, not its group.

        The apps send this when a single thermostat of a group is changed:
        the same fields as for a group, without the schedule.
        """
        return {
            "APIKEY": self.api_key,
            "ThermostatID": thermostat.serial_number,
            "SetThermostat": {
                "SerialNumber": thermostat.serial_number,
                "ThermostatName": thermostat.name,
                **_mode_fields(thermostat, regulation_mode, temperature, duration),
                "VacationEnabled": thermostat.vacation_mode,
                "VacationBeginDay": _fmt_received(thermostat.vacation_begin_time),
                "VacationEndDay": _fmt_received(thermostat.vacation_end_time),
            },
        }

    async def set_thermostat_regulation_mode(
        self,
        thermostat: Thermostat,
        regulation_mode: int,
        temperature: int | None = None,
        duration: int = COMFORT_DURATION,
    ) -> bool:
        """Set the regulation mode of one thermostat, leaving its group alone.

        Unlike `set_regulation_mode()`, which changes every thermostat of the
        group, this changes only the given thermostat.

        The cloud keeps a mode per group, so the next change of the group
        (`set_regulation_mode()`, or the app) sets this thermostat again. The
        request also sends the name and vacation of the thermostat, so pass
        one that was just read.

        Args:
        ----
            thermostat: The thermostat to change.
            regulation_mode: The mode to set the thermostat to.
            temperature: The temperature to set or None.
            duration: The duration in minutes of the comfort mode.

        Returns:
        -------
            True if it succeeded.

        Raises:
        ------
            OJMicrolineError: The API refused the update.

        """
        data = await self.request(
            self.update_thermostat_path,
            method=hdrs.METH_POST,
            params={"sessionid": self._session_id},
            body=self.update_thermostat_body(
                thermostat, regulation_mode, temperature, duration
            ),
        )
        if data["ErrorCode"] == 1:
            msg = "Unable to set preset mode of the thermostat."
            raise OJMicrolineError(msg)
        return True

    flash_thermostat_path: str = "api/Thermostat/FlashThermostat"

    async def flash_thermostat(self, thermostat: Thermostat, seconds: int = 10) -> bool:
        """Make a thermostat flash, so it can be told apart from the others.

        The apps send this from the information screen of a thermostat, with
        ten seconds.

        Args:
        ----
            thermostat: The thermostat that has to flash.
            seconds: How long it flashes.

        Returns:
        -------
            True if it succeeded.

        Raises:
        ------
            OJMicrolineError: The API refused the request.

        """
        data = await self.request(
            self.flash_thermostat_path,
            method=hdrs.METH_POST,
            params={"sessionid": self._session_id},
            body={
                "APIKEY": self.api_key,
                "CustomerId": self.customer_id,
                "ThermostatID": thermostat.serial_number,
                "SecondFlash": seconds,
            },
        )
        if data["ErrorCode"] == 1:
            msg = "Unable to make the thermostat flash."
            raise OJMicrolineError(msg)
        return True


def _mode_fields(
    thermostat: Thermostat,
    regulation_mode: int,
    temperature: int | None,
    duration: int,
) -> dict[str, Any]:
    """Return the fields of a group or thermostat that a mode change sets."""
    if regulation_mode == REGULATION_COMFORT:
        comfort_end_time = _fmt(
            (datetime.now(tz=UTC) + timedelta(minutes=duration)).astimezone()
        )
        comfort_temperature = temperature or thermostat.comfort_temperature
    else:
        comfort_end_time = _fmt_received(thermostat.comfort_end_time)
        comfort_temperature = thermostat.comfort_temperature

    if regulation_mode == REGULATION_BOOST:
        boost_end_time = _fmt((datetime.now(tz=UTC) + timedelta(hours=1)).astimezone())
    else:
        boost_end_time = _fmt_received(thermostat.boost_end_time)

    if regulation_mode == REGULATION_MANUAL:
        manual_temperature = temperature or thermostat.manual_temperature
    else:
        manual_temperature = thermostat.manual_temperature

    return {
        "BoostEndTime": boost_end_time,
        "ComfortEndTime": comfort_end_time,
        "ComfortSetpoint": comfort_temperature,
        "ManualModeSetpoint": manual_temperature,
        "RegulationMode": regulation_mode,
    }


def _fmt(d: datetime | None) -> Any:
    return None if d is None else d.strftime(WD5_DATETIME_FORMAT)


def _fmt_received(d: datetime | None) -> Any:
    """Format a date of a `Thermostat` as the API sent it.

    `parse_wd5_date()` moves the wall clock time of the API by the size of the
    UTC offset, so formatting the parsed value as it is would send another time
    back, and for a vacation at midnight another day.
    """
    if d is None:
        return None
    offset = d.utcoffset()
    return _fmt(d if offset is None else d + abs(offset))
