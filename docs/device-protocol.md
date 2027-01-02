# Device protocol of WG4-series and WD5-series thermostats

Maintainer notes on how a thermostat talks to OJ's device gateway, as
implemented in [`ojmicroline_thermostat/gateway`](../ojmicroline_thermostat/gateway).
There is no published specification. Most of this document is about the WG4
series; the [WD5 series](#wd5-series) has its own section at the end.

The WG4 field numbers are as observed by
[peskyAdmin/schluter-local](https://github.com/peskyAdmin/schluter-local)
(MIT), whose protocol notes this document is adapted from. The tests in
[`tests/test_gateway_wg4.py`](../tests/test_gateway_wg4.py) pin the behaviour
with frames captured from real thermostats.

This library has run against one real WG4 thermostat, with firmware 1012M201,
on 13 and 14 November 2026 (the reports are in
[pull request 478 of the Home Assistant integration](https://github.com/robbinjanssen/home-assistant-ojmicroline-thermostat/pull/478)).
What that showed is marked as seen. A point marked as reported comes from the
same thermostat, but from its owner's own gateway and captures.

Seen to work: the TLS connection with a self-signed certificate, the relay,
recording the profile, a change through the cloud arriving as a command,
answering the thermostat locally, answering it locally while OJ's gateway was
unreachable, and relaying it again once OJ's gateway was back.

Reported on 20 November by a second user, for three UWG4 thermostats with
firmware 1012M204 and 1012M202 in relay mode: with all internet traffic of
the thermostats blocked, so that only the relay reached OJ's gateway, the
vendor's app, the gateway and the thermostat itself each set a thermostat,
and each showed what another had changed.

On 13 November the thermostat acknowledged the commands of this gateway 13
to 33 seconds after they were sent, which was too late for the gateway. On 14
November it acknowledged 15 of the same commands within 0.8 to 2.5 seconds,
relayed and answered locally. Why is an [open question](#open-questions).

## Transport

- The thermostat connects to `na-thermos.ojelectronics.com` on TCP port 9533
  with TLS 1.2. It does not check the certificate of the server. Seen: it
  negotiates AES256-SHA256.
- Seen: a thermostat whose login is not answered connects again every 7.6
  seconds. An answer that came 3.6 seconds after it connected was too late,
  one after 0.4 seconds was in time.
- Seen: a heartbeat that is not acknowledged is sent again after 5 seconds
  with the next sequence number. Five seconds after the fourth, the
  thermostat closes the connection and connects again. Seen on 14 November
  when OJ's gateway stopped answering: the gateway then answered the new
  connection locally within 3 seconds.
- OJ's gateway presents a self-signed certificate. `WG4_NORTH_AMERICA` holds
  its SHA-256 fingerprint, read on 9 November 2026 from a certificate that is
  valid until 2114.
- A frame is the byte `0x08`, the length of the message as a varint, and a
  protobuf message.
- Field 1 of a message is a sequence number. An acknowledgement repeats that
  number with field 3 set to 1. See [Sequence numbers](#sequence-numbers).
- Field 5 is 1 on most messages in both directions. What it means is not
  known.
- A thermostat keeps the connection it has when the DNS record changes. It
  looks the name up again when it connects anew. Reported: switching the
  thermostat off and on is the reliable way to get there, and a factory reset
  is not needed.

## From the thermostat

| Message | Meaning | Answer of the gateway |
| --- | --- | --- |
| Has field 6 | Login. 6.1 is the email address of the account, 6.2 the serial number, 6.3 a number that is not used | Acknowledgement with 4 = 1 and 12 = {1: server time} |
| 2 = 6 | Upload of the schedule and settings | Acknowledgement, then the support answer (field 18) |
| 2 = 4 | Full upload after login: 7 device info, 8 schedule, 9 state | Acknowledgement, then the configuration answer (field 10) |
| Field 9, no field 2 | Someone changed the thermostat at the wall | Acknowledgement |
| Field 7, no field 2 | The device info changed | Acknowledgement |
| Field 15 | Heartbeat, about once a minute: 15.1 the floor temperature in 1/100 °C, 15.2 heating (1 or 0) | Acknowledgement |
| Fields 1 and 3 only | The thermostat acknowledges a message it received | Nothing |

The gateway requires the login as the first message, within 30 seconds, and
closes the connection on a second login. A thermostat that stays silent for
100 seconds is disconnected: a heartbeat that is 40 seconds late. Nothing
tells sooner that a connection is gone when the thermostat loses power or
its network, because it only speaks once a minute. Seen on an OWD5: its
heartbeats came 59.8 seconds apart, also in a minute in which it took in a
command only after 9 seconds.

When a thermostat connects again, its old connection is dead, and the
gateway drops it at once. Closing it politely would wait up to 30 seconds
for the thermostat to end TLS too, which a dead connection never does. Seen
in issue 511 of the integration, on a UWG4 with firmware 1012P201 that
connected again every minute: the old connections then ended 30 seconds
after each new login, with a timeout that was logged as a connection that
went quiet.

A connection that drops about every minute and a half can be the network's
doing. Seen in the same issue: of the heartbeats the thermostat sent, only
those within 38 seconds after the login arrived. From about 39 seconds on
they were lost, all four attempts, after which the thermostat connected
again; what the gateway sent still arrived. The machine with the gateway also
had an address in the VLAN of the thermostat, so its answers went there
directly and the firewall between the two saw only one direction. Without
that address the connection was stable. A TCP keepalive after every 15 silent
seconds, in 3.12.2b1, made no difference, so the gateway does not send one.

## Sequence numbers

Each side numbers the messages it starts, and an acknowledgement repeats the
number of the message it answers.

Seen on three connections: the acknowledgements of OJ's gateway carry the
thermostat's numbers, which were above 5800 and go on from one connection to
the next. OJ's gateway counts its own messages from 0 on every connection:
the support answer is 0 and the configuration answer 1. Reported from the log
of the same test: its commands went on from 2, and it sent a command again,
with the next number, while the thermostat had not acknowledged the one
before.

So on a connection that lasts long enough, the numbers of OJ's gateway reach
those of this gateway, which start at 101. That is why an acknowledgement is
matched by the order in which the messages were sent, see
[Commands to the thermostat](#commands-to-the-thermostat).

## State (field 9)

- 9.1: the time of the change, in seconds since 2000-01-01 UTC.
- 9.2: the regulation mode. 1 schedule, 2 temporary hold, 3 permanent hold,
  4 vacation. These are the `RegulationMode` values of the cloud API.
- 9.4: the temporary hold. 9.4.1 is its setpoint in 1/200 °C, which is
  `ComfortTemperature` in the cloud API (there in 1/100 °C). 9.4.2 is the end
  time of the hold.
- 9.5: the permanent hold. 9.5.1 is its setpoint in 1/200 °C, which is
  `ManualTemperature` in the cloud API.
- The thermostat keeps both setpoints all the time and uses the one of the
  current mode.
- 9.3 and 9.6 are not interpreted.
- Device info 7.2 is the room name. 7.9 is the setpoint the thermostat is
  aiming for right now, in any mode. It is the only place where the current
  setpoint of the schedule shows up.

## Schedule (field 8)

Reported, in [issue 480 of the integration](https://github.com/robbinjanssen/home-assistant-ojmicroline-thermostat/issues/480),
for one thermostat with firmware 1012M201; not seen by this library yet.

- 8.1 is the time of the change, in seconds since 2000-01-01 UTC, and 8.2 the
  week, which has a day in every field 1.
- A day is {1 its number, 1 for Monday to 7 for Sunday; 2 an event, once per
  event}.
- An event is {1 the clock: 1 hour, 2 minute, 3 second; 2 the temperature;
  3 whether it is active}. The thermostat writes every field, also one that
  is 0.
- The thermostat that was looked at has six events (places) a day, of which
  the first is always active. An event that is switched off keeps its time
  and temperature.
- The temperatures are in 1/100 °C, unlike the setpoints of a hold. The
  `Schedules` field of the cloud API has the same days and events, with the
  temperature as `TempFloor`.
- A day has no event on the next day, as a WD5 day has: the last event of a
  day goes on until the first one of the next day.
- The WD5 series writes the schedule in the same layout, see
  [Schedule](#schedule) of that series. What the two share is in
  [`gateway/schedule.py`](../ojmicroline_thermostat/gateway/schedule.py).

The gateway reports the schedule as the `Schedules` field of the cloud API. A
schedule that is not seven days of six events each is not reported, and still
passed back as the thermostat sent it.

### Changing the schedule

A schedule goes to the thermostat in a command: 8 the changed schedule with a
new 8.1, and 9 the thermostat's own state with a new 9.1, so mode and
setpoints stay. Only the fields of the days that change are written. The
events go into the places of a day in order, the first into the first place;
of the other places, one with the same time is chosen first, then one that is
active. The places that are left over are switched off. The command starts
from what OJ's gateway has under way, like any command.

Reported: the thermostat acknowledges a changed schedule without uploading it
again, and the change shows in the upload after it connects anew; that took
about a minute. So once the thermostat accepts the command, the gateway
closes its connection, before any other command can be sent on it, and
compares the active events of the days that changed with the full upload on
the next connection; what a place that is switched off holds does not count.
It waits 90 seconds for that upload. A command that is accepted after the
caller stopped waiting leaves the connection open, as another command may be
on it by then.
While relayed, that upload reaches OJ's gateway too, which is how the cloud
would learn of the change; whether the vendor's app then shows it has not
been tried.

## Commands to the thermostat

A command has the shape of a change: field 1 the sequence number, 5 = 1, 8 the
thermostat's own last schedule, and 9 the state it has to take over. That
state is the thermostat's last state with a new time and the new mode. The
setpoint of a hold goes into the field of that hold: 9.5.1 for a permanent
hold, 9.4.1 for a temporary one. Written to the other hold's field, the
thermostat switches mode but keeps the old setpoint.

The gateway changes those fields in the encoded state itself, so every other
byte goes back as the thermostat sent it. It sends one command at a time per
thermostat and waits 40 seconds for the acknowledgement. Its sequence numbers
start at 101, and skip a number that a message of OJ's gateway is still
waiting on.

The thermostat acknowledges in the order it received. The gateway keeps what
it sent the thermostat and what OJ's gateway sent, in that order, and gives
an acknowledgement to the oldest message with its number. Once the thermostat
accepts a command, the state of that command is the basis for the next one and
is reported as the new state. A command of OJ's gateway counts the same way,
once the thermostat accepted it: the thermostat answers in the order in which
it took the states over, so the last one that was accepted is the one it
holds. A command of the gateway that is built while one of OJ's gateway is
still on its way starts from that one, because the thermostat takes it over
first; built on what the thermostat confirmed so far, it would undo a change
made in the vendor's app a moment before. That also holds for an
acknowledgement that
comes after the 40 seconds: the caller got an error by then, but the
thermostat did change. After 60 seconds a command without an answer counts as
lost, and so does one whose 40 seconds are over once OJ's gateway sends a
message with its number. Its number then cannot take the answer to a later
message.

The answers the gateway repeats from a profile keep the numbers OJ's gateway
gave them. The gateway keeps them among what the thermostat has to answer, as
it does for the messages of OJ's gateway.

A command is only sent to a thermostat that is connected and has uploaded its
state. It is never kept for later.

The local link cannot start a temporary hold with an end time, or a vacation.

### Late acknowledgements

Seen on 17 November, on an OWD5 thermostat in local mode: a command was
acknowledged 12.3 seconds after it was sent. At the 10 seconds the gateway
waited then, the TCP connection had one segment that the thermostat had not
acknowledged, sent again 10 times, and the last acknowledgement of the
thermostat was 27 seconds old, with a round trip of 105 ms. So for about
half a minute the thermostat took in nothing at all, not even at the TCP
level, while the network was fine. Two other commands were acknowledged after
5.6 and 0.6 seconds. The router of that tester names the thermostat's Wi-Fi
module HF-LPB100. A Wi-Fi module that saves power by not listening for a
while fits all of this. The gateway therefore waits 40 seconds. Seen on 18
November on the same thermostat: a command sent 8 seconds before a heartbeat
was acknowledged right after that heartbeat, 8.8 seconds after it was sent.

## Relaying

In relay mode the gateway connects to OJ's gateway by IP address, because the
hostname now leads to the gateway itself. It compares the certificate with the
pinned fingerprint before it sends anything, and passes nothing on if they
differ. After that every frame goes on unchanged in both directions, with one
exception: the thermostat's acknowledgement of a command of the gateway is not
passed on, because OJ's gateway never sent that command. A message the gateway
cannot read goes on as well, so a firmware it does not know keeps its link to
OJ's gateway.

A change made in the vendor's app reaches the thermostat as a command of OJ's
gateway, in the shape described above. The gateway reports it as the new
state once the thermostat accepted it.

The two answers that follow the uploads are recorded as the thermostat's
profile: the configuration answer is a message with field 10 and otherwise
only fields 1 and 5, the support answer one with field 18. The gateway repeats
exactly these frames when it answers the thermostat itself. Reported: the
thermostat accepted the two answers of the captured session when another
gateway repeated them.

If OJ's gateway cannot be reached or is not trusted, a thermostat with a
profile is answered locally. The same goes for a gateway that takes the
connection and then does not answer the login within 3 seconds, or hangs up:
relaying to it again would keep the thermostat from ever being answered. A
login without an answer only counts against that thermostat: OJ's gateway is
still tried for the others. The gateway then tries OJ's gateway every five
minutes, with the login of the thermostat, and disconnects the thermostat
once that login is answered, so the thermostat connects again and is relayed.
Seen: the thermostat connected again about 60 seconds after the gateway
closed its connection, and could not be reached in between. That is why a
gateway that connects and stays silent is not worth a reconnect. In issue 523
of the integration, an OWD5 with firmware 1013W220 was back after 48 seconds.

A thermostat that the gateway hung up on keeps counting as online for 90
seconds, so it does not show as offline each time OJ's gateway was away for a
moment. That holds for this reconnect, for one that reads back a schedule, and
when OJ's gateway hangs up during a relay. It takes no command meanwhile.

OJ's gateway gets 3 seconds to accept a connection, and 3 more to answer the
login. For five minutes after it could not be reached, showed a certificate
that does not match the pin, or left the login of a thermostat unanswered, a
thermostat with a profile is answered locally at once, without another
attempt. Seen: with a wait of 10 seconds on every new
connection, a thermostat was never answered while OJ's gateway was
unreachable, because it gives up on its login sooner than that.

### When OJ's gateway falls silent

Seen on 22 November 2026 by a tester, for two OWD5 thermostats with firmware
1013W220 in relay mode
([issue 485 of the integration](https://github.com/robbinjanssen/home-assistant-ojmicroline-thermostat/issues/485)):
a firewall rule that dropped the traffic to OJ's gateway left the open
connection silent, without a reset, and the gateway still reported OJ's
gateway as connected. The thermostats went from a report every minute to one
every 30 seconds, closed their connection after about 90 seconds and were
offline until they connected again, between 6 and 45 seconds later. Their
next login was then answered locally.

OJ's gateway answers every message of a thermostat that wants an answer. Seen
for the WD5 series, where every message with 4 = 1 was answered. For the WG4
series its acknowledgements were seen (see [Sequence numbers](#sequence-numbers)),
and a thermostat repeats a heartbeat that is not acknowledged; that every
kind of message is answered is assumed. So the gateway notes each such
message that it passes on, in the order it goes up, and matches an answer of
OJ's gateway with the oldest message that has its number. The numbers are the
thermostat's, which can equal those of OJ's gateway and this one, so they
are never matched by number alone. What went up before the message that was
answered counts as answered as well: OJ's gateway answers in order, and an
answer tells that it is there.

A message that stays unanswered for 6 seconds (WG4) or 20 seconds (WD5) tells
that OJ's gateway fell silent. The gateway then hangs up on OJ's gateway,
answers the messages it left unanswered as it would answer them locally, and
answers the thermostat locally from then on, on the same connection: the
thermostat stays connected. An answer of OJ's gateway that would still come
is not passed on, as the thermostat had its answer. This is logged as a
warning. As after a login that OJ's gateway did not answer, a new connection
of the thermostat is answered locally at once for five minutes, and the
gateway tries OJ's gateway every five minutes and disconnects the thermostat
once its login is answered, so it is relayed again. A WG4 thermostat without
a profile cannot be answered locally and stays relayed, as before; a warning
tells that too.

The limits stay below what the thermostat waits: a WG4 thermostat sends a
heartbeat that is not acknowledged again after 5 seconds, and closes the
connection 5 seconds after the fourth (see [Transport](#transport)). After 6
seconds the gateway answers the heartbeat and the one that was sent again. An
OWD5 thermostat sends its next report 30 seconds after one that was not
answered, so after 20 seconds the gateway answers it before that. OJ's
gateway usually answers within a fraction of a second; it once took 3.6
seconds to answer the login of a WG4 thermostat, which leaves the 6 seconds
of the WG4 series little room. A WG4 thermostat that is taken over while OJ's
gateway is there only loses the vendor's app until the next retry.

Not seen on a real thermostat, only with the fakes of the tests:

- the switch itself, for both series;
- whether a WG4 thermostat accepts the acknowledgement of a heartbeat that it
  already sent again with the next number, which it gets when the gateway
  answers both;
- that OJ's gateway answers the messages of a thermostat in the order they
  came, and answers every kind of message that wants an answer: one it
  never answers would make the gateway take the thermostat over while OJ's
  gateway is there, unless a later message is answered first;
- what OJ's cloud counts of the messages it left unanswered: they went up
  while the thermostat was relayed, so `on_usage` does not count them either.

### What the cloud makes of a command of the gateway

Reported on 18 November, for a WG4 thermostat with firmware 1012M201 in relay
mode: after the gateway set the manual mode at 65 °F, the reloaded website of
mythermostat.info showed "On Manual Permanently" at 65 °F, and a new session of
the cloud API read mode 3 with that setpoint. The WG4 cloud takes over the
state the thermostat reports, so a command of the gateway shows in the
vendor's website. The WD5 cloud does not, see [State and commands](#state-and-commands).

## Time

The gateway sends UTC as the server time, as OJ's gateway does. The thermostat
applies its own time zone.

## Open questions

These need a real thermostat to answer.

- Why does the thermostat acknowledge a command of this gateway so late?
  Seen: 13, 16.5 and 32 seconds after the command was sent, and once not
  within a minute. In that time nothing else the gateway sent was answered
  either: an acknowledgement of a heartbeat did not arrive, and OJ's gateway
  repeated its commands. Reported: the owner's own gateway sends the same
  command and gets its acknowledgement within 10 seconds. On 14 November the
  same commands were all acknowledged within 2.5 seconds. A WD5 thermostat
  showed the cause on 17 November, see
  [Late acknowledgements](#late-acknowledgements); whether a WG4 thermostat
  does the same is not confirmed.
- Does OJ's gateway send the configuration and support answers on every new
  connection? Seen: on each of three connections of a thermostat that was
  already set up.
- Does the configuration answer depend on settings a user can change? If it
  does, local mode repeats old settings at every reconnect.
- Do firmware updates use this connection?
- Which gateway host do thermostats of other brands and regions connect to?
- Does a thermostat notice that the gateway took it over from a silent OJ
  gateway? See [When OJ's gateway falls silent](#when-ojs-gateway-falls-silent).
- How does OJ's cloud count the energy usage of a WG4 thermostat? For the WD5
  series it is the minutes of heating times the load, see
  [WD5 series](#wd5-series). The library counts the reports of a WG4
  thermostat that OJ's gateway does not get the same way, with the load the
  cloud API tells. That has not been compared with the cloud or with a
  power meter.

## Not decoded yet

- Fault codes.
- Telemetry 15.4 to 15.7, and the device info fields 7.6, 7.7, 7.10, 7.11,
  7.13 and 7.14.

## WD5 series

The WD5 series (OWD5, MWD5) uses the same frames and the same TLS connection
with other fields. What is known comes from
[patricknitsch/ioBroker.schlueter-thermostat](https://github.com/patricknitsch/ioBroker.schlueter-thermostat)
(MIT), where it was worked out on an OWD5 thermostat with firmware 1013W220.
The module [`gateway/wd5.py`](../ojmicroline_thermostat/gateway/wd5.py) lists
every field, and [`tests/test_gateway_wd5.py`](../tests/test_gateway_wd5.py)
holds the captured frames.

This library ran against two OWD5 thermostats with firmware 1013W213, of an
account of the SWATT app, on 17 November 2026 in relay mode. What that showed
is marked as seen. The times below are local time (UTC+1); the gateway's
history writes UTC.

Seen:

- The thermostat negotiates TLS 1.2 with AES256-SHA256, as the WG4 series
  does. Both thermostats connected within 10 seconds of the gateway starting.
- OJ's gateway answers the login with 3 = 1, 4 = 1 and 12, and then asks for
  the full upload with sequence 0 and fields 4 and 10. The thermostat answers
  with device info, schedule and state (fields 7, 8 and 9).
- The thermostat numbers its messages on from one connection to the next,
  and from 1 again after it was switched off and on. OJ's gateway numbers
  its own commands from 1 on every connection.
- A heartbeat (field 6) comes about once a minute. OJ's gateway acknowledges
  every message with 3 = 1 and the server time in field 12.
- Commands of the gateway were acknowledged within 0.5 seconds, and the
  thermostat reported its new state to OJ's gateway right after.
- After the gateway closed the connections, because Home Assistant reloaded
  it, the thermostats connected again within 33 and 46 seconds.
- One thermostat reported an empty name in 7.2, while the cloud API named
  it. An empty name is therefore not reported.
- Whether the floor is heating is in 6.5 of the heartbeat, not in 6.4. On
  22 November 2026, in local mode, the heartbeats of one thermostat were laid
  next to the power its floor drew, on the power meter of the house. 6.5 was
  1 in the heartbeats while the floor drew 3.9 kW, 0 from the heartbeat after
  the relay switched off at the setpoint, and 1 again once it switched on:
  twelve heartbeats and two switches. 6.4 was 0 in all of them.
- The energy usage of the cloud API is a whole number of minutes times the
  load a thermostat reports in 7.17 (4010 W and 500 W here): every hourly
  value is a multiple of the load divided by 60. Over four hours it was
  6.68 kWh, where the power meter of the house measured about 6.7 kWh above
  the base load. The cloud appears to count the heartbeats in which the
  floor is heating; that was not seen. The floor itself drew between 3.9 and
  4.1 kW, with the mains voltage. The library counts the heartbeats that
  OJ's gateway does not get the same way, with the time between two
  heartbeats for the minute (`on_usage` of the API).

### Where the thermostat connects

A WD5 thermostat connects to port 9513 of a hostname that holds the customer
ID of its brand:

| Hostname | Brand | How it is known |
| --- | --- | --- |
| `owd5-r1099-thermostat.ojelectronics.com` | Customer 99, the SWATT app | Seen in the DNS requests of an OWD5 thermostat |
| `owd5-sl003-thermostat.ojelectronics.com` | Customer 3, Schlüter in Europe | Reported by the ioBroker adapter |
| `owd5-oj001-thermostat.ojelectronics.com` | Customer 1, the OJ Microline app (OWD5) | Seen in the DNS requests of an OWD5 thermostat |

On 14 and 16 November 2026 these names led to the same address, with one
certificate that is valid until 2044. The hostnames of other brands are not
known.

A brand's cloud API has a hostname of its own, such as
`owd5-sl003-app.ojelectronics.com`. That is the name the apps and this
library's `WD5API` use, not the one the thermostat looks for.

### Messages

Field 1 is the sequence number. An acknowledgement repeats it with field 3 set
to 1, and a message that wants an answer has field 4 set to 1.

| From the thermostat | Meaning | Answer of the gateway |
| --- | --- | --- |
| Field 5 | Login: the serial number, the device type, the firmware and the clock. It holds no email address | Acknowledgement with 4 = 1 and 12 = {1: server time}, then a request for the full upload: sequence 0, 4 = 1, 10 = {1: server time, 2: 1} |
| Field 6 | Heartbeat, about once a minute: the room and floor temperature in 1/100 °C, and in 6.5 whether the floor is heating | Acknowledgement with the server time |
| Field 7 | Device info: the name, the time zone in seconds, the load in W | Acknowledgement with the server time |
| Field 8 | The schedule, see [Schedule](#schedule) | Acknowledgement with the server time |
| Field 9 | The state, with only the fields that matter in its mode | Acknowledgement with the server time |
| Fields 1 and 3 | The thermostat acknowledges a message it received | Nothing |

Unlike the WG4 series, nothing has to be recorded before the gateway can
answer a thermostat itself: none of these answers depends on the thermostat.

### State and commands

The state is field 9: 9.1 the time of the change, 9.2 the regulation mode in
the codes of the cloud API, 9.3 the comfort hold {1 setpoint, 2 end}, 9.4
manual {1 setpoint}, 9.5 the vacation {1 enabled, 2 first day, 3 last day,
4 setpoint}, 9.6 boost {1 end} and 9.7 frost protection {1 setpoint}.
Setpoints are in 1/200 °C. Days and ends are in the local time of the
thermostat, and 1970-01-01 means that one is not set.

A command is a message with 4 = 1 and a complete state in field 9, which the
thermostat takes over as a whole. The thermostat itself only reports the part
of its state that matters in its mode, so that is no base for a command.

The gateway builds the base in three layers. It starts from what the
thermostat reported and what the cloud API knows of it. Over that goes the
last command the thermostat accepted on the connection, of OJ's gateway or of
the gateway itself, or one of OJ's gateway that is still on its way: a
command of OJ's gateway may leave parts out, which then come from the first
layer, and everything it does hold goes back byte for byte. Over that goes
what the thermostat reported since,
so a setpoint that was changed at the wall is not undone by the next command.
That includes the vacation: left out, a command would erase a vacation the
thermostat has stored. A setpoint that nobody knows becomes a default.

The gateway sets the schedule, comfort, manual, boost, eco and frost
protection modes. Reported as working on the OWD5 thermostat: the first five
and the vacation. Frost protection only changes 9.2 and keeps the setpoint in
9.7. Seen: a wall controller switched an OWD5 thermostat to frost protection,
and it reported `mode=6 frost-protection=5.00C`. So did a command of the
gateway, on 17 November, acknowledged within 0.4 seconds. This library
leaves the vacation to the cloud API.

Seen: the end of a comfort hold is the plain local time of the thermostat.
Comfort for 240 minutes, set by the gateway at 22:58:01, ended at 02:58:01.
Comfort for an hour, set in the app at 23:03, came from OJ's gateway with
the end 00:03:00. The thermostat reported both ends as it was sent them.

The cloud API has summer time in fields of its own, next to `TimeZone`:
`DaylightSaving`, the setting, and `DaylightSavingActive`. Whether the time
zone (7.3) includes summer time while it is on is not known, so
`WD5LocalAPI` lets the clock of the thermostat decide. The login holds that
clock (5.5), without its day; the gateway reports how far it is from UTC as
`ClockOffset` (`clock_offset()`). The end of a comfort hold or a boost uses
the time zone, or the time zone plus an hour, whichever the clock is within
two minutes of (`thermostat_time_zone()`). A clock that is neither, such as
one that was not set yet after a power cut, does not count; then the time
zone is taken to be the standard time, with an hour added while the cloud API
gives `DaylightSavingActive` true.

Seen: the login clock of an OWD5 was 06:14:51 in a capture of the ioBroker
adapter, an hour ahead of UTC in winter. Seen: two OWD5 thermostats of a
tester in Sydney reported 36000 (UTC+10) on 22 November, in the Australian
summer, with `DaylightSavingActive` false, and on 14 December the display of
one of them showed 11:12 at 12:12 local time: it keeps standard time all
year. The paper manual of a German MWD5 says summer time only works in
Europe and North America. Not seen: a thermostat with summer time on, so the
clock has not yet decided between the two on a real thermostat.

A heartbeat can hold a clock as well, 12 = {1 time, 2 time zone, 3 not
known}: 12.2 was 3600 in November, and an OWD5 logged by the ioBroker adapter
had 12.3 = 0. `describe()` shows 12.2 and 12.3, and the device info fields
7.6, 7.7, 7.10, 7.11, 7.13 and 7.14 when they hold a number, to find where a
thermostat itself tells that summer time is on.

Seen: the cloud does not take over a mode that the thermostat reports after a
command of the gateway. The gateway set a thermostat from comfort back to the
schedule, and the thermostat said so to OJ's gateway, which acknowledged it.
The app kept showing comfort, also after it was restarted. The cloud keeps
the mode of a group and only changes it itself. That is why `WD5LocalAPI`
sets a mode through the cloud while the gateway relays the thermostat, and
only sends it itself when the cloud does not reach the thermostat.

### Schedule

Reported in
[issue 500 of the integration](https://github.com/robbinjanssen/home-assistant-ojmicroline-thermostat/issues/500),
from a capture of an MWD5 thermostat (label MWD5-1999-SLC3, a Schlüter
DH E RT6/BW) with firmware 1013W220, of the Schlüter app in Europe, and
seen there with 2.7.0b1 of the integration (below). The command of OJ's
gateway in it, the factory schedule the thermostat uploaded before any
change, and an upload two weeks after the change are pinned in
[`tests/test_gateway_wd5_schedule.py`](../tests/test_gateway_wd5_schedule.py).

- Field 8 has the layout of the WG4 series: 8.1 the time of the change, 8.2
  the week with a day in every field 1 {1 its number, 1 for Monday to 7 for
  Sunday; 2 an event, once per place}, and 8.3, which was 0. An event is
  {1 the clock: 1 hour, 2 minute, 3 second; 2 the temperature in 1/100 °C;
  3 whether it is active; 4 whether it is on the next day}.
- The thermostat has six places a day. The active events are in the order
  of their times; a place that is switched off keeps its old time and
  temperature. After a change in the app the active events came first. The
  factory schedule has switched-off places between active ones: on Monday
  to Friday places 1, 2, 5 and 6 are active, and 3 and 4 not; on Saturday
  and Sunday places 1 and 6, and 2 to 5 hold 00:00 and 5.00 °C. The
  thermostat ran that schedule. The temperatures were what the app sent,
  such as 23.12 °C.
- When the owner saved a schedule in the app, OJ's gateway sent two
  commands within one second (from the factory schedule, the first is
  what `changed_schedule()` builds byte for byte): one with sequence 5, 4 = 1 and in field 8 the
  complete week, all seven days with all six places, and one with sequence 6
  and a complete state (field 9) in the schedule mode. The thermostat
  acknowledged both within two seconds. It did not upload the schedule again
  on that connection; every full upload after that, after a restart and after
  reconnects, held the new schedule place for place, with only 8.1 changed.
- Unlike the WG4 series, OJ's gateway sends every day, not only the days
  that change.

The gateway reports the schedule as the `Schedule` field of the cloud API
(`Days`, each with its `Events`: `ScheduleType` the place, `Clock`,
`Temperature`, `Active` and `EventIsOnNextDay`), from the uploads of the
thermostat and from a command of OJ's gateway once the thermostat accepted
it. `Thermostat.schedule` then holds what the thermostat has, in place of the
copy of the cloud, which gets old in local mode. A schedule that is not seven
days of six places is not reported, and still passed back as it came.

#### Changing the schedule

`WD5Gateway.set_schedule()` takes a schedule in the form of the cloud API
and sends the command of OJ's gateway: 4 = 1 and the complete week in field
8. Every place gets what is asked for it. The week is built on the schedule
the thermostat holds: what it uploaded or accepted last, or what OJ's gateway
has under way. Only the fields that change are written, so 8.3 and every
other byte that is not understood go back as they came, and 8.1 gets the
time of the change. Nothing is sent when nothing changes. Seen on the MWD5
of the capture, in local mode: six schedules sent this way were each
acknowledged within a second, and each was in the next full upload.

The gateway does not send a state after the schedule. The second command of
OJ's gateway is most likely the settings of the group, which the cloud API
replaces as a whole on every change of a group, the schedule included: one
held comfort 23.00 °C, the old vacation and frost protection 5.00 °C, while
the thermostat had reported the manual mode minutes before. A state sets the
mode, and with it a hold that is on ends: a schedule must not change the
mode. Seen on the MWD5: with OJ's two commands a thermostat in the manual
mode went to the schedule mode; with the schedule command of this gateway
alone it kept the manual mode. In the schedule mode, the thermostat follows
a new schedule right away: an event added for the current time set the
temperature the thermostat heated to after it connected again.

As for the WG4 series, the acknowledgement does not prove that the thermostat
kept the schedule. Once the thermostat accepted the command, the gateway
closes the connection, and compares the active events of every day, with the
flag for the next day, with the full upload of the next connection. It waits
90 seconds for that upload: seen on two OWD5 thermostats, they connected
again within 33 and 46 seconds after the gateway closed their connections,
and the MWD5 of the capture within 10 to 51 seconds; the full upload follows
the login right away.

What a schedule has to be (`check_schedule()` in
[`gateway/wd5.py`](../ojmicroline_thermostat/gateway/wd5.py)): seven days of
six places. The first event of a day is active and on that day; the active
events are on quarters of an hour, in the order of their times (one on the
next day after those of the day itself), and within the limits of the
thermostat. These are the rules of the vendor's apps as the integration
knows them. The apps also give every place a window of times, which the
library does not check (in the Schlüter app, the fourth of four events is
at 23:30 at the latest, and no event can be after midnight): whether the thermostat holds the windows itself is
not known. What a place that is switched off holds is not checked.

`WD5LocalAPI.set_schedule()` decides where a schedule goes as it does for a
mode. A thermostat on the gateway that the cloud does not reach, in local
mode or while OJ's gateway is unreachable, gets it from the gateway. A
thermostat that the gateway relays gets it through the cloud, which keeps
the schedule of a group as it keeps its mode, so the vendor's app shows it;
only when the cloud cannot be reached does the gateway send it to that
thermostat itself. Whether the cloud then takes over the schedule the
thermostat uploads to OJ's gateway on its next connection has not been
tried.

### Open questions

- The vacation and the boost on a real thermostat. Relay mode, local mode,
  and the schedule, comfort, manual, eco and frost protection modes have
  been seen.
- What 9.8 and 9.9 of the state mean; OJ's gateway sends 1 and 0. And what
  6.4, 6.6 and 6.7 of the heartbeat mean. The ioBroker adapter reads 6.4 as
  heating, and logged a heartbeat of a heating OWD5 with firmware 1013W220
  in which 6.4 and 6.5 were both 1. Seen: 6.4 was 0 in every heartbeat of
  three OWD5 thermostats, also while the floor of one was heating, and 6.6
  and 6.7 were 0.
- Summer time on a real thermostat. Not seen yet: `DaylightSavingActive`
  true, what the time zone of such a thermostat is, and whether its login
  clock shows summer time. A thermostat in Sydney does not put its clock
  forward. Not known: whether the cloud API still changes `DaylightSavingActive` for a
  thermostat in local mode, which it does not hear from, and which field of
  the thermostat tells it. A time zone west of UTC has not been seen either;
  it is read as a negative number.
- Which fields of a state OJ's gateway always sends. Its logged commands
  differ: one for the manual mode had no vacation and no boost.
- Which hostnames the thermostats of other brands connect to.
- Whether an OWD5 has the schedule of the MWD5 in the capture and takes a
  schedule command of this gateway, as the MWD5 does. Whether a place
  outside the windows of the app is refused.
- Whether the cloud takes over a schedule that the thermostat uploads after
  the gateway set it, as it does not take over a mode.
