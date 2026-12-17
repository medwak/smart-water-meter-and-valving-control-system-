"""Configuration. Defaults are sensible starting points, NOT calibrated values:
set the pulse constant, leak thresholds and tariff for your site."""
from __future__ import annotations

import json
from dataclasses import dataclass, field, fields, is_dataclass
from typing import List, Optional


@dataclass
class SensorConfig:
    pulses_per_litre: float = 450.0  # YF-S201 nominal; calibrate against a measured volume
    flow_window_s: float = 10.0      # smoothing window for flow rate
    gpio_pin: int = 17


@dataclass
class ValveConfig:
    kind: str = "motor"              # "motor" (open/close relays + limit switches) | "solenoid"
    travel_timeout_s: float = 30.0   # fault if a limit is not reached in this time
    sim_travel_s: float = 8.0        # simulation only
    open_pin: int = 23
    close_pin: int = 24
    open_limit_pin: int = 25
    closed_limit_pin: int = 8
    solenoid_pin: int = 23
    solenoid_settle_s: float = 1.5
    relay_active_high: bool = True


@dataclass
class LeakConfig:
    burst_lpm: float = 30.0          # flow at/above this ...
    burst_s: float = 20.0            # ... for this long = burst -> valve closes and latches
    leak_min_lpm: float = 0.5        # flow never dropping below this ...
    leak_minutes: float = 120.0      # ... for this long = continuous leak
    gap_s: float = 45.0              # zero-flow gap that resets the continuous timer
    leak_shutoff: bool = False       # close valve on continuous leak (False = alert only)
    night_start_h: float = 1.0       # local time window for night-flow alert
    night_end_h: float = 5.0
    night_min_lpm: float = 0.5
    night_s: float = 900.0


@dataclass
class BillingConfig:
    mode: str = "prepaid"            # "prepaid" | "postpaid"
    currency: str = "KES"
    # [[cumulative litres in billing month, price per m3], ...]; last upto must be null.
    # EXAMPLE VALUES ONLY - use your utility's tariff.
    tiers: List[list] = field(default_factory=lambda: [[6000, 50.0], [20000, 80.0], [None, 120.0]])
    initial_balance: str = "0"
    low_credit: str = "50"
    monthly_quota_l: float = 0.0     # 0 = no quota


@dataclass
class ApiConfig:
    enabled: bool = False
    host: str = "127.0.0.1"
    port: int = 8080
    auth_window_s: float = 60.0


@dataclass
class MqttConfig:
    enabled: bool = False
    host: str = "localhost"
    port: int = 8883
    tls: bool = True
    username: str = ""
    password_env: str = "WATERMETER_MQTT_PASSWORD"
    prefix: str = "watermeter/meter-001"
    telemetry_s: float = 60.0


@dataclass
class Config:
    driver: str = "sim"              # "sim" | "gpio"
    db_path: str = "watermeter.db"
    tick_s: float = 1.0
    save_interval_s: float = 30.0
    retention_days: int = 30
    utc_offset_hours: float = 3.0    # Nairobi
    initial_open: bool = False       # first boot: stay closed until told to open
    sensor: SensorConfig = field(default_factory=SensorConfig)
    valve: ValveConfig = field(default_factory=ValveConfig)
    leak: LeakConfig = field(default_factory=LeakConfig)
    billing: BillingConfig = field(default_factory=BillingConfig)
    api: ApiConfig = field(default_factory=ApiConfig)
    mqtt: MqttConfig = field(default_factory=MqttConfig)

    def validate(self) -> None:
        if self.sensor.pulses_per_litre <= 0:
            raise ValueError("sensor.pulses_per_litre must be > 0")
        if self.valve.kind not in ("motor", "solenoid"):
            raise ValueError("valve.kind must be 'motor' or 'solenoid'")
        if self.billing.mode not in ("prepaid", "postpaid"):
            raise ValueError("billing.mode must be 'prepaid' or 'postpaid'")
        tiers = self.billing.tiers
        if not tiers or tiers[-1][0] is not None:
            raise ValueError("last billing tier must have upto=null, otherwise usage above it is free")
        prev = 0.0
        for upto, price in tiers[:-1]:
            if upto is None or upto <= prev:
                raise ValueError("tier limits must be strictly increasing")
            prev = upto
        if any(p < 0 for _, p in tiers):
            raise ValueError("tier prices must be >= 0")
        if self.driver not in ("sim", "gpio"):
            raise ValueError("driver must be 'sim' or 'gpio'")


def _apply(obj, data: dict, path: str = "") -> None:
    known = {f.name for f in fields(obj)}
    for key, val in data.items():
        if key not in known:  # a typo in safety thresholds must not be silently ignored
            raise ValueError(f"unknown config key: {path}{key}")
        cur = getattr(obj, key)
        if is_dataclass(cur):
            _apply(cur, val, f"{path}{key}.")
        else:
            setattr(obj, key, val)


def load_config(path: Optional[str] = None) -> Config:
    cfg = Config()
    if path:
        with open(path, "r", encoding="utf-8") as fh:
            _apply(cfg, json.load(fh))
    cfg.validate()
    return cfg
