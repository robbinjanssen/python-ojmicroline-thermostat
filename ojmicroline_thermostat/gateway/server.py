"""The listener that thermostats connect to instead of OJ's device gateway.

A thermostat that resolves the hostname of OJ's device gateway to this machine
connects here. It logs in with its serial number, uploads its schedule and
state, and from then on reports every change, and a heartbeat each minute.

In relay mode the gateway passes the connection on to OJ's gateway, so the
vendor's app keeps working. When OJ's gateway cannot be used, and always in
local mode, the gateway answers the thermostat itself. Either way it passes on
what the thermostat reports, and it can send the thermostat commands.

DeviceGateway holds what every series has in common. What a series says and
expects is in its own class: WG4Gateway and WD5Gateway.

The connection handling is adapted from peskyAdmin/schluter-local (MIT), see
the LICENSE file in this package.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import platform
import socket
import ssl
import struct
from abc import ABC, abstractmethod
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Generic, TypeVar, cast

from ojmicroline_thermostat.exceptions import (
    OJMicrolineConnectionError,
    OJMicrolineError,
    OJMicrolineTimeoutError,
    OJMicrolineUnconfirmedError,
)

from .protobuf import FRAME_MARKER, MAX_FRAME, Message, encode_frame, split_frames

if TYPE_CHECKING:
    from pathlib import Path

_LOGGER = logging.getLogger(__name__)

# How long a thermostat gets to log in after it connected.
LOGIN_TIMEOUT = 30.0
# A thermostat sends a heartbeat every minute, to the second, also while its
# Wi-Fi takes nothing in. One that is 40 seconds late, as long as a command
# gets to arrive, tells that the link is dead (power cut, Wi-Fi drop), even
# if the connection looks open: nothing else tells, as the thermostat is
# silent in between.
IDLE_TIMEOUT = 100.0
# A firewall between the gateway and a thermostat can forget a connection that
# is silent between two heartbeats, and then drops what the thermostat sends.
# A TCP keepalive after this many silent seconds, which the thermostat's side
# answers, keeps it known. Seen: heartbeats got lost after 39 seconds.
_KEEPALIVE_INTERVAL = 15
# How many keepalives may stay unanswered. Together they have to take longer
# than IDLE_TIMEOUT, so a thermostat whose Wi-Fi takes nothing in for a while
# keeps its connection.
_KEEPALIVE_COUNT = 8
# How long a thermostat gets to acknowledge a command. The Wi-Fi module of a
# thermostat was seen to take nothing in for up to about 30 seconds while it
# saves power, so a command can take that long to arrive.
ACKNOWLEDGE_TIMEOUT = 40.0
# How long a late acknowledgement still counts. Thermostats were seen to
# acknowledge up to 33 seconds late; after this a command counts as lost, so
# its number cannot take the answer to a later message.
LATE_ACKNOWLEDGE_TIMEOUT = 60.0
# How long OJ's gateway gets to accept a connection, and then again to answer
# a login. A thermostat gives up on its login within a few seconds, so this
# has to stay well below that; a gateway that works takes a fraction of a
# second for each.
UPSTREAM_TIMEOUT = 3.0
# How long OJ's gateway is left alone after it could not be used, and how
# often it is tried again for a thermostat that is answered locally meanwhile.
UPSTREAM_RETRY_INTERVAL = 300.0
# How long a thermostat gets to connect again after the gateway hung up on it,
# before it counts as offline. It takes up to about a minute.
RECONNECT_TIMEOUT = 90.0

# Every series numbers its messages in field 1, and answers a message with
# that number and field 3: 1 accepts it.
_FIELD_SEQUENCE = 1
_FIELD_ANSWER = 3
_ACCEPTED = 1

# Commands of the gateway count from here, which tells them apart from the
# messages of OJ's gateway in a log.
_FIRST_SEQUENCE = 101
# The length of a frame of at most MAX_FRAME bytes fits in three bytes.
_MAX_LENGTH_BYTES = 3
_STOP_TIMEOUT = 5.0
# How many lines the history keeps: a few hours of one thermostat.
_HISTORY_SIZE = 300
# How many messages a thermostat may leave unanswered before the oldest is
# forgotten.
_MAX_UNANSWERED = 64
# The start of Linux's struct tcp_info: eight bytes, then 32-bit counters.
_TCP_INFO = struct.Struct("=8B24I")


class GatewayMode(StrEnum):
    """What the gateway does with the connection of a thermostat."""

    # Pass it on to OJ's gateway, and answer locally when that cannot be used.
    RELAY = "relay"
    # Answer locally; OJ's gateway is never contacted.
    LOCAL = "local"


class UpstreamStatus(StrEnum):
    """How the last attempt to reach OJ's gateway went."""

    CONNECTED = "connected"
    UNREACHABLE = "unreachable"
    # Its certificate does not match the pin, so nothing is sent to it.
    UNTRUSTED = "untrusted"


# Called with a serial number and what its thermostat reports, in the names
# and units of the thermostat JSON of the cloud API. "Online" tells whether
# the thermostat is connected to the gateway, or about to connect again after
# the gateway hung up on it.
StateListener = Callable[[str, dict[str, Any]], None]
# Called when an attempt to reach OJ's gateway ends differently than the last.
UpstreamListener = Callable[[UpstreamStatus], None]
# Called with the serial number of a thermostat that logged in.
ConnectListener = Callable[[str], None]


@dataclass(frozen=True)
class GatewayEndpoint:
    """Where the thermostats of a region or brand look for their device gateway.

    Attributes
    ----------
        host: The hostname the thermostat connects to. A DNS record on the
            local network has to point it at the machine that runs the
            gateway.
        port: The port the thermostat connects to.
        upstream_ip: The address of OJ's own gateway, which the hostname no
            longer leads to.
        pin_sha256: The SHA-256 fingerprint of the certificate of OJ's
            gateway, in hexadecimal.

    """

    host: str
    port: int
    upstream_ip: str
    pin_sha256: str


WG4_NORTH_AMERICA = GatewayEndpoint(
    host="na-thermos.ojelectronics.com",
    port=9533,
    upstream_ip="52.165.43.242",
    pin_sha256="fcc865d1af114f0bdc3abb8677eca1edd9731a095b9e8525663c1a238c2bb03f",
)

