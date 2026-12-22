# pylint: disable=assignment-from-no-return
"""Asynchronous Python client communicating with the OJ Microline API."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import socket
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Protocol, Self, TypeVar

from aiohttp import ClientError, ClientResponseError, ClientSession, hdrs
from yarl import URL

from .const import (
    COMFORT_DURATION,
    NOTIFICATION_MAX_RETRY_DELAY,
    NOTIFICATION_RETRY_DELAY,
)
from .exceptions import (
    OJMicrolineAuthError,
    OJMicrolineConnectionError,
    OJMicrolineError,
    OJMicrolineHTTPError,
    OJMicrolineResultsError,
    OJMicrolineTimeoutError,
    OJMicrolineUnauthorizedError,
)

if TYPE_CHECKING:
    from .models import Thermostat
    from .wd5 import WD5API

_LOGGER = logging.getLogger(__name__)

RequestFunc = Callable[..., Awaitable[Any]]

# Callback invoked with an updated Thermostat. It may be a plain function or
# a coroutine function; a returned awaitable is awaited before the next
# notification is dispatched.
Listener = Callable[["Thermostat"], Any]

_T = TypeVar("_T")


class OJMicrolineAPI(Protocol):
    """Implements support for a specific OJ Microline API.

    OJ Microline offers various models of thermostats; somewhat unusually,
    they are managed via distinct APIs that are only vaguely similar.
    Each implementation of the OJMicrolineAPI protocol supports a group
    of thermostat models.
    """

    host: str
    """The host to use for API requests, without the protocol prefix."""

    request: RequestFunc
    """Callable for making HTTP requests, set by OJMicroline."""

    supports_notifications: bool
    """Whether get_notifications() is implemented for this API."""

    async def login(self) -> None:
        """Perform authentication against the API."""

    def invalidate_session(self) -> None:
        """Forget the current session, so the next login creates a new one."""

    async def get_thermostats(self) -> list[Thermostat]:
        """Fetch all thermostats."""

    async def get_energy_usage(self, resource: Thermostat) -> list[float]:
        """Fetch energy usage for a thermostat.

        Args:
        ----
            resource: The Thermostat model.

        """

    async def set_regulation_mode(
        self,
        resource: Thermostat,
        regulation_mode: int,
        temperature: int | None,
        duration: int,
    ) -> bool:
        """Set the regulation mode on a thermostat.

        Args:
        ----
            resource: The Thermostat model.
            regulation_mode: The mode to set the thermostat to.
            temperature: The temperature to set or None.
            duration: The duration in minutes (comfort mode only).

        """

    async def get_notifications(self) -> list[Thermostat]:
        """Wait for the next push notification from the API.

        Blocks until the API reports one or more changed thermostats, or until
        the API's own wait period elapses without changes (returning an empty
        list). Implementations may return every thermostat, for example when a
        new session has to be subscribed first.

        Raises OJMicrolineError when supports_notifications is False.
        """


class SessionOJMicrolineAPI:
    """Base class for session-based OJ Microline APIs (WD5, WG4).

    Provides login/get_thermostats/get_energy_usage/set_regulation_mode
    implementations that use a session ID obtained via a login endpoint.
    Subclasses provide the low-level details (paths, bodies, parsers).
    """

    host: str
    request: RequestFunc

    # Subclass attributes:
    login_path: str
    get_thermostats_path: str
    get_energy_usage_path: str
    update_regulation_mode_path: str

    # Session state:
    _session_id: str | None = None
    _session_calls_left: int = 0
    _session_calls: int = 300

    supports_notifications: bool = False

    def login_body(self) -> dict[str, Any]:
        """Compute HTTP body parameters used when posting to the login path."""
        raise NotImplementedError

    def get_thermostats_params(self) -> dict[str, Any]:
        """Compute additional query string params for fetching thermostats."""
        raise NotImplementedError

    def parse_thermostats_response(self, data: Any) -> list[Thermostat]:
        """Parse an HTTP response containing thermostat data."""
        raise NotImplementedError

    def thermostat_items(self, data: Any) -> list[dict[str, Any]]:
        """Return the JSON of each thermostat in a response, as the API sent it.

        Raises
        ------
            OJMicrolineResultsError: The API reported an error.

        """
        raise NotImplementedError

    async def get_thermostats_json(self) -> dict[str, dict[str, Any]]:
        """Fetch the thermostats as the API returns them, without energy usage.

        This is what the Thermostat model of the series is parsed from. The
        JSON of a WG4 thermostat includes the email address of the account.

        Returns
        -------
            The JSON of each thermostat, by serial number.

        Raises
        ------
            OJMicrolineResultsError: The API reported an error, or its answer
                is not what the API is known to return.

        """
        data = await self._fetch_thermostats()
        try:
            items = self.thermostat_items(data)
            return {str(item["SerialNumber"]): item for item in items}
        except (AttributeError, KeyError, TypeError) as error:
            # The answer itself stays out of the error: it may hold the email
            # address of the account, and an error ends up in logs.
            msg = "The API returned thermostats in a form that is not understood."
            raise OJMicrolineResultsError(msg) from error

    async def _fetch_thermostats(self) -> Any:
        """Ask the API for the thermostats and return its answer as it is."""
        return await self.request(
            self.get_thermostats_path,
            method=hdrs.METH_GET,
            params={"sessionid": self._session_id, **self.get_thermostats_params()},
        )

    def parse_energy_usage_response(self, data: Any) -> list[float]:
        """Parse an HTTP response containing energy usage data."""
        raise NotImplementedError

    def update_regulation_mode_params(self, thermostat: Thermostat) -> dict[str, Any]:
        """Compute additional query string params for posting to the update path."""
        raise NotImplementedError

    def update_regulation_mode_body(
        self,
        thermostat: Thermostat,
        regulation_mode: int,
        temperature: int | None,
        duration: int,
    ) -> dict[str, Any]:
        """Compute HTTP body parameters used when posting to the update path."""
        raise NotImplementedError

    def parse_update_regulation_mode_response(self, data: Any) -> bool:
        """Parse the HTTP response received after updating the regulation mode."""
        raise NotImplementedError

    async def login(self) -> None:
        """Get a valid session to do requests with the OJ Microline API.

        Raises
        ------
            OJMicrolineAuthError: An error occurred while authenticating.

        """
        self._session_calls_left -= 1
        if self._session_calls_left < 0 or self._session_id is None:
            data = await self.request(
                self.login_path,
                method=hdrs.METH_POST,
                body=self.login_body(),
            )

            if data["ErrorCode"] == 1:
                msg = "Unable to create session, wrong username, password, API key or customer ID provided."  # noqa: E501
                raise OJMicrolineAuthError(msg)

            self._session_calls_left = self._session_calls
            self._session_id = data["SessionId"]

    def invalidate_session(self) -> None:
        """Forget the current session, so the next login creates a new one."""
        self._session_id = None
        self._session_calls_left = 0

    async def get_thermostats(self) -> list[Thermostat]:
        """Get all the thermostats.

        Returns
        -------
            A list of Thermostats objects.

        """
        data = await self._fetch_thermostats()
        thermostats = self.parse_thermostats_response(data)

        for thermostat in thermostats:
            thermostat.energy = await self.get_energy_usage(thermostat)

        return thermostats

    async def get_energy_usage(self, resource: Thermostat) -> list[float]:
        """Get the energy usage for the provided thermostat."""
        date_tomorrow = (datetime.now(tz=UTC) + timedelta(days=1)).strftime("%Y-%m-%d")

        data = await self.request(
            self.get_energy_usage_path,
            method=hdrs.METH_POST,
            params={
                "sessionid": self._session_id,
            },
            body={
                **self.get_thermostats_params(),
                "ThermostatID": resource.serial_number,
                "ViewType": 2,
                "DateTime": date_tomorrow,
                "History": 0,
            },
        )

        return self.parse_energy_usage_response(data)

    async def set_regulation_mode(
        self,
        resource: Thermostat,
        regulation_mode: int,
        temperature: int | None,
        duration: int,
    ) -> bool:
        """Set the regulation mode."""
        data = await self.request(
            self.update_regulation_mode_path,
            method=hdrs.METH_POST,
            params={
                "sessionid": self._session_id,
                **self.update_regulation_mode_params(resource),
            },
            body=self.update_regulation_mode_body(
                resource,
                regulation_mode,
                temperature,
                duration,
            ),
        )

        if not self.parse_update_regulation_mode_response(data):
            msg = "Unable to set preset mode."
            raise OJMicrolineError(msg)

        return True

    async def get_notifications(self) -> list[Thermostat]:
        """Wait for the next push notification; not supported by default."""
        msg = "The API does not support push notifications."
        raise OJMicrolineError(msg)


@dataclass
class OJMicroline:
    """Main class for handling data from OJ Microline API."""

    __api: OJMicrolineAPI

    __request_timeout: float = 30.0
    __http_session: ClientSession | None = None
    __close_http_session: bool = False
    __listeners: list[Listener] = field(default_factory=list)
    __notification_task: asyncio.Task[None] | None = None

    def __init__(
        self, api: OJMicrolineAPI, session: ClientSession | None = None
    ) -> None:
        """Create a new OJMicroline instance.

        Args:
        ----
            api: An object that specifies how to interact with the API.
            session: The session to use, or a new session will be created.

        """
        self.__api = api
        self.__api.request = self._request
        self.__http_session = session
        self.__listeners = []
        self.__notification_task = None

    async def _request(  # noqa: PLR0913  # pylint: disable=too-many-arguments,too-many-locals
        self,
        uri: str,
        *,
        method: str = hdrs.METH_GET,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        form: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        request_timeout: float | None = None,
        host: str | None = None,
    ) -> Any:
        """Handle a request to the OJ Microline API.

        Args:
        ----
            uri: Request URI, without '/', for example, 'status'
            method: HTTP method to use, for example, 'GET'
            params: Extra options to improve or limit the response.
            body: Data can be used in a POST and PATCH request.
            form: Form fields, sent URL-encoded instead of a JSON body.
            headers: Additional HTTP headers to include.
            request_timeout: Timeout in seconds, overriding the default.
            host: The host to send the request to, instead of the API host.

        Returns:
        -------
            A Python dictionary (text) with the response from
            the API.

        Raises:
        ------
            OJMicrolineTimeoutError: A timeout occurred.
            OJMicrolineConnectionError: An error occurred.
            OJMicrolineError: Received an unexpected response from the API.

        """
        try:
            if self.__http_session is None:
                self.__http_session = ClientSession()
                self.__close_http_session = True

            url = URL.build(
                scheme="https", host=host or self.__api.host, path="/"
            ).join(URL(uri))

            request_headers = {
                "Content-Type": "application/x-www-form-urlencoded"
                if form is not None
                else "application/json; charset=utf-8",
                "Accept": "application/json",
            }
            if headers:
                request_headers.update(headers)

            if request_timeout is None:
                request_timeout = self.__request_timeout

            async with asyncio.timeout(request_timeout):
                response = await self.__http_session.request(
                    method,
                    url,
                    params=params,
                    headers=request_headers,
                    json=body,
                    data=form,
                    ssl=True,
                )
                response.raise_for_status()
        except TimeoutError as exception:
            msg = "Timeout occurred while connecting to the OJ Microline API."
            raise OJMicrolineTimeoutError(msg) from exception
        except ClientResponseError as exception:
            if exception.status == HTTPStatus.UNAUTHORIZED:
                msg = "The OJ Microline API rejected the session (HTTP 401)."
                raise OJMicrolineUnauthorizedError(msg) from exception
            msg = f"The OJ Microline API responded with HTTP {exception.status}."
            raise OJMicrolineHTTPError(msg, exception.status) from exception
        except (ClientError, socket.gaierror) as exception:
            msg = "Error occurred while communicating with the OJ Microline API."
            raise OJMicrolineConnectionError(msg) from exception

        content_type = response.headers.get("Content-Type", "")
        if not any(item in content_type for item in ["application/json"]):
            # The answer itself stays out of the error, which ends up in logs.
            msg = (
                "Unexpected content type response from the OJ Microline API: "
                f"{content_type!r}"
            )
            raise OJMicrolineError(msg)

        return json.loads(await response.text())

    async def login(self) -> None:
        """Log in to the OJ Microline API.

        Raises
        ------
            OJMicrolineAuthError: An error occurred while authenticating.

        """
        await self.__api.login()

    async def _with_session(self, call: Callable[[], Awaitable[_T]]) -> _T:
        """Log in and run the call, logging in again once if the session expired.

        The API can invalidate a session or access token before it is due to
        expire. A request then fails with HTTP 401; a fresh login fixes that.

        Args:
        ----
            call: The API call to run.

        Returns:
        -------
            The result of the call.

        """
        await self.login()
        try:
            return await call()
        except OJMicrolineUnauthorizedError:
            _LOGGER.debug("The OJ Microline API rejected the session, logging in again")
            self.__api.invalidate_session()
            await self.login()
            return await call()

    async def get_thermostats(self) -> list[Thermostat]:
        """Get all the thermostats.

        Returns
        -------
            A list of Thermostats objects.

        """
        return await self._with_session(self.__api.get_thermostats)

    async def get_energy_usage(self, resource: Thermostat) -> list[float]:
        """Get the energy usage.

        Get the energy usage for the provided thermostat.

        Args:
        ----
            resource: The Thermostat model.

        Returns:
        -------
            A list with the energy usage for the current day and the six previous days.

        Raises:
        ------
            OJMicrolineError: An error occurred while fetching the energy usage.

        """
        return await self._with_session(lambda: self.__api.get_energy_usage(resource))

    async def set_regulation_mode(
        self,
        resource: Thermostat,
        regulation_mode: int,
        temperature: int | None = None,
        duration: int = COMFORT_DURATION,
    ) -> bool:
        """Set the regulation mode.

        Set the provided thermostat to a given preset mode and
        temperature. The input can be a Thermostat model
        or a string containing the serial number.

        Args:
        ----
            resource: The Thermostat model.
            regulation_mode: The mode to set the thermostat to.
            temperature: The temperature to set or None.
            duration: The duration in minutes to set the temperature
                      for (comfort mode only), defaults to 4 hours.

        Returns:
        -------
            True if it succeeded.

        Raises:
        ------
            OJMicrolineError: An error occurred while setting the regulation mode.

        """
        return await self._with_session(
            lambda: self.__api.set_regulation_mode(
                resource, regulation_mode, temperature, duration
            )
        )

    def _wd5_api(self) -> WD5API:
        """Return the WD5 API, for what only the WD5 series supports."""
        # wd5 imports this module, so it cannot be imported at the top.
        from .wd5 import WD5API  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

        if not isinstance(self.__api, WD5API):
            msg = "This is only supported on WD5-series thermostats."
            raise OJMicrolineError(msg)
        return self.__api

    async def set_thermostat_regulation_mode(
        self,
        resource: Thermostat,
        regulation_mode: int,
        temperature: int | None = None,
        duration: int = COMFORT_DURATION,
    ) -> bool:
        """Set the regulation mode of one thermostat, leaving its group alone.

        `set_regulation_mode()` changes every thermostat of the group; this
        changes only the given one. WD5 series only.

        The cloud keeps a mode per group, so the next change of the group
        (`set_regulation_mode()`, or the app) sets this thermostat again. The
        request also sends the name and vacation of the thermostat, so pass
        one that was just read.

        Args:
        ----
            resource: The Thermostat model.
            regulation_mode: The mode to set the thermostat to.
            temperature: The temperature to set or None.
            duration: The duration in minutes of the comfort mode.

        Returns:
        -------
            True if it succeeded.

        Raises:
        ------
            OJMicrolineError: The API refused the update, or the series does
                not support it.

        """
        api = self._wd5_api()
        return await self._with_session(
            lambda: api.set_thermostat_regulation_mode(
                resource, regulation_mode, temperature, duration
            )
        )

    async def flash_thermostat(self, resource: Thermostat, seconds: int = 10) -> bool:
        """Make a thermostat flash, to tell it apart from the others.

        WD5 series only.

        Args:
        ----
            resource: The Thermostat model.
            seconds: How long it flashes.

        Returns:
        -------
            True if it succeeded.

        Raises:
        ------
            OJMicrolineError: The API refused the request, or the series does
                not support it.

        """
        api = self._wd5_api()
        return await self._with_session(lambda: api.flash_thermostat(resource, seconds))

    def subscribe(self, listener: Listener) -> Callable[[], None]:
        """Subscribe to push notifications about thermostat changes.

        The listener is called with an updated Thermostat whenever the API
        reports a change. The first subscription starts a background task
        that waits for notifications; it stops when the last subscription is
        removed or the client is closed. Failed requests are retried with an
        increasing delay. Must be called from within a running event loop.

        Args:
        ----
            listener: A function or coroutine function accepting a Thermostat.

        Returns:
        -------
            A function that removes the subscription.

        Raises:
        ------
            OJMicrolineError: The API does not support push notifications.

        """
        if not self.__api.supports_notifications:
            msg = "The API does not support push notifications."
            raise OJMicrolineError(msg)

        self.__listeners.append(listener)
        if self.__notification_task is None:
            self.__notification_task = asyncio.create_task(self._notification_loop())

        def unsubscribe() -> None:
            if listener in self.__listeners:
                self.__listeners.remove(listener)
            if not self.__listeners:
                self._stop_notifications()

        return unsubscribe

    def _stop_notifications(self) -> asyncio.Task[None] | None:
        """Cancel the notification task, returning it so it can be awaited."""
        task = self.__notification_task
        self.__notification_task = None
        if task is not None:
            task.cancel()
        return task

    async def _notification_loop(self) -> None:
        """Wait for notifications and dispatch them to listeners, forever."""
        delay = NOTIFICATION_RETRY_DELAY
        while True:
            try:
                await self.login()
                thermostats = await self.__api.get_notifications()
            except Exception as exception:  # pylint: disable=broad-exception-caught
                if isinstance(exception, OJMicrolineUnauthorizedError):
                    self.__api.invalidate_session()
                _LOGGER.warning(
                    "Waiting for notifications failed, retrying in %.0f seconds",
                    delay,
                    exc_info=True,
                )
                await asyncio.sleep(delay)
                delay = min(delay * 2, NOTIFICATION_MAX_RETRY_DELAY)
                continue

            delay = NOTIFICATION_RETRY_DELAY
            for thermostat in thermostats:
                await self._notify_listeners(thermostat)

    async def _notify_listeners(self, thermostat: Thermostat) -> None:
        """Call every listener with the thermostat, isolating failures."""
        for listener in list(self.__listeners):
            try:
                result = listener(thermostat)
                if inspect.isawaitable(result):
                    await result
            except Exception:  # pylint: disable=broad-exception-caught
                _LOGGER.exception("Error in notification listener")

    async def close(self) -> None:
        """Close open client session and stop waiting for notifications."""
        task = self._stop_notifications()
        if task is not None:
            with suppress(asyncio.CancelledError):
                await task

        if self.__http_session and self.__close_http_session:
            self.__close_http_session = False
            await self.__http_session.close()

    async def __aenter__(self) -> Self:
        """Async enter.

        Returns
        -------
            The API object.

        """
        return self

    async def __aexit__(self, *_exc_info: object) -> None:
        """Async exit.

        Args:
        ----
            _exc_info: Exec type.

        """
        await self.close()
