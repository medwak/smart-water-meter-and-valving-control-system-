from __future__ import annotations

from typing import Optional, Tuple

from ..config import Config
from .base import FlowSensor, Valve


def build_drivers(cfg: Config, clock, scenario=None) -> Tuple[FlowSensor, Valve]:
    if cfg.driver == "sim":
        from .sim import Scenario, SimFlowSensor, SimMotorValve

        scenario = scenario or Scenario(utc_offset_hours=cfg.utc_offset_hours)
        valve = SimMotorValve(cfg.valve.travel_timeout_s, cfg.valve.sim_travel_s)
        sensor = SimFlowSensor(clock, valve, scenario, cfg.sensor.pulses_per_litre)
        return sensor, valve

    from .gpio import GpioFlowSensor, GpioMotorValve, GpioSolenoidValve

    sensor = GpioFlowSensor(cfg.sensor)
    valve = GpioMotorValve(cfg.valve) if cfg.valve.kind == "motor" else GpioSolenoidValve(cfg.valve)
    return sensor, valve
