# Smart water meter and valving control system

Python controller for a pulse-output water meter plus an automated shut-off valve.
Runs on a Raspberry Pi (GPIO) or entirely in simulation on any computer.

## What it does

- Counts flow-sensor pulses into litres, a lifetime totaliser and a smoothed flow rate.
- Bills with a tiered tariff in `Decimal`, either **prepaid** (balance falls, valve closes at zero, reopens on top-up) or **postpaid** (monthly usage and cost, optional monthly quota).
- Detects bursts, continuous leaks, night flow, and flow through a valve that reports closed.
- Drives a motorised valve (open/close relays and limit switches, timeout fault) or a normally-closed solenoid.
- Takes remote commands (`open`, `close`, `ack`, `topup`, `status`) over HTTP or MQTT, each signed with HMAC and protected against replay.
- Keeps credit, totaliser, valve intent and latched alarms in SQLite, so a reboot cannot reopen a valve that was shut for a burst.

## Run it

    python3 -m unittest discover -s tests          # 15 tests
    python3 -m watermeter simulate --scenario burst # normal | leak | burst | prepaid | closed-leak | jam
    WATERMETER_SECRET='long-random-secret' python3 -m watermeter run --config config.example.json

Hardware needs `pip install gpiozero` (and `paho-mqtt` for MQTT). `deploy/watermeter.service` is a systemd unit.

## Safety behaviour

| Condition | Action |
|---|---|
| Burst: flow at or above `burst_lpm` for `burst_s` | Close and **latch**. Needs `ack`, then `open`. |
| Continuous leak: no pause for `leak_minutes` | Alert only by default. `leak_shutoff: true` closes and latches. |
| Night flow | Alert only |
| Prepaid balance at or below 0, or monthly quota reached | Close; reopen automatically when credit or a new month arrives |
| Valve misses its limit switch within `travel_timeout_s` | `valve_fault`, latched. The valve cannot stop water, so this must page someone. |
| Flow with the valve reporting closed | `flow_when_closed` alarm |

Continuous-leak shutoff is off by default because a hose or irrigation can run for hours legitimately. Tune thresholds per site.

## Wiring notes (please read before connecting mains-powered parts)

- YF-S201-style sensors output 5 V. Use a level shifter or divider into the 3.3 V GPIO pin. Calibrate `pulses_per_litre` against a measured volume, and note that such sensors read poorly below about 1 L/min.
- Drive valve motors through a relay pair or H-bridge that cannot short when both inputs are on; the software interlock is a second layer, not the only one. Add flyback diodes on coils.
- Wire limit switches to GND (the code uses pull-ups).
- If the process dies, the pins release and the relays de-energise: a motor valve stays where it was, a normally-closed solenoid closes. Pick the valve type that suits your failure preference.
- This is not a legally approved billing meter. Use a certified meter where regulation requires one.

## Remote commands

Each command is `{"cmd","args","ts","nonce","sig"}`, where `sig` is HMAC-SHA256 over `cmd|canonical-json(args)|ts|nonce`. See `watermeter/remote.py` (`sign`). The device clock must be within `auth_window_s` of the sender. Top-ups need a unique `ref`, for example the M-Pesa receipt, so a retried payment callback cannot credit twice. `GET /status` is unauthenticated and read-only, so keep it on localhost or behind TLS.

## Known limits

- The MQTT bridge has not been tested against a broker, and the GPIO drivers have not been run on real hardware. Only the simulation and the API are tested.
- Balance is saved at every top-up and valve decision and otherwise every `save_interval_s` (30 s). A power cut can lose up to that much consumption.
- No local button or display yet; the device has no manual override apart from the API.
