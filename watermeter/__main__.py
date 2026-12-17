"""CLI:  python -m watermeter simulate --scenario burst
        python -m watermeter run --config config.json"""
from __future__ import annotations

import argparse
import os
import signal
import sys
import time
from datetime import datetime, timedelta, timezone

from .config import load_config
from .controller import Controller
from .drivers import build_drivers
from .drivers.sim import Scenario, local_ts
from .storage import Storage

SCENARIOS = ("normal", "leak", "burst", "prepaid", "closed-leak", "jam")


def _fmt(ts: float, off: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone(timedelta(hours=off))).strftime("%a %H:%M:%S")


def simulate(args) -> int:
    cfg = load_config(args.config)
    cfg.driver, cfg.db_path = "sim", ":memory:"
    off = cfg.utc_offset_hours
    t0 = local_ts(2026, 12, 16, 0, 0, off)
    now = [t0]
    clock = lambda: now[0]

    sc = Scenario(seed=args.seed, utc_offset_hours=off)
    at = lambda h: t0 + h * 3600
    if args.scenario == "leak":
        sc.add_leak(at(9), 1.2)                       # dripping fitting from 09:00
        cfg.leak.leak_shutoff = True
    elif args.scenario in ("burst", "jam"):
        sc.add_leak(at(10), 60.0)                     # pipe bursts at 10:00
    elif args.scenario == "closed-leak":
        sc.add_leak(at(8), 4.0, passes_closed_valve=True)
    if args.scenario == "prepaid":
        cfg.billing.initial_balance = "6"
    else:
        cfg.billing.initial_balance = "1000"

    sensor, valve = build_drivers(cfg, clock, sc)
    ctrl = Controller(cfg, sensor, valve, Storage(":memory:"), clock)
    ctrl.start()
    print(ctrl.cmd_open("sim").message)

    end = t0 + args.hours * 3600
    jammed = topped = closed_for_test = False
    while now[0] < end:
        now[0] += 1.0
        h = (now[0] - t0) / 3600
        if args.scenario == "jam" and not jammed and h >= 9.99:
            valve.jammed = True; jammed = True       # actuator seizes just before the burst
        if args.scenario == "prepaid" and not topped and ctrl.close_reason and \
                ctrl.close_reason.value == "credit" and h > 14:
            print(f"[{_fmt(now[0], off)}] customer tops up 200 (ref SIM001)")
            print("   ->", ctrl.topup(200, "SIM001").message); topped = True
        if args.scenario == "closed-leak" and not closed_for_test and h >= 7.5:
            ctrl.cmd_close("sim"); closed_for_test = True
        if args.scenario in ("burst", "leak") and ctrl.latched and h > 12 and ctrl.valve.state.value == "closed":
            print(f"[{_fmt(now[0], off)}] operator repairs pipe and acknowledges")
            sc.leaks.clear()
            print("   ->", ctrl.cmd_ack("sim").message, "|", ctrl.cmd_open("sim").message)
        ctrl.tick()

    print("\nEvent log:")
    for ts, kind, detail in ctrl.store.events(200):
        print(f"  {_fmt(ts, off)}  {kind:<12} {detail}")
    print("\nFinal status:", ctrl.status())
    return 0


def run(args) -> int:
    cfg = load_config(args.config)
    clock = time.time
    store = Storage(cfg.db_path)
    sensor, valve = build_drivers(cfg, clock)
    ctrl = Controller(cfg, sensor, valve, store, clock)

    api = mqtt = None
    if cfg.api.enabled or cfg.mqtt.enabled:
        from .remote import ApiServer, CommandAuth, MqttBridge

        secret = os.environ.get("WATERMETER_SECRET", "").encode()
        auth = CommandAuth(secret, cfg.api.auth_window_s)  # raises if the secret is too short
        if cfg.api.enabled:
            if cfg.api.host not in ("127.0.0.1", "localhost"):
                print("warning: /status is unauthenticated; put the API behind TLS / a firewall",
                      file=sys.stderr)
            api = ApiServer(ctrl, auth, cfg.api.host, cfg.api.port)
        if cfg.mqtt.enabled:
            mqtt = MqttBridge(ctrl, auth, cfg.mqtt)

    stop = False

    def _stop(*_):
        nonlocal stop
        stop = True

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)

    ctrl.start()
    if api:
        api.start()
    if mqtt:
        mqtt.start()
    try:
        while not stop:
            ctrl.tick()
            if mqtt:
                mqtt.maybe_publish(clock())
            time.sleep(cfg.tick_s)
    finally:
        if api:
            api.stop()
        if mqtt:
            mqtt.stop()
        ctrl.shutdown()
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="watermeter")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("simulate", help="run a fast simulated scenario")
    s.add_argument("--scenario", choices=SCENARIOS, default="normal")
    s.add_argument("--hours", type=float, default=24)
    s.add_argument("--seed", type=int, default=1)
    s.add_argument("--config")
    s.set_defaults(fn=simulate)
    r = sub.add_parser("run", help="run against real (or sim) drivers in real time")
    r.add_argument("--config", required=True)
    r.set_defaults(fn=run)
    args = p.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
