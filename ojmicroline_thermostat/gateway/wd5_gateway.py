"""The gateway that WD5-series thermostats connect to.

A WD5 thermostat needs nothing that has to be recorded first: the gateway
answers its login with the time and asks for the full upload. A command is a
complete state, as OJ's gateway sends it. The thermostat itself only reports
the part of its state that matters in its mode, so the gateway keeps the last
command the thermostat accepted, with what the thermostat reported since laid
over it, as the base of the next one.

A schedule command is the complete week, built on the schedule the thermostat
uploaded last. As for the WG4 series, an acknowledgement does not tell that
the thermostat kept it, so the gateway reads it back from the next connection.

Adapted from patricknitsch/ioBroker.schlueter-thermostat (MIT), see the
LICENSE file in this package.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import date
from typing import TYPE_CHECKING, Any

from ojmicroline_thermostat.exceptions import (
    OJMicrolineConnectionError,
    OJMicrolineError,
)

from .protobuf import Message, encode_field, encode_frame
from .server import (
    WD5_R1099,
    DeviceGateway,
    GatewayEndpoint,
    GatewayMode,
    _Command,
    _Link,
)
from .wd5 import (
    FIELD_DEVICE_INFO,
    FIELD_SCHEDULE,
    FIELD_SEQUENCE,
    FIELD_STATE,
    NOT_SET,
    Vacation,
    answer,
    changed_schedule,
    changed_state,
    check_schedule,
    clock_offset,
    command,
    completed_state,
    decode_login,
    decode_schedule,
    decode_schedule_fields,
    decode_state,
    decode_telemetry,
    default_state,
    describe,
    is_answer,
    login_answer,
    merged_state,
    schedule_command,
    upload_request,
    wants_answer,
)

if TYPE_CHECKING:
    import ssl
    from collections.abc import Mapping
    from datetime import datetime

# How long a thermostat gets to upload its schedule again after it was made
# to connect anew. Seen on two OWD5 thermostats: they connected again 33 and
# 46 seconds after the gateway closed their connections, and the full upload
# follows the login right away.
READBACK_TIMEOUT = 90.0
# How long OJ's gateway gets to answer a message of a relayed thermostat
# before the thermostat is answered locally. Seen: an OWD5 thermostat whose
# messages went unanswered sent one every 30 seconds instead of every minute,
# and closed the connection after about 90 seconds. OJ's gateway answers
# within a fraction of a second.
UPSTREAM_ANSWER_TIMEOUT = 20.0


@dataclass(eq=False)
class _WD5Link(_Link):
    """The connection of a WD5 thermostat."""

    # Whether the thermostat uploaded what it holds.
    ready: bool = False
    # The state of the last command the thermostat accepted, of OJ's gateway
    # or this one, with what the thermostat reported since laid over it.
    template: bytes | None = None
    # Everything the thermostat reported so far.
    values: dict[str, Any] = field(default_factory=dict)
    # The schedule the thermostat holds, as it was sent last: by the
    # thermostat, OJ's gateway or this one.
    schedule: bytes | None = None


def _day(value: Any) -> date | None:
    """Read a day the way the cloud API and decode_state() write it."""
    if not isinstance(value, str) or value == NOT_SET:
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def _active(schedule: bytes) -> list[list[tuple[str, bool, int]]]:
    """Return the active events of every day, Monday first.

    That is what the thermostat acts on. What a place that is switched off
    holds is left out: a thermostat may keep anything there.

    Raises
    ------
        ValueError: The schedule is not understood.

    """
    return [
        [
            (event["Clock"], event["EventIsOnNextDay"], event["Temperature"])
            for event in day["Events"]
            if event["Active"]
        ]
        for day in decode_schedule(schedule)["Days"]
    ]


def _base_state(known: Mapping[str, Any]) -> bytes:
    """Build the state a first command starts from, out of what is known."""
    state = default_state(known)
    enabled = known.get("VacationEnabled")
    if enabled is None:
        return state
    # Without this a command would erase a vacation the thermostat has stored.
    vacation = Vacation(
        bool(enabled),
        _day(known.get("VacationBeginDay")),
        _day(known.get("VacationEndDay")),
    )
    return changed_state(state, vacation=vacation)


class WD5Gateway(DeviceGateway[_WD5Link]):
    """Accepts the connections of WD5-series thermostats on the local network.

    Only thermostats in allowed_serials are served; any other connection is
    closed without an answer. A thermostat can be answered locally right away:
    unlike the WG4 series, nothing has to be recorded first.

    Set on_state to be told what the thermostats report, and on_upstream to
    follow whether OJ's gateway can be used.

    The gateway keeps a history of what happened on its connections, which is
    also logged at debug level. It names serial numbers and addresses on the
    local network.
    """

    def __init__(
        self,
        ssl_context: ssl.SSLContext,
        *,
        mode: GatewayMode,
        endpoint: GatewayEndpoint = WD5_R1099,
        listen_host: str = "0.0.0.0",  # noqa: S104 - thermostats connect over the LAN
        listen_port: int | None = None,
    ) -> None:
        """Create a gateway; it listens once start() is called.

        Args:
        ----
            ssl_context: The TLS settings, see server_ssl_context().
            mode: Whether to relay the thermostats to OJ's gateway.
            endpoint: The device gateway of OJ that this gateway stands in
                for. It differs per brand.
            listen_host: The address to listen on; every IPv4 address by
                default.
            listen_port: The port to listen on, if the thermostats reach this
                machine on another port than the endpoint's.

        """
        super().__init__(
            ssl_context,
            mode=mode,
            endpoint=endpoint,
            listen_host=listen_host,
            listen_port=listen_port,
        )

    async def set_mode(
        self,
        serial: str,
        mode: int,
        temperature: int | None = None,
        *,
        end: datetime | None = None,
        known: Mapping[str, Any] | None = None,
    ) -> None:
        """Put a thermostat in a regulation mode and wait until it confirms.

        The command is a complete state. It starts from the last command the
        thermostat was sent on this connection, by OJ's gateway or this one,
        with what the thermostat reported since. What that leaves out, and
        everything before any command, comes from what is known of the
        thermostat, so pass what the cloud API knows: a setpoint that is not
        known would be replaced by a default in the thermostat.

        A command is never kept for later. It goes straight to the thermostat,
        also while it is relayed. If the thermostat confirms after this gave
        up waiting, on_state still reports the new state.

        Args:
        ----
            serial: The serial number of the thermostat.
            mode: The regulation mode to switch to.
            temperature: The setpoint in 1/100 °C of the comfort or the manual
                mode; None keeps the setpoint the thermostat has for it.
            end: When a comfort hold or a boost ends, in the local time of the
                thermostat, see wd5.local_in().
            known: The thermostat JSON of the cloud API, for what the
                thermostat did not report itself.

        Raises:
        ------
            OJMicrolineConnectionError: The thermostat is not connected, has
                not reported its state yet, or disconnected before answering.
            OJMicrolineTimeoutError: The thermostat did not answer in time.
            OJMicrolineError: The thermostat refused the command.

        """

        def prepare(link: _WD5Link) -> _Command:
            if not link.ready:
                msg = "The thermostat has not reported its state yet."
                raise OJMicrolineConnectionError(msg)
            template = link.template
            for underway in self._underway(link):
                # A change of the vendor's app reaches the thermostat first.
                template = underway.data(FIELD_STATE) or template
            # Everything that is known makes the state complete; a command of
            # OJ's gateway may leave parts out.
            base = _base_state({**(known or {}), **link.values})
            if template is not None:
                base = completed_state(template, base)
            state = changed_state(base, mode, temperature, end=end)

            def accept() -> None:
                # The thermostat took the state over, so the next command
                # starts from it.
                link.template = state
                self._report(link, Message.parse(encode_field(FIELD_STATE, state)))

            return (lambda sequence: command(sequence, state)), accept

        await self._command(serial, prepare)

    async def set_schedule(self, serial: str, schedule: Mapping[str, Any]) -> None:
        """Give a thermostat another schedule and wait until it confirms.

        The command holds the complete week, as OJ's gateway sends it: every
        place of every day gets what the schedule asks for it. It is built on
        the schedule the thermostat holds, so every byte that is not
        understood goes back as it came, see changed_schedule(). It holds no
        state, so the mode and the setpoints stay as they are. Nothing is
        sent when the schedule would not change.

        The acknowledgement of the thermostat does not tell that it kept the
        schedule, and it does not upload the schedule again by itself. So the
        gateway closes the connection once the thermostat accepted the
        command, and compares the active events with what the thermostat
        uploads after it connected anew. The thermostat cannot be reached for
        that moment.

        Args:
        ----
            serial: The serial number of the thermostat.
            schedule: The schedule in the form of the cloud API, see
                check_schedule().

        Raises:
        ------
            ValueError: The schedule is not in that form, or does not fit the
                rules.
            OJMicrolineConnectionError: The thermostat is not connected, has
                not reported its schedule yet, or disconnected before
                answering.
            OJMicrolineTimeoutError: The thermostat did not answer in time.
            OJMicrolineUnconfirmedError: The thermostat accepted the command,
                but did not upload its schedule again in time.
            OJMicrolineError: The thermostat refused the command, its schedule
                is not understood, or it uploaded another schedule than the
                one it was sent.

        """
        days = check_schedule(schedule)
        readback: asyncio.Future[bytes] = asyncio.get_running_loop().create_future()
        sent: list[bytes] = []
        # Whether the caller still waits for the acknowledgement.
        waiting = [True]

        def prepare(link: _WD5Link) -> _Command | None:
            held = link.schedule
            for underway in self._underway(link):
                # A change of the vendor's app reaches the thermostat first.
                held = underway.data(FIELD_SCHEDULE) or held
            if held is None:
                msg = "The thermostat has not reported its schedule yet."
                raise OJMicrolineConnectionError(msg)
            try:
                changed = changed_schedule(held, days)
            except ValueError as error:
                msg = "The schedule of the thermostat is not understood."
                raise OJMicrolineError(msg) from error
            if changed == held:
                return None
            sent.append(changed)

            def accept() -> None:
                # The next command starts from it, or it would undo this one.
                link.schedule = changed
                self._report(link, Message.parse(encode_field(FIELD_SCHEDULE, changed)))
                if waiting[0]:
                    # Nobody waits for the confirmation otherwise, and another
                    # command may be on this connection by now.
                    self._reconnect_to_read_back(link, readback)

            return (lambda sequence: schedule_command(sequence, changed)), accept

        try:
            if not await self._command(serial, prepare):
                self._event("The schedule of thermostat %s does not change", serial)
                return
        finally:
            waiting[0] = False
        stored = await self._read_back(serial, readback, READBACK_TIMEOUT)
        try:
            kept = _active(stored)
        except ValueError as error:
            msg = "The schedule of the thermostat is not understood."
            raise OJMicrolineError(msg) from error
        if kept != _active(sent[0]):
            self._event(
                "Thermostat %s uploaded another schedule than it accepted",
                serial,
                level=logging.WARNING,
            )
            msg = "The thermostat did not keep the schedule it was sent."
            raise OJMicrolineError(msg)
        self._event("Thermostat %s kept the new schedule", serial)

    # --- What a WD5 thermostat says and expects -------------------------------

    def _new_link(self, serial: str, writer: asyncio.StreamWriter) -> _WD5Link:
        return _WD5Link(serial, writer)

    def _login_serial(self, message: Message) -> str | None:
        login = decode_login(message)
        return None if login is None else login.serial

    def _logged_in(self, link: _WD5Link, login: Message) -> None:
        # The clock of the thermostat is the time it reads the end of a
        # comfort hold or a boost in, whether or not it keeps summer time.
        decoded = decode_login(login)
        if decoded is None or decoded.clock is None:
            return
        offset = clock_offset(decoded.clock)
        self._event(
            "Thermostat %s keeps its clock %+d seconds from UTC", link.serial, offset
        )
        self._report_fields(link, {"ClockOffset": offset})

    def _describe(self, message: Message) -> str:
        return describe(message)

    def _is_answer(self, message: Message) -> bool:
        return is_answer(message)

    def _expects_answer(self, message: Message) -> bool:
        return wants_answer(message)

    def _wants_answer(self, message: Message) -> bool:
        return wants_answer(message)

    def _answer_timeout(self) -> float:
        return UPSTREAM_ANSWER_TIMEOUT

    def _can_answer(self, serial: str) -> bool:  # noqa: ARG002 - every thermostat
        return True

    def _greeting(self, login: Message) -> bytes:
        sequence = login.varint(FIELD_SEQUENCE) or 0
        return encode_frame(login_answer(sequence)) + encode_frame(upload_request())

    def _reply(self, link: _WD5Link, message: Message) -> bytes | None:  # noqa: ARG002
        if not wants_answer(message):
            return None
        return encode_frame(answer(message.varint(FIELD_SEQUENCE) or 0))

    def _observe(self, link: _WD5Link, message: Message) -> None:
        # Decoding comes first: it refuses a malformed state, which must not
        # end up in the state that the next command starts from.
        self._report(link, message)
        state = message.data(FIELD_STATE)
        if state is not None and link.template is not None:
            # What was changed at the thermostat itself must survive the next
            # command, which the thermostat takes over as a whole.
            link.template = merged_state(link.template, state)
        if FIELD_STATE in message or FIELD_DEVICE_INFO in message:
            # From its upload on, the thermostat takes commands.
            link.ready = True
        schedule = message.data(FIELD_SCHEDULE)
        if schedule is not None:
            link.schedule = schedule
            # A schedule the thermostat uploads on a new connection is the
            # one it kept.
            self._uploaded_schedule(link, schedule)

    def _observe_upstream(
        self,
        link: _WD5Link,  # noqa: ARG002
        frame: bytes,  # noqa: ARG002
        message: Message,
    ) -> None:
        # Decoding now tells a message that is not understood right away, and
        # keeps it from being learnt from; what it changes counts once the
        # thermostat accepted it.
        decode_telemetry(message)
        decode_state(message)

    def _delivered(self, link: _WD5Link, message: Message) -> None:
        self._report(link, message)
        state = message.data(FIELD_STATE)
        if state is not None:
            # A change made in the vendor's app, which the thermostat took
            # over as a whole.
            link.template = state
        schedule = message.data(FIELD_SCHEDULE)
        if schedule is not None:
            link.schedule = schedule

    def _report(self, link: _WD5Link, message: Message) -> None:
        """Keep what a message says about the thermostat, and pass it on."""
        self._report_fields(
            link,
            decode_telemetry(message)
            | decode_state(message)
            # A schedule that is not understood is left out, not refused.
            | decode_schedule_fields(message),
        )

    def _report_fields(self, link: _WD5Link, fields: dict[str, Any]) -> None:
        """Keep some fields of the thermostat, and pass them on."""
        if fields:
            link.values.update(fields)
            self._notify(self.on_state, link.serial, fields)


__all__ = ["WD5Gateway"]