# WD5-series thermostats look for a hostname that holds the customer ID of
# their brand. The names below lead to the same gateway, whose certificate is
# valid until 2044; address and fingerprint were read on 14 and 16 November
# 2026.
_WD5_ADDRESS = "40.68.93.45"
_WD5_PIN = "2c57953b72eb63c3266999ade32ce5857e0ea2867c4297cb254c397e4fa82e30"
# Customer 99, the SWATT app: seen in the DNS requests of an OWD5 thermostat.
WD5_R1099 = GatewayEndpoint(
    host="owd5-r1099-thermostat.ojelectronics.com",
    port=9513,
    upstream_ip=_WD5_ADDRESS,
    pin_sha256=_WD5_PIN,
)
# Customer 3, Schlüter in Europe: reported in the ioBroker adapter this
# package takes the WD5 protocol from.
WD5_SL003 = GatewayEndpoint(
    host="owd5-sl003-thermostat.ojelectronics.com",
    port=9513,
    upstream_ip=_WD5_ADDRESS,
    pin_sha256=_WD5_PIN,
)
# Customer 1, the OJ Microline app (OWD5): seen in the DNS requests of a
# tester's OWD5 thermostat.
WD5_OJ001 = GatewayEndpoint(
    host="owd5-oj001-thermostat.ojelectronics.com",
    port=9513,
    upstream_ip=_WD5_ADDRESS,
    pin_sha256=_WD5_PIN,
)


def server_ssl_context(certfile: str | Path, keyfile: str | Path) -> ssl.SSLContext:
    """Create the TLS settings of the gateway from a certificate.

    The thermostat does not check the certificate, so a self-signed one is
    enough. This reads the files: call it from an executor, not from the event
    loop.

    Args:
    ----
        certfile: The path of the certificate, in PEM format.
        keyfile: The path of its private key, in PEM format.

    Returns:
    -------
        The context to create a gateway with.

    """
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    try:
        # The cipher suites the thermostat is known to accept come first.
        context.set_ciphers("AES256-SHA256:AES128-SHA256:AES256-SHA:AES128-SHA:DEFAULT")
    except ssl.SSLError:  # pragma: no cover - depends on the OpenSSL build
        context.set_ciphers("DEFAULT:@SECLEVEL=0")
    context.load_cert_chain(certfile, keyfile)
    return context


def _upstream_ssl_context() -> ssl.SSLContext:
    """Create the TLS settings for the connection to OJ's gateway.

    The certificate of OJ's gateway is self-signed, so no certificate
    authority vouches for it. The gateway compares its fingerprint with a pin
    instead, right after the handshake and before anything is sent.
    """
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return context


async def read_frame(reader: asyncio.StreamReader) -> bytes:
    """Read one frame from a connection and return its encoded message.

    Raises
    ------
        ValueError: The data is not a frame, or the frame is too large.
        asyncio.IncompleteReadError: The connection closed.

    """
    marker = (await reader.readexactly(1))[0]
    if marker != FRAME_MARKER:
        msg = f"A frame starts with {FRAME_MARKER:#04x}, not with {marker:#04x}"
        raise ValueError(msg)
    size = 0
    for index in range(_MAX_LENGTH_BYTES):
        byte = (await reader.readexactly(1))[0]
        size |= (byte & 0x7F) << (7 * index)
        if not byte & 0x80:
            break
    else:
        msg = f"The length of a frame takes at most {_MAX_LENGTH_BYTES} bytes"
        raise ValueError(msg)
    if size > MAX_FRAME:
        msg = f"A frame of {size} bytes exceeds the limit of {MAX_FRAME}"
        raise ValueError(msg)
    return await reader.readexactly(size)


def tcp_state(writer: asyncio.StreamWriter) -> str:
    """Describe the TCP connection behind a writer, where the system tells.

    Linux reports how much of what was sent is still unacknowledged and how
    often it was sent again. That tells a thermostat that is slow to answer
    from a network that does not deliver what was sent to it.

    Returns
    -------
        A text for a log line, or an empty text when nothing is known.

    """
    connection = writer.get_extra_info("socket")
    option = getattr(socket, "TCP_INFO", None)
    if connection is None or option is None or platform.system() != "Linux":
        return ""
    try:
        raw = connection.getsockopt(socket.IPPROTO_TCP, option, _TCP_INFO.size)
    except OSError:
        return ""
    if len(raw) < _TCP_INFO.size:
        return ""
    info = _TCP_INFO.unpack_from(raw)
    return (
        f"TCP: {info[12]} segments unacknowledged, the oldest sent again "
        f"{info[2]} times, {info[31]} retransmissions in total, last "
        f"acknowledgement {info[20] / 1000:.1f} s ago, retransmission timer "
        f"{info[8] / 1_000_000:.1f} s, round trip {info[23] / 1000:.0f} ms, "
        f"segment size {info[10]}"
    )


def keep_alive(writer: asyncio.StreamWriter) -> None:
    """Send TCP keepalives on a connection while it is silent.

    Without them the connection works too, so a system that lacks an option,
    or refuses it, is no error.
    """
    connection = writer.get_extra_info("socket")
    if connection is None:
        return
    with contextlib.suppress(OSError):
        connection.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        for name, value in (
            ("TCP_KEEPIDLE", _KEEPALIVE_INTERVAL),
            # What macOS calls TCP_KEEPIDLE.
            ("TCP_KEEPALIVE", _KEEPALIVE_INTERVAL),
            ("TCP_KEEPINTVL", _KEEPALIVE_INTERVAL),
            ("TCP_KEEPCNT", _KEEPALIVE_COUNT),
        ):
            if (option := getattr(socket, name, None)) is not None:
                connection.setsockopt(socket.IPPROTO_TCP, option, value)


class _HandshakeError(Exception):
    """A connection did not get through the TLS handshake."""


@dataclass(eq=False)
class _Sent:
    """A message a thermostat was sent and still has to answer.

    For a command of the gateway it holds what to do once the thermostat
    accepts it and who waits for the answer. A message of OJ's gateway has
    neither: its answer is passed on. If the gateway understands such a
    message it is kept, to learn from once the thermostat accepted it.
    """

    sequence: int
    accept: Callable[[], None] | None = None
    waiting: asyncio.Future[bool] | None = None
    sent_at: float = 0.0
    message: Message | None = None


def _unanswered() -> deque[_Sent]:
    return deque(maxlen=_MAX_UNANSWERED)


@dataclass(eq=False)
class _Report:
    """A message of a relayed thermostat that OJ's gateway has to answer."""

    sequence: int | None
    message: Message
    sent_at: float


def _awaiting() -> deque[_Report]:
    return deque(maxlen=_MAX_UNANSWERED)


