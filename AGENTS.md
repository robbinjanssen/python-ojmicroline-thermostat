# AGENTS.md

Guidance for AI coding agents working on this repository. Human contributors:
see [CONTRIBUTING](CONTRIBUTING.md).

## Project

`ojmicroline-thermostat`: an asynchronous Python client for OJ Microline cloud
thermostats, published on PyPI. Its main consumer is the
[Home Assistant integration](https://github.com/robbinjanssen/home-assistant-ojmicroline-thermostat)
(same owner), which pins a released version; keep that integration in mind when
changing the public API.

```text
ojmicroline_thermostat/
  ojmicroline.py   OJMicroline client: HTTP requests, session retry, push
                   subscriptions; the OJMicrolineAPI protocol and
                   SessionOJMicrolineAPI base class
  wd5.py           WD5API: WD5 series (OWD5, MWD5), session API
  wg4.py           WG4API: WG4 series (UWG4, AWG4), session API, push long-poll
  local.py         LocalAPI: what the APIs for a local gateway share, with
                   the cloud API for what a thermostat does not report itself
  wg4_local.py     WG4LocalAPI: WG4 series on a local gateway
  wd5_local.py     WD5LocalAPI: WD5 series on a local gateway
  wg5.py           WG5API: WG5 series (UWG5), OAuth2 API
  gateway/         local device gateway, adapted from schluter-local (WG4) and
                   ioBroker.schlueter-thermostat (WD5), both MIT, see
                   gateway/LICENSE
    protobuf.py    wire format: varints, messages, frames
    server.py      DeviceGateway: listener, relay to OJ's gateway, commands;
                   what every series has in common
    wg4.py         the messages of the WG4 series
    wg4_gateway.py WG4Gateway: what a WG4 thermostat says and expects
    profile.py     DeviceProfile: the answers of OJ's gateway to repeat (WG4)
    wd5.py         the messages of the WD5 series
    wd5_gateway.py WD5Gateway: what a WD5 thermostat says and expects
    schedule.py    the weekly schedule (field 8), which both series share
  models/          Thermostat and Schedule dataclasses, parsed per series
  exceptions.py    public exceptions
  const.py         regulation modes and other constants
docs/              device-protocol.md: the protocol of the gateway
tests/             pytest tests with aresponses and JSON fixtures
```

## Commands

The project uses [uv](https://docs.astral.sh/uv/) and
[prek](https://github.com/j178/prek).

```sh
uv sync                        # create .venv with the dev tools
uv run prek install            # git hook running all checks on commit
uv run prek run --all-files    # Ruff, mypy, pylint, pytest, codespell, ...
uv run pytest                  # tests with coverage
uv build --no-sources          # build the wheel and sdist (uv_build)
```

Run all hooks and tests before committing. The hooks refuse commits to `main`;
work on a branch.

## Requirements

- Python 3.11 to 3.14; CI tests every version. Write code that runs on 3.11:
  no PEP 695 generics (`def f[T]`), use `TypeVar`. mypy and Ruff target 3.11.
- Runtime dependencies are only `aiohttp` and `yarl`. Do not import packages
  that are only development dependencies; `async_timeout` once broke clean
  installs that way, use `asyncio.timeout`.

## Conventions

- **Public API**: everything users need is exported from
  `ojmicroline_thermostat/__init__.py` and listed in `__all__`. Constructor
  arguments of the model APIs are public; `WD5API` keeps its positional
  arguments (`noqa: PLR0917`).
- **Model APIs** implement the `OJMicrolineAPI` protocol: `login()`,
  `invalidate_session()`, `get_thermostats()`, `get_energy_usage()`,
  `set_regulation_mode()`, `get_notifications()` and `supports_notifications`.
  Session-based APIs (WD5, WG4) derive from `SessionOJMicrolineAPI`.
- **HTTP**: all requests go through `OJMicroline._request` (the `request`
  attribute of an API), so the session passed to `OJMicroline` is used. It
  supports JSON bodies, form fields (`form=`) and another host (`host=`).
- **Errors**: HTTP 401 raises `OJMicrolineUnauthorizedError`; `OJMicroline`
  then invalidates the session, logs in again and retries once. Other HTTP
  errors raise `OJMicrolineConnectionError`, timeouts `OJMicrolineTimeoutError`,
  and wrong credentials `OJMicrolineAuthError`.
- **Temperatures** are integers in 1/100 °C.
- **Typing**: mypy runs in strict mode from `pyproject.toml`; there is no
  `mypy.ini`.
- **Gateway**: the protocol has no specification; `docs/device-protocol.md`
  lists what is known and what is not, and marks what was seen on a real
  thermostat. The WG4 gateway has run against four thermostats of two
  users: on the first one its commands were acknowledged too late in one
  test and in time in the next, for a reason that is not known. The WD5
  gateway has run against OWD5 thermostats of four testers, with the relay
  and in local mode. Neither is called experimental any more, which was the
  maintainer's choice. The README tells what the gateway ran against and
  what was never tried; do not present more than that as verified.
  - `DeviceGateway` knows no field of a series besides the sequence number
    and the acknowledgement. What differs per series goes into the hooks of
    its subclass, not into a check on the series.
  - A thermostat answers in the order it received. Match its answer through
    `_Link.unanswered`, never by number alone: OJ's gateway and this one can
    use the same number. Everything the thermostat has to answer goes in
    there before it is sent, also a frame repeated from a profile.
  - In relay mode a message that cannot be read still goes to OJ's gateway;
    only the gateway's own commands and their answers stay local.
  - A command takes effect when the thermostat accepts it, in the `accept`
    callback of `_send_command()`, also when that is after the caller's wait.
    The same holds for a message of OJ's gateway: what it changes is taken
    over in `_delivered()`, once the thermostat answered it. The thermostat
    answers in the order it received, so the two never overtake each other.
  - `_observe_upstream()` only looks at a message while it is passed on. It
    must not change what a command starts from, and it has to refuse
    (`ValueError`) everything `_delivered()` cannot take over.
  - A command is built on what the thermostat holds once it arrives: what
    it confirmed, with what OJ's gateway sent it and it did not answer yet
    (`_underway()`). Built on less, it undoes a change of the vendor's app.
  - Use `_command()` for a command, so there is one at a time per
    thermostat, and keep what a series knows of a thermostat in its own
    link class (`_new_link()`).
  - Describing a message for the log must never end a connection: `_log()`
    falls back to the field numbers.
  - A thermostat gives up on its login within seconds. Nothing between its
    login and the answer may wait on the network for long.
  - Change a field with `set_field()`, never by re-encoding a parsed message:
    every byte that is not understood goes back as the thermostat sent it.
  - A login holds the account's email address. Never log or store it;
    `describe()` is the only way a message reaches a log.
  - Report what happens on a connection with `WG4Gateway._event()`, which
    logs it and keeps it in `history` for a report from a real thermostat.
  - Nothing is sent to OJ's gateway before its certificate matched the pin.
  - A cloud failure must not stop or delay a thermostat on the gateway, which
    is why `LocalAPI.login()` does nothing.
  - A WD5 command is a complete state that the thermostat takes over as a
    whole. It starts from the last command the thermostat accepted, with
    what the thermostat reported since laid over it (`merged_state()`), and
    what that leaves out filled in from everything that is known
    (`completed_state()`). Anything less erases what the thermostat has
    stored, such as a vacation or a setpoint set at the wall.
  - In relay mode OJ's gateway has to answer the login within
    `UPSTREAM_TIMEOUT` (`_login_upstream()`). A gateway that connects and
    stays silent counts as unreachable for that thermostat, which is answered
    locally; the other thermostats are still tried. The retry sends the
    login too: a thermostat is only made to connect again for a gateway
    that answers it.
  - A thermostat the gateway hangs up on by itself connects again within a
    minute. Set `_Link.reconnecting` before doing so: it then stays online
    for `RECONNECT_TIMEOUT` instead of showing as offline each time.
    `is_reconnecting()` tells; it is not in `connected`, so its commands
    take the same route as those of a thermostat that is away.
  - After the login nothing else tells that OJ's gateway fell silent: its
    connection can stay open. Every message of a relayed thermostat that
    OJ's gateway answers (`_wants_answer()`) is noted in `_Link.awaiting`
    before it goes up, and an answer of OJ's gateway is matched with the
    oldest one with its number, never by number alone. One that stays
    unanswered for `_answer_timeout()` of the series makes `_fall_back()`
    hang up on OJ's gateway, answer what it left unanswered with
    `_reply()`, and serve the connection locally from then on: the
    thermostat must not notice. `_pass_down()` is cancelled before anything
    else, so a late answer of OJ's gateway never reaches the thermostat as
    a second one. A thermostat that cannot be answered locally (a WG4
    without a profile) stays relayed. The limit stays well below what a
    thermostat waits before it gives up on the connection; the way back is
    the retry of a login without an answer.
  - The WD5 cloud keeps the mode of a group and ignores the mode a
    thermostat reports, so `WD5LocalAPI` (`cloud_first`) sets a relayed
    thermostat through the cloud; `sets_on_gateway()` holds that rule. Only
    a cloud that cannot be reached falls back to the gateway
    (`cloud_unreachable()`: a connection error, a timeout, HTTP 5xx, 408
    or 429), never a refusal (`OJMicrolineHTTPError` with another 4xx).
    Only ask `cloud_unreachable()` about an error of the cloud API: a
    thermostat on the gateway that does not answer raises the same classes.
  - An error must not carry an answer of the cloud API: it may hold the
    account's email address, and errors end up in logs and diagnostics.
  - A snapshot only replaces the stored one when every thermostat in it can
    be parsed (`LocalAPI._check()`); a damaged one would be stored for good.
  - `on_snapshot` only fires for a change that lasts; list what changes by
    itself in `volatile_fields` of the series.
  - What a thermostat on the gateway measures only comes from the thermostat
    (`measured_fields`): the cloud does not hear from it in local mode, so
    what it answers is no measurement (a tester's sensors showed 0). Until
    the thermostat reports one, about a minute after it connected, the
    temperature is `None`.
  - The history is written in UTC. A command that timed out or was refused
    is also logged as a warning, so it shows without debug logging.
  - The WG4 schedule (field 8) is reported as `Schedules` of the cloud API,
    and only when it has seven days of six events; one that is not
    understood is left out, never refused, and passed back as it came. A
    schedule command changes only the days asked for (`set_repeated()`
    keeps the bytes of everything else). An acknowledgement does not prove
    the thermostat kept a schedule: `WG4Gateway.set_schedule()` closes the
    connection and compares the upload of the next one
    (`READBACK_TIMEOUT`), and raises `OJMicrolineUnconfirmedError` when it
    does not come. Temperatures of the schedule are in 1/100 °C on the
    wire, unlike setpoints. The layout and the read-back are shared with
    the WD5 series (`gateway/schedule.py`, `DeviceGateway._read_back()`).
  - The WD5 schedule (field 8) is reported as `Schedule` of the cloud API
    (`Days`, `Events` with `EventIsOnNextDay`), under the same rule. Unlike
    the WG4 series, a schedule command holds the complete week, as OJ's
    gateway sent it in the capture of issue 500, and no state, so the mode
    stays. Every place gets what is asked, written with `set_field()` on
    what the thermostat holds. It is read back like a WG4 schedule
    (`wd5_gateway.READBACK_TIMEOUT`). `WD5LocalAPI.set_schedule()` takes
    the schedule in the form of the cloud API and decides as for a mode:
    the gateway for a thermostat the cloud does not reach, `through_cloud`
    for any other, and the gateway again only when that cloud cannot be
    reached. Our command was never sent to a real WD5 thermostat.
  - Whether a WD5 floor is heating is in 6.5 of the heartbeat, not in 6.4:
    seen next to a power meter. OJ's cloud counts the energy usage from the
    reports it gets, as minutes of heating times the load. `on_usage` tells
    what the reports are worth that OJ's gateway does not get
    (`LocalAPI._count()`), so the two never count the same report. The load
    a thermostat knows was a few percent above what a power meter saw;
    `set_load()` counts with a load of the caller's own.
  - The end of a WD5 comfort hold or boost is in the clock of the
    thermostat. Whether its time zone (`TimeZone`, 7.3) includes summer time
    is not known, so the clock in its login (5.5, reported as `ClockOffset`)
    decides between the time zone and the time zone plus an hour
    (`thermostat_time_zone()`). Without a clock that matches one of them, the
    time zone is taken to be the standard time and an hour is added while
    `DaylightSavingActive` is true. No thermostat with summer time on has
    been seen, so do not present either as verified. `describe()` shows only the numbers of the fields that could tell it
    (`_INFO_CANDIDATES`, `_CLOCK_CANDIDATES`), never other fields of the
    device info: they may hold something about the owner.

## Tests

- Tests mock the API with `aresponses` and the JSON responses in
  `tests/fixtures/`. The Home Assistant integration copies these fixtures, so
  keep them realistic.
- Coverage is 100%; CI requires at least 90%. Add a test for every bug fix that
  fails without the fix.
- The gateway tests run a fake thermostat and a fake OJ gateway
  (`tests/gateway_fakes.py`) against a real `WG4Gateway` or `WD5Gateway`,
  over TLS on the loopback interface. `trustme` creates the certificates, as
  the hooks reject a committed private key. Timeouts are module constants in
  `gateway/server.py`, `gateway/wg4_gateway.py` (`READBACK_TIMEOUT`,
  `UPSTREAM_ANSWER_TIMEOUT`), `gateway/wd5_gateway.py` (`READBACK_TIMEOUT`,
  `UPSTREAM_ANSWER_TIMEOUT`) and `local.py`; shorten them with `monkeypatch`
  instead of sleeping.
- `config.py` (gitignored) holds real credentials for `test_output.py`, a
  manual script. Never commit it, and never print credentials or tokens.
  `test_output.py`'s import order depends on whether `config.py` exists, which
  is why `I001` is ignored for it in `pyproject.toml`.

## Pull requests and releases

- Every pull request needs one of these labels: `breaking-change`, `bugfix`,
  `hotfix`, `documentation`, `enhancement`, `refactor`, `performance`,
  `new-feature`, `maintenance`, `ci`, `dependencies`, `skip-changelog`.
- Release Drafter derives the next version from the labels. Publishing a GitHub
  release runs `release.yaml`, which sets the version from the tag
  (`uv version`), builds the package and publishes it to PyPI. The version in
  `pyproject.toml` stays `0.0.0`.
- Renovate keeps dependencies up to date and automerges minor and patch
  updates, and major updates of the development tools.
