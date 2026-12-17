"""Raspberry Pi hardware drivers (gpiozero). Imported lazily so the rest of the
package works on a laptop without GPIO libraries.

Fail-safe notes:
  * If this process dies, gpiozero releases the pins; relay boards go de-energised, so a
    motor valve stops where it is and a normally-closed solenoid closes.
  * The two motor relays are interlocked in software; also use an H-bridge/relay pair
    that cannot short in hardware (see README).
"""
from __future__ import annotations

import threading
import time

from ..config import SensorConfig, ValveConfig
from .base import FlowSensor, MotorValve, SolenoidValve


def _gpiozero():
    try:
        import gpiozero
    except ImportError as exc:
        raise RuntimeError("gpiozero is required for the 'gpio' driver: pip install gpiozero") from exc
    return gpiozero


class GpioFlowSensor(FlowSensor):
    def __init__(self, cfg: SensorConfig):
        gz = _gpiozero()
        self._count = 0
        self._lock = threading.Lock()
        # Hall sensors are open-collector: pull-up, count falling edges.
        # YF-S201 runs from 5 V: level-shift or divide its output to 3.3 V.
        self._dev = gz.DigitalInputDevice(cfg.gpio_pin, pull_up=True)
        self._dev.when_activated = self._on_pulse

    def _on_pulse(self) -> None:
        with self._lock:
            self._count += 1

    def pulse_count(self) -> int:
        with self._lock:
            return self._count

    def close(self) -> None:
        self._dev.close()


class GpioMotorValve(MotorValve):
    def __init__(self, cfg: ValveConfig):
        super().__init__(cfg.travel_timeout_s)
        gz = _gpiozero()
        self._open = gz.DigitalOutputDevice(cfg.open_pin, active_high=cfg.relay_active_high,
                                            initial_value=False)
        self._close = gz.DigitalOutputDevice(cfg.close_pin, active_high=cfg.relay_active_high,
                                             initial_value=False)
        # Limit switches wired to GND when reached
        self._lim_open = gz.DigitalInputDevice(cfg.open_limit_pin, pull_up=True)
        self._lim_closed = gz.DigitalInputDevice(cfg.closed_limit_pin, pull_up=True)
        self._dir = 0

    def _drive(self, direction: int) -> None:
        if direction == self._dir:
            return
        self._open.off()
        self._close.off()
        if self._dir != 0 and direction != 0:
            time.sleep(0.3)  # dwell before reversing the motor
        if direction > 0:
            self._open.on()
        elif direction < 0:
            self._close.on()
        self._dir = direction

    def _limit_open(self) -> bool:
        return bool(self._lim_open.is_active)

    def _limit_closed(self) -> bool:
        return bool(self._lim_closed.is_active)

    def close_hw(self) -> None:
        self._drive(0)
        for dev in (self._open, self._close, self._lim_open, self._lim_closed):
            dev.close()


class GpioSolenoidValve(SolenoidValve):
    def __init__(self, cfg: ValveConfig):
        super().__init__(cfg.solenoid_settle_s)
        gz = _gpiozero()
        self._coil = gz.DigitalOutputDevice(cfg.solenoid_pin, active_high=cfg.relay_active_high,
                                            initial_value=False)

    def _energise(self, on: bool) -> None:
        self._coil.value = 1 if on else 0

    def close_hw(self) -> None:
        self._energise(False)
        self._coil.close()