@dataclass(eq=False)
class _Link:
    """The connection of one thermostat.

    A series keeps what it knows of the thermostat in a subclass.
    """

    serial: str
    writer: asyncio.StreamWriter
    # The connection to OJ's gateway, while the thermostat is relayed.
    upstream: asyncio.StreamWriter | None = None
    closed: bool = False
    # The thermostat connected again, which makes this connection a dead one.
    replaced: bool = False
    # The gateway hangs up on the thermostat, which connects again by itself.
    reconnecting: bool = False
    # What the thermostat still has to answer, in the order it was sent. The
    # thermostat answers in that order, which tells whose answer it is when
    # OJ's gateway and this one used the same number.
    unanswered: deque[_Sent] = field(default_factory=_unanswered)
    # What the thermostat sent OJ's gateway that it still has to answer, in
    # the order it went up. The numbers are the thermostat's, which those of
    # OJ's gateway and this one can equal, so an answer is matched by order.
    awaiting: deque[_Report] = field(default_factory=_awaiting)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


_LinkT = TypeVar("_LinkT", bound=_Link)
# What a command needs: how to build its message from a sequence number, and
# what to do once the thermostat accepted it.
_Command = tuple[Callable[[int], bytes], Callable[[], None]]


class DeviceGateway(ABC, Generic[_LinkT]):  # pylint: disable=too-many-instance-attributes
    """Accepts the connections of thermostats on the local network.

    Only thermostats in allowed_serials are served; any other connection is
    closed without an answer.

    Set on_state to be told what the thermostats report, on_connected to be
    told that a thermostat logged in, and on_upstream to follow whether OJ's
    gateway can be used.

    The gateway keeps a history of what happened on its connections, which is
    also logged at debug level. It names serial numbers and addresses on the
    local network, and never holds a login.
    """

    def __init__(
        self,
        ssl_context: ssl.SSLContext,
        *,
        mode: GatewayMode,
        endpoint: GatewayEndpoint,
        listen_host: str = "0.0.0.0",  # noqa: S104 - thermostats connect over the LAN
        listen_port: int | None = None,
    ) -> None:
        """Create a gateway; it listens once start() is called.

        Args:
        ----
            ssl_context: The TLS settings, see server_ssl_context().
            mode: Whether to relay the thermostats to OJ's gateway.
            endpoint: The device gateway of OJ that this gateway stands in for.
            listen_host: The address to listen on; every IPv4 address by
                default.
            listen_port: The port to listen on, if the thermostats reach this
                machine on another port than the endpoint's.

        """
        self.mode = mode
        self.endpoint = endpoint
        self.allowed_serials: set[str] = set()
        self.on_state: StateListener | None = None
        self.on_connected: ConnectListener | None = None
        self.on_upstream: UpstreamListener | None = None
        self.upstream_status: UpstreamStatus | None = None
        # The fingerprint of the certificate OJ's gateway showed last.
        self.upstream_fingerprint: str | None = None
        self._history: deque[str] = deque(maxlen=_HISTORY_SIZE)
        self._ssl_context = ssl_context
        self._upstream_ssl_context = _upstream_ssl_context()
        self._listen_host = listen_host
        self._listen_port = endpoint.port if listen_port is None else listen_port
        self._server: asyncio.Server | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self._links: dict[str, _LinkT] = {}
        # The thermostats the gateway hung up on, until they are back or out of
        # time.
        self._reconnecting: dict[str, asyncio.TimerHandle] = {}
        self._sequence = _FIRST_SEQUENCE - 1
        # When OJ's gateway could not be reached, on the clock of the loop,
        # and when it did not answer the login of a thermostat, by serial
        # number: that says nothing about the other thermostats.
        self._upstream_failed_at: float | None = None
        self._login_failed_at: dict[str, float] = {}
        # Who waits for a thermostat to upload its schedule, by serial number:
        # the connection it accepted the schedule on, which a new one has to
        # replace first, and the future that gets the schedule. A thermostat
        # takes no command while it reconnects, so it has one at most.
        self._readbacks: dict[str, tuple[_LinkT, asyncio.Future[bytes]]] = {}

    @property
    def port(self) -> int | None:
        """Return the port the gateway listens on, or None while it is stopped."""
        if self._server is None:
            return None
        port: int = self._server.sockets[0].getsockname()[1]
        return port

    @property
    def history(self) -> tuple[str, ...]:
        """Return the most recent events, oldest first, each with its UTC time."""
        return tuple(self._history)

    @property
    def connected(self) -> frozenset[str]:
        """Return the serial numbers of the thermostats that are connected."""
        return frozenset(self._links)

    def is_reconnecting(self, serial: str) -> bool:
        """Return whether a thermostat is about to connect again.

        The gateway hung up on it a moment ago, for a reason of its own. It
        takes no command until it is back.
        """
        return serial in self._reconnecting

    def is_relayed(self, serial: str) -> bool:
        """Return whether a thermostat is connected to OJ's gateway as well."""
        link = self._links.get(serial)
        return link is not None and link.upstream is not None

    async def start(self) -> None:
        """Start listening for thermostats.

        Raises
        ------
            OJMicrolineConnectionError: The port cannot be listened on.

        """
        if self._server is not None:
            return
        try:
            # TLS starts in _secure(), so a handshake that fails can be told.
            self._server = await asyncio.start_server(
                self._accept, self._listen_host, self._listen_port
            )
        except OSError as error:
            msg = f"Unable to listen on port {self._listen_port}: {error}"
            raise OJMicrolineConnectionError(msg) from error
        self._event("The gateway listens on port %s (%s mode)", self.port, self.mode)

    async def stop(self) -> None:
        """Stop listening, close every connection, and end every read-back."""
        readbacks, self._readbacks = self._readbacks, {}
        for _, waiter in readbacks.values():
            if not waiter.done():
                msg = "The gateway stopped before the thermostat confirmed."
                waiter.set_exception(OJMicrolineConnectionError(msg))
        server, self._server = self._server, None
        if server is None:
            return
        server.close()
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for serial, timer in list(self._reconnecting.items()):
            timer.cancel()
            self._offline(serial)
        # Every connection is closed by now; a stuck one must not hold this up.
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(_STOP_TIMEOUT):
                await server.wait_closed()

    # --- What a series says and expects ---------------------------------------

    @abstractmethod
    def _new_link(self, serial: str, writer: asyncio.StreamWriter) -> _LinkT:
        """Create the connection of a thermostat that logged in."""

    @abstractmethod
    def _login_serial(self, message: Message) -> str | None:
        """Return the serial number in a login; None if it is not a login."""

    def _logged_in(self, link: _LinkT, login: Message) -> None:
        """Look at the login of a thermostat, once its connection exists.

        It runs before OJ's gateway is tried, in relay mode as well, and must
        not wait on anything.
        """

    @abstractmethod
    def _describe(self, message: Message) -> str:
        """Summarise a message for the log, without what must stay private."""

    @abstractmethod
    def _is_answer(self, message: Message) -> bool:
        """Tell whether a thermostat answers a message that was sent to it."""

    @abstractmethod
    def _expects_answer(self, message: Message) -> bool:
        """Tell whether a thermostat answers this message of OJ's gateway."""

    @abstractmethod
    def _wants_answer(self, message: Message) -> bool:
        """Tell whether OJ's gateway answers this message of a thermostat.

        Every such message gets an answer from _reply() once the thermostat
        is answered locally.
        """

    @abstractmethod
    def _answer_timeout(self) -> float:
        """Return how long OJ's gateway gets to answer a relayed thermostat.

        A thermostat whose message stays unanswered that long is answered
        locally from then on; see _fall_back(). It has to stay well below
        what the thermostat waits before it gives up on the connection.
        """

    @abstractmethod
    def _can_answer(self, serial: str) -> bool:
        """Tell whether the gateway can answer this thermostat itself."""

    @abstractmethod
    def _greeting(self, login: Message) -> bytes:
        """Return the frames that answer a login when OJ's gateway does not."""

    @abstractmethod
    def _reply(self, link: _LinkT, message: Message) -> bytes | None:
        """Return the frames that answer a message of a thermostat, if any."""

    @abstractmethod
    def _observe(self, link: _LinkT, message: Message) -> None:
        """Keep what a thermostat reports, and pass it on to the listener."""

    @abstractmethod
    def _observe_upstream(self, link: _LinkT, frame: bytes, message: Message) -> None:
        """Look at a message of OJ's gateway while it is passed on.

        The thermostat has not taken it over yet; see _delivered().
        """

    @abstractmethod
    def _delivered(self, link: _LinkT, message: Message) -> None:
        """Keep what a message of OJ's gateway changed, and pass it on.

        Called once the thermostat accepted the message. The thermostat
        answers in the order it received, so this and the acceptance of a
        command of the gateway come in the order the thermostat applied them.
        """

    # --- Commands -------------------------------------------------------------

    def _link(self, serial: str) -> _LinkT:
        link = self._links.get(serial)
        if link is None:
            msg = "The thermostat is not connected to the gateway."
            raise OJMicrolineConnectionError(msg)
        return link

    async def _command(
        self, serial: str, prepare: Callable[[_LinkT], _Command | None]
    ) -> bool:
        """Send a thermostat a command, one at a time per thermostat.

        Args:
        ----
            serial: The serial number of the thermostat.
            prepare: Returns how to build the command and what to do once it
                is accepted, from what the connection knows by then; None if
                there is nothing to change. It raises
                OJMicrolineConnectionError if the thermostat has not reported
                what a command starts from.

        Returns:
        -------
            Whether a command was sent.

        Raises:
        ------
            OJMicrolineConnectionError: The thermostat is not connected, has
                not reported its state yet, or disconnected before answering.
            OJMicrolineTimeoutError: The thermostat did not answer in time.
            OJMicrolineError: The thermostat refused the command.

        """
        link = self._link(serial)
        async with link.lock:
            if link.closed:
                msg = "The thermostat disconnected from the gateway."
                raise OJMicrolineConnectionError(msg)
            command = prepare(link)
            if command is None:
                return False
            await self._send_command(link, *command)
        return True

    def _underway(self, link: _LinkT) -> list[Message]:
        """Return what OJ's gateway sent a thermostat that is not answered yet.

        The thermostat takes these over before a command that is sent now, so
        that command has to start from them: built on what the thermostat
        confirmed so far, it would undo them. A message without an answer for
        LATE_ACKNOWLEDGE_TIMEOUT counts as lost, like a command.
        """
        recent = asyncio.get_running_loop().time() - LATE_ACKNOWLEDGE_TIMEOUT
        return [
            sent.message
            for sent in link.unanswered
            if sent.message is not None and sent.sent_at > recent
        ]

    async def _send_command(
        self,
        link: _LinkT,
        build: Callable[[int], bytes],
        accept: Callable[[], None],
    ) -> None:
        """Send a thermostat a command and wait for its answer.

        A thermostat can take longer to answer than a caller waits. Its answer
        still counts then: accept is called whenever the thermostat accepts
        the command, also after this gave up on it.

        Args:
        ----
            link: The connection of the thermostat.
            build: Returns the message, given its sequence number.
            accept: Called once the thermostat accepted the command.

        Raises:
        ------
            OJMicrolineConnectionError: The thermostat disconnected first.
            OJMicrolineTimeoutError: The thermostat did not answer in time.
            OJMicrolineError: The thermostat refused the command.

        """
        loop = asyncio.get_running_loop()
        self._forget_lost(link)
        sequence = self._next_sequence(link)
        frame = encode_frame(build(sequence))
        sent = _Sent(sequence, accept, loop.create_future(), loop.time())
        link.unanswered.append(sent)
        self._event(
            "Sending command %s to thermostat %s (%s bytes)",
            sequence,
            link.serial,
            len(frame),
        )
        try:
            # A thermostat that stops reading must not hold the caller up
            # either, so writing counts towards the wait.
            async with asyncio.timeout(ACKNOWLEDGE_TIMEOUT):
                link.writer.write(frame)
                await link.writer.drain()
                accepted = await cast("asyncio.Future[bool]", sent.waiting)
        except TimeoutError as error:
            network = tcp_state(link.writer)
            self._event(
                "Thermostat %s did not answer command %s within %g seconds%s",
                link.serial,
                sequence,
                ACKNOWLEDGE_TIMEOUT,
                f" ({network})" if network else "",
                # Also without debug logging: what a report of a thermostat
                # that stopped responding needs first.
                level=logging.WARNING,
            )
            msg = "The thermostat did not acknowledge the command."
            raise OJMicrolineTimeoutError(msg) from error
        except OSError as error:
            msg = "The thermostat disconnected before it acknowledged the command."
            raise OJMicrolineConnectionError(msg) from error
        if not accepted:
            msg = "The thermostat refused the command."
            raise OJMicrolineError(msg)

    def _forget_lost(self, link: _Link, sequence: int | None = None) -> None:
        """Forget the commands that waited too long for an answer.

        A command that is still waiting keeps its number from a new message.
        With a sequence, a command with that number is also forgotten once
        its caller gave up: OJ's gateway uses the number for its own message.
        """
        now = asyncio.get_running_loop().time()
        for sent in list(link.unanswered):
            if sent.accept is None:
                continue
            waited = now - sent.sent_at
            if waited < LATE_ACKNOWLEDGE_TIMEOUT and (
                sent.sequence != sequence or waited < ACKNOWLEDGE_TIMEOUT
            ):
                continue
            link.unanswered.remove(sent)
            self._event(
                "Thermostat %s never answered command %s; it counts as lost",
                link.serial,
                sent.sequence,
            )

    def _next_sequence(self, link: _Link) -> int:
        """Return a number that nothing unanswered on this connection has."""
        taken = {sent.sequence for sent in link.unanswered}
        self._sequence += 1
        while self._sequence in taken:
            self._sequence += 1
        return self._sequence

    def _answered(self, link: _LinkT, message: Message) -> bool:
        """Match the answer of a thermostat with what it was sent.

        The thermostat answers in the order it received, so the answer belongs
        to the oldest unanswered message with its number.

        Returns
        -------
            Whether the answer is for a command of the gateway. Such an answer
            is not passed on: OJ's gateway never sent that command.

        """
        sequence = message.varint(_FIELD_SEQUENCE)
        sent = next((one for one in link.unanswered if one.sequence == sequence), None)
        if sent is None:
            return False
        link.unanswered.remove(sent)
        answer = message.varint(_FIELD_ANSWER)
        if sent.accept is None or sent.waiting is None:
            if sent.message is not None and answer == _ACCEPTED:
                self._delivered(link, sent.message)
            return False
        seconds = asyncio.get_running_loop().time() - sent.sent_at
        late = seconds > ACKNOWLEDGE_TIMEOUT
        if answer == _ACCEPTED:
            self._event(
                "Thermostat %s acknowledged command %s after %.1f seconds%s",
                link.serial,
                sequence,
                seconds,
                ", after the wait for it had ended" if late else "",
            )
            sent.accept()
        else:
            self._event(
                "Thermostat %s refused command %s after %.1f seconds (answer %s)",
                link.serial,
                sequence,
                seconds,
                answer,
                level=logging.WARNING,
            )
        if not sent.waiting.done():
            sent.waiting.set_result(answer == _ACCEPTED)
        return True

    # --- Reading back a schedule ---------------------------------------------

    def _reconnect_to_read_back(
        self, link: _LinkT, readback: asyncio.Future[bytes]
    ) -> None:
        """Close a connection, to read back what the thermostat kept.

        A thermostat acknowledges a schedule without uploading it again, and
        uploads it on its next connection. Call this from the accept callback
        of the command, while the command still holds the connection, so no
        other command is sent on it.

        Args:
        ----
            link: The connection the thermostat accepted the schedule on.
            readback: Gets the schedule the thermostat uploads on a new
                connection, see _uploaded_schedule().

        """
        self._readbacks[link.serial] = (link, readback)
        self._event("Reconnecting thermostat %s to read back its schedule", link.serial)
        link.reconnecting = True
        self._close(link)

    def _uploaded_schedule(self, link: _LinkT, schedule: bytes) -> None:
        """Hand a schedule a thermostat uploaded to who waits for it.

        Only a schedule of a new connection counts: that is the one the
        thermostat kept.
        """
        replaced, waiter = self._readbacks.get(link.serial, (link, None))
        if replaced is not link and waiter is not None and not waiter.done():
            waiter.set_result(schedule)

    async def _read_back(
        self, serial: str, readback: asyncio.Future[bytes], within: float
    ) -> bytes:
        """Wait for the schedule a thermostat uploads after it connected anew.

        Args:
        ----
            serial: The serial number of the thermostat.
            readback: Gets the schedule, see _reconnect_to_read_back().
            within: How long the thermostat gets, in seconds.

        Returns:
        -------
            The schedule, as the thermostat uploaded it.

        Raises:
        ------
            OJMicrolineUnconfirmedError: The schedule did not come in time.
            OJMicrolineConnectionError: The gateway stopped first.

        """
        try:
            async with asyncio.timeout(within):
                return await readback
        except TimeoutError as error:
            self._event(
                "Thermostat %s did not upload its schedule within %g seconds",
                serial,
                within,
                level=logging.WARNING,
            )
            msg = (
                "The thermostat accepted the schedule, but did not confirm that "
                "it kept it."
            )
            raise OJMicrolineUnconfirmedError(msg) from error
        finally:
            # A thermostat has one read-back at most; stop() may have taken
            # it away already.
            self._readbacks.pop(serial, None)

    # --- Connections ------------------------------------------------------------

    def _accept(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        """Serve a new connection in a task that stop() can cancel."""
        # Nothing may be read before TLS has started, or the start of the
        # handshake would be taken for a message.
        cast("asyncio.Transport", writer.transport).pause_reading()
        keep_alive(writer)
        self._track(asyncio.create_task(self._handle(reader, writer)))

    def _track(self, task: asyncio.Task[None]) -> None:
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        peer = writer.get_extra_info("peername")
        who = str(peer[0]) if peer else "an unknown address"
        link: _LinkT | None = None
        try:
            await self._secure(writer, who)
            serial, login = await self._read_login(reader)
            who = f"thermostat {serial}"
            if serial not in self.allowed_serials:
                self._event("Refusing %s: it is not on the account", who)
                return
            link = self._new_link(serial, writer)
            self._logged_in(link, Message.parse(login))
            upstream = None
            if self.mode is GatewayMode.RELAY and self._upstream_is_worth_trying(link):
                upstream = await self._login_upstream(link, login)
            if upstream is None:
                await self._answer(reader, link, login)
            else:
                await self._relay(reader, link, login, *upstream)
        except _HandshakeError:
            pass  # _secure() told why.
        except (asyncio.IncompleteReadError, OSError) as error:
            # TimeoutError is an OSError too.
            self._ended(who, link, error)
        except ValueError as error:
            self._event(
                "Closing the connection of %s after a malformed message: %s", who, error
            )
        except Exception:  # pylint: disable=broad-exception-caught
            # Whatever a thermostat sends, it must not take the gateway down.
            _LOGGER.exception("Unexpected error in the connection of a thermostat")
        finally:
            if link is not None:
                self._disconnected(link)
            writer.close()

    def _ended(
        self,
        who: str,
        link: _LinkT | None,
        error: asyncio.IncompleteReadError | OSError,
    ) -> None:
        """Tell how a connection ended."""
        if link is not None and link.replaced:
            self._event("The old connection of %s ended: it connected again", who)
        elif isinstance(error, TimeoutError) and error.errno is None:
            # The thermostat stayed silent; with an errno, the network timed out.
            self._event("Closing the connection of %s: it went quiet", who)
        else:
            # Either side hung up, or the network under it went away.
            self._event("The connection of %s was closed: %r", who, error)

    async def _read_login(self, reader: asyncio.StreamReader) -> tuple[str, bytes]:
        """Wait for the login of a thermostat; return its serial and the login."""
        async with asyncio.timeout(LOGIN_TIMEOUT):
            login = await read_frame(reader)
        serial = self._login_serial(Message.parse(login))
        if serial is None:
            msg = "The first message is not a login with a serial number"
            raise ValueError(msg)
        return serial, login

    # --- Answering a thermostat locally ---------------------------------------

    async def _answer(
        self, reader: asyncio.StreamReader, link: _LinkT, login: bytes
    ) -> None:
        """Answer a thermostat the way OJ's gateway does, if that is possible."""
        if not self._can_answer(link.serial):
            self._event(
                "Refusing thermostat %s: it has no profile to answer it with yet",
                link.serial,
            )
            return
        await self._write(link, self._greeting(Message.parse(login)))
        self._connected(link)
        if self.mode is GatewayMode.LOCAL:
            await self._serve(reader, link)
        else:
            # The thermostat should be relayed: keep trying OJ's gateway.
            retry = self._start_retry(link, login)
            try:
                await self._serve(reader, link)
            finally:
                retry.cancel()

    async def _serve(self, reader: asyncio.StreamReader, link: _LinkT) -> None:
        while True:
            async with asyncio.timeout(IDLE_TIMEOUT):
                body = await read_frame(reader)
            await self._serve_message(link, Message.parse(body))

    async def _serve_message(self, link: _LinkT, message: Message) -> None:
        """Answer one message of a thermostat that is answered locally."""
        self._log("Thermostat", link, message)
        self._refuse_second_login(message)
        if self._is_answer(message):
            self._answered(link, message)
            return
        self._observe(link, message)
        answer = self._reply(link, message)
        if answer:
            await self._write(link, answer)

    async def _write(self, link: _LinkT, frames: bytes) -> None:
        """Send a thermostat frames of the gateway's own.

        A recorded answer of OJ's gateway keeps the number OJ's gateway gave
        it, so what the thermostat has to answer is noted like anything that
        OJ's gateway sends.
        """
        for body in split_frames(frames):
            self._expect(link, Message.parse(body))
        link.writer.write(frames)
        await link.writer.drain()

    def _expect(self, link: _LinkT, message: Message) -> _Sent | None:
        """Note a message the thermostat will answer, before it is sent.

        Returns
        -------
            What was noted; None for a message the thermostat does not answer.

        """
        if not self._expects_answer(message):
            return None
        number = message.varint(_FIELD_SEQUENCE) or 0
        self._forget_lost(link, number)
        sent = _Sent(number, sent_at=asyncio.get_running_loop().time())
        link.unanswered.append(sent)
        return sent

    def _refuse_second_login(self, message: Message) -> None:
        """Raise ValueError for a login on a connection that is logged in."""
        try:
            serial = self._login_serial(message)
        except ValueError:
            # Not a login this library knows, so not one to refuse either.
            return
        if serial is not None:
            msg = "A second login on the same connection"
            raise ValueError(msg)

    def _start_retry(self, link: _LinkT, login: bytes) -> asyncio.Task[None]:
        """Keep trying OJ's gateway for a thermostat that is answered locally."""
        retry = asyncio.create_task(self._retry_upstream(link, login))
        self._track(retry)
        return retry

    async def _retry_upstream(self, link: _LinkT, login: bytes) -> None:
        """Make a thermostat connect again once OJ's gateway can be used.

        Only a gateway that answers the login of the thermostat is worth
        that: the thermostat cannot be reached while it connects again.
        """
        upstream = None
        while upstream is None:
            await asyncio.sleep(UPSTREAM_RETRY_INTERVAL)
            upstream = await self._login_upstream(link, login)
        upstream[1].close()
        self._event(
            "OJ's gateway can be used again; reconnecting thermostat %s", link.serial
        )
        # The thermostat connects again by itself, and is relayed then.
        link.reconnecting = True
        link.writer.close()

    # --- Relaying a thermostat to OJ's gateway --------------------------------

    def _upstream_is_worth_trying(self, link: _LinkT) -> bool:
        """Tell whether a new connection should wait for OJ's gateway.

        A thermostat gives up on its login within a few seconds and connects
        again. Waiting for a gateway that could not be used a moment ago would
        keep it from ever being answered, so it is answered locally at once.
        """
        failures = [
            moment
            for moment in (
                self._upstream_failed_at,
                self._login_failed_at.get(link.serial),
            )
            if moment is not None
        ]
        if not failures or not self._can_answer(link.serial):
            # Without a local answer OJ's gateway is the only way.
            return True
        waited = asyncio.get_running_loop().time() - max(failures)
        if waited >= UPSTREAM_RETRY_INTERVAL:
            return True
        self._event(
            "Not waiting for OJ's gateway for thermostat %s: it could not be "
            "used %.0f seconds ago",
            link.serial,
            waited,
        )
        return False

    async def _open_upstream(
        self,
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter] | None:
        """Connect to OJ's gateway; None if it is unreachable or not trusted.

        A connection alone does not make it usable: _login_upstream() tells.
        """
        try:
            async with asyncio.timeout(UPSTREAM_TIMEOUT):
                reader, writer = await asyncio.open_connection(
                    self.endpoint.upstream_ip,
                    self.endpoint.port,
                    ssl=self._upstream_ssl_context,
                    server_hostname=self.endpoint.host,
                )
        except OSError as error:
            # Unreachable, refused, timed out, or the TLS handshake failed.
            self._event(
                "OJ's gateway at %s cannot be used: %r",
                self.endpoint.upstream_ip,
                error,
            )
            self._upstream_failed(UpstreamStatus.UNREACHABLE)
            return None
        certificate = writer.get_extra_info("ssl_object").getpeercert(binary_form=True)
        pin = self.endpoint.pin_sha256.replace(":", "").lower()
        self.upstream_fingerprint = hashlib.sha256(certificate or b"").hexdigest()
        if self.upstream_fingerprint != pin:
            writer.close()
            # Asking again at once would only find the same certificate.
            self._upstream_failed(UpstreamStatus.UNTRUSTED)
            return None
        self._upstream_failed_at = None
        return reader, writer

    def _upstream_failed(self, status: UpstreamStatus) -> None:
        """Leave OJ's gateway alone for a while, for every thermostat."""
        self._upstream_failed_at = asyncio.get_running_loop().time()
        self._set_upstream(status)

    def _set_upstream(self, status: UpstreamStatus) -> None:
        if status is self.upstream_status:
            return
        self.upstream_status = status
        if status is UpstreamStatus.UNTRUSTED:
            self._event(
                "The certificate of OJ's gateway at %s does not match the pin, so "
                "nothing is sent to it. Its SHA-256 fingerprint is %s",
                self.endpoint.upstream_ip,
                self.upstream_fingerprint,
                level=logging.WARNING,
            )
        else:
            self._event(
                "OJ's gateway at %s is %s", self.endpoint.upstream_ip, status.value
            )
        self._notify(self.on_upstream, status)

    async def _login_upstream(
        self, link: _LinkT, login: bytes
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter, bytes] | None:
        """Connect to OJ's gateway and log a thermostat in there.

        A gateway that takes the connection and then stays silent or hangs up
        is as useless as one that cannot be reached. It is left alone for a
        while then, for this thermostat only: the others may still get an
        answer. The thermostat is answered locally, at once if it still
        waits, and on its next connection otherwise.

        Returns
        -------
            The connection and the first message of OJ's gateway; None if
            that gateway cannot be used for this thermostat.

        """
        upstream = await self._open_upstream()
        if upstream is None:
            return None
        reader, writer = upstream
        first = None
        try:
            async with asyncio.timeout(UPSTREAM_TIMEOUT):
                writer.write(encode_frame(login))
                await writer.drain()
                first = await read_frame(reader)
        except (asyncio.IncompleteReadError, OSError, ValueError) as error:
            # TimeoutError is an OSError: silent, hung up, or not a frame.
            self._event(
                "OJ's gateway at %s did not answer the login of thermostat %s: %r",
                self.endpoint.upstream_ip,
                link.serial,
                error,
            )
            self._login_failed_at[link.serial] = asyncio.get_running_loop().time()
            self._set_upstream(UpstreamStatus.UNREACHABLE)
            return None
        finally:
            if first is None:
                # Nothing else holds the connection yet, so a gateway that
                # stops while this waits must not leave it open either.
                writer.close()
        self._login_failed_at.pop(link.serial, None)
        self._set_upstream(UpstreamStatus.CONNECTED)
        return reader, writer, first

    async def _relay(  # noqa: PLR0913, PLR0917 # pylint: disable=too-many-arguments
        self,
        reader: asyncio.StreamReader,
        link: _LinkT,
        login: bytes,
        upstream_reader: asyncio.StreamReader,
        upstream_writer: asyncio.StreamWriter,
        first: bytes,
    ) -> None:
        """Pass a connection on to OJ's gateway, until either side closes it.

        When OJ's gateway stops answering, the thermostat is answered locally
        on the same connection from then on, and OJ's gateway is tried again
        as for a thermostat that it did not answer at its login.

        Args:
        ----
            reader: The connection of the thermostat.
            link: The thermostat.
            login: The login of the thermostat, to try OJ's gateway again.
            upstream_reader: The connection to OJ's gateway, which has the
                login.
            upstream_writer: The same connection, to write to.
            first: The first message of OJ's gateway, see _login_upstream().

        """
        link.upstream = upstream_writer
        self._connected(link)
        await self._hand_down(link, first)
        up = asyncio.create_task(self._pass_up(reader, link))
        down = asyncio.create_task(self._pass_down(upstream_reader, link))
        tasks = [up, down]
        try:
            ended = await self._watch_upstream(link, up, down)
            if ended is None:
                # _pass_up() answers the thermostat from now on.
                tasks.append(self._start_retry(link, login))
                await asyncio.wait([up])
                ended = up
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        # A pump only ends with an error: the one that ended the relay.
        ended.result()

    async def _watch_upstream(
        self, link: _LinkT, up: asyncio.Task[None], down: asyncio.Task[None]
    ) -> asyncio.Task[None] | None:
        """Wait for a pump to end, and for OJ's gateway to fall silent.

        OJ's gateway answers every message of a thermostat that wants an
        answer. The first one that stays unanswered for _answer_timeout()
        tells that it no longer does, also while its connection looks open.

        Returns
        -------
            The pump that ended; None once the thermostat is answered locally.

        """
        loop = asyncio.get_running_loop()
        limit = self._answer_timeout()
        while True:
            # Without a message to wait for, nothing can be late before the
            # limit has passed: one that goes up now is due after it.
            due = link.awaiting[0].sent_at + limit if link.awaiting else None
            wait = limit if due is None else max(due - loop.time(), 0.0)
            done, _ = await asyncio.wait(
                (up, down), timeout=wait, return_when=asyncio.FIRST_COMPLETED
            )
            if done:
                return next(iter(done))
            if (
                link.awaiting
                and loop.time() - link.awaiting[0].sent_at >= limit
                and await self._fall_back(link, down)
            ):
                return None

    async def _fall_back(self, link: _LinkT, down: asyncio.Task[None]) -> bool:
        """Answer a thermostat locally that OJ's gateway left unanswered.

        The thermostat should not notice: what OJ's gateway did not answer
        is answered here, and the connection stays open. A thermostat that
        cannot be answered here stays relayed, as before.

        Returns
        -------
            Whether the thermostat is answered locally from now on.

        """
        loop = asyncio.get_running_loop()
        reports = list(link.awaiting)
        link.awaiting.clear()
        waited = loop.time() - reports[0].sent_at
        if not self._can_answer(link.serial):
            self._event(
                "OJ's gateway did not answer thermostat %s for %.1f seconds; "
                "without a profile it stays relayed",
                link.serial,
                waited,
                level=logging.WARNING,
            )
            return False
        # Nothing of OJ's gateway reaches the thermostat from here on: an
        # answer that still comes would be its second. The pump cannot run
        # again once it is cancelled, also when a frame has just arrived.
        down.cancel()
        upstream, link.upstream = link.upstream, None
        cast("asyncio.StreamWriter", upstream).close()
        self._event(
            "OJ's gateway did not answer thermostat %s for %.1f seconds; it is "
            "answered locally from now on (messages left unanswered: %s)",
            link.serial,
            waited,
            len(reports),
            # Also without debug logging: the thermostat is no longer relayed.
            level=logging.WARNING,
        )
        # As for a login without an answer: a new connection of this
        # thermostat does not wait for OJ's gateway either.
        self._login_failed_at[link.serial] = loop.time()
        self._set_upstream(UpstreamStatus.UNREACHABLE)
        answers = (self._reply(link, report.message) for report in reports)
        await self._write(link, b"".join(answer or b"" for answer in answers))
        return True

    async def _pass_up(self, reader: asyncio.StreamReader, link: _LinkT) -> None:
        """Pass the messages of a thermostat on to OJ's gateway.

        Once OJ's gateway fell silent, see _fall_back(), they are answered
        locally instead.
        """
        while True:
            async with asyncio.timeout(IDLE_TIMEOUT):
                body = await read_frame(reader)
            upstream = link.upstream
            if upstream is None:
                await self._serve_message(link, Message.parse(body))
            elif self._pass_on(link, body):
                upstream.write(encode_frame(body))
                await upstream.drain()

    def _pass_on(self, link: _LinkT, body: bytes) -> bool:
        """Look at a message of a relayed thermostat; False if it stays here.

        What the gateway does not understand still goes to OJ's gateway, so a
        message of a firmware this library does not know cannot cut the
        thermostat off from it.
        """
        try:
            message = Message.parse(body)
        except ValueError:
            message = None
        if message is None:
            self._event(
                "Thermostat %s sent a message of %s bytes that is not understood",
                link.serial,
                len(body),
            )
            return True
        self._log("Thermostat", link, message)
        self._refuse_second_login(message)
        if self._is_answer(message):
            # The answer to a command of the gateway stays here: OJ's gateway
            # never sent that command.
            return not self._answered(link, message)
        try:
            self._observe(link, message)
        except ValueError as error:
            self._event(
                "Thermostat %s sent a message that is not understood: %s",
                link.serial,
                error,
            )
        if self._wants_answer(message):
            # Noted before it goes up, so that an answer is always matched.
            link.awaiting.append(
                _Report(
                    message.varint(_FIELD_SEQUENCE),
                    message,
                    asyncio.get_running_loop().time(),
                )
            )
        return True

    async def _pass_down(self, upstream: asyncio.StreamReader, link: _LinkT) -> None:
        """Pass the messages of OJ's gateway on to a thermostat."""
        while True:
            try:
                body = await read_frame(upstream)
            except (asyncio.IncompleteReadError, OSError, ValueError):
                # This ends the relay, which makes the thermostat connect again.
                link.reconnecting = True
                raise
            await self._hand_down(link, body)

    async def _hand_down(self, link: _LinkT, body: bytes) -> None:
        """Pass one message of OJ's gateway on to a thermostat."""
        frame = encode_frame(body)
        try:
            message = Message.parse(body)
        except ValueError:
            message = None
        # Noted before it is sent, so the order of the answers holds.
        sent = None if message is None else self._expect(link, message)
        if message is not None and self._is_answer(message):
            self._upstream_answered(link, message)
        link.writer.write(frame)
        # The message is on its way; what follows only looks at it.
        if message is None or not self._inspect(link, frame, message):
            self._event(
                "OJ's gateway sent thermostat %s a message of %s bytes that is "
                "not understood",
                link.serial,
                len(body),
            )
        elif sent is not None:
            # What it changes counts once the thermostat accepted it, see
            # _delivered(); until then a command starts from it as well.
            sent.message = message
        await link.writer.drain()

    @staticmethod
    def _upstream_answered(link: _Link, message: Message) -> None:
        """Match an answer of OJ's gateway with what the thermostat sent it.

        OJ's gateway answers in the order the messages went up, so the answer
        belongs to the oldest message with its number. What went up before
        that message will not be answered any more: OJ's gateway is there,
        which is all that matters here.
        """
        sequence = message.varint(_FIELD_SEQUENCE)
        for index, report in enumerate(link.awaiting):
            if report.sequence == sequence:
                for _ in range(index + 1):
                    link.awaiting.popleft()
                return

    def _inspect(self, link: _LinkT, frame: bytes, message: Message) -> bool:
        """Look at a message of OJ's gateway; False if it cannot be decoded."""
        self._log("OJ's gateway", link, message)
        try:
            self._observe_upstream(link, frame, message)
        except ValueError:
            return False
        return True

    # --- What both ways of serving share --------------------------------------

    def _connected(self, link: _LinkT) -> None:
        previous = self._links.get(link.serial)
        self._links[link.serial] = link
        if previous is not None:
            # The thermostat connected again, so its old connection is dead.
            # Closing TLS would wait for it to end TLS too, which it never
            # does, so the connection is dropped at once.
            previous.replaced = True
            self._close(previous, abort=True)
        timer = self._reconnecting.pop(link.serial, None)
        if timer is not None:
            timer.cancel()
        self._event(
            "Thermostat %s logged in; it is %s",
            link.serial,
            "relayed to OJ's gateway"
            if link.upstream is not None
            else "answered locally",
        )
        self._notify(self.on_state, link.serial, {"Online": True})
        self._notify(self.on_connected, link.serial)

    def _disconnected(self, link: _LinkT) -> None:
        self._close(link)
        # A newer connection of the same thermostat keeps it online.
        if self._links.get(link.serial) is not link:
            return
        del self._links[link.serial]
        if link.reconnecting and self._server is not None:
            self._event("Waiting for thermostat %s to connect again", link.serial)
            self._reconnecting[link.serial] = asyncio.get_running_loop().call_later(
                RECONNECT_TIMEOUT, self._offline, link.serial
            )
            return
        self._offline(link.serial)

    def _offline(self, serial: str) -> None:
        """Tell that a thermostat is gone."""
        self._reconnecting.pop(serial, None)
        self._event("Thermostat %s is offline", serial)
        self._notify(self.on_state, serial, {"Online": False})

    @staticmethod
    def _close(link: _Link, *, abort: bool = False) -> None:
        link.closed = True
        error = ConnectionResetError("The thermostat disconnected")
        for sent in link.unanswered:
            if sent.waiting is not None and not sent.waiting.done():
                sent.waiting.set_exception(error)
                # Nobody waits for it when the command was still being sent,
                # which must not log an exception that was never retrieved.
                sent.waiting.exception()
        if abort:
            link.writer.transport.abort()
        else:
            link.writer.close()
        if link.upstream is not None:
            link.upstream.close()

    def _log(self, sender: str, link: _Link, message: Message) -> None:
        try:
            described = self._describe(message)
        except (ValueError, ArithmeticError, LookupError, TypeError):
            # A line in the log must never end a connection.
            numbers = ",".join(str(number) for number in sorted(message.numbers))
            described = f"fields={numbers} (cannot be described)"
        self._event("%s (thermostat %s): %s", sender, link.serial, described)

    def _event(
        self, message: str, *arguments: object, level: int = logging.DEBUG
    ) -> None:
        """Log what happened on a connection, and keep it in the history."""
        _LOGGER.log(level, message, *arguments)
        moment = datetime.now(tz=UTC)
        self._history.append(f"{moment:%Y-%m-%d %H:%M:%S} UTC {message % arguments}")

    async def _secure(self, writer: asyncio.StreamWriter, address: str) -> None:
        """Start TLS on a new connection, and tell how that went.

        Whether a thermostat accepts the gateway's certificate and cipher
        suites shows here, so both outcomes are worth an event.
        """
        try:
            await writer.start_tls(
                self._ssl_context, ssl_handshake_timeout=LOGIN_TIMEOUT
            )
        except OSError as error:
            self._event("The TLS handshake with %s failed: %r", address, error)
            raise _HandshakeError from error
        cipher = writer.get_extra_info("cipher")
        self._event(
            "Connection from %s, secured with %s (%s)", address, cipher[1], cipher[0]
        )

    @staticmethod
    def _notify(listener: Callable[..., None] | None, *arguments: Any) -> None:
        """Call a listener, which must not be able to break a connection."""
        if listener is None:
            return
        try:
            listener(*arguments)
        except Exception:  # pylint: disable=broad-exception-caught
            _LOGGER.exception("Error in a listener of the gateway")
