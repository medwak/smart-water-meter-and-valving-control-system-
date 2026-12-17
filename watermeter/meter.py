"""Turns a cumulative pulse count into litres, totalised volume and smoothed flow."""
from __future__ import annotations

from collections import deque

from .config import SensorConfig
from .drivers.base import FlowSensor
from .models import Reading


class FlowMeter:
    def __init__(self, sensor: FlowSensor, cfg: SensorConfig, total_l: float = 0.0):
        self.sensor = sensor
        self.cfg = cfg
        self.total_l = total_l
        self._last_pulses = None
        self._window = deque()  # (ts, pulses)
        self._flow = 0.0

    def update(self, now: float) -> Reading:
        pulses = self.sensor.pulse_count()
        if self._last_pulses is None or pulses < self._last_pulses:
            # first read, or the counter restarted: rebase, never count a negative or huge jump
            delta_p = 0
            self._window.clear()
        else:
            delta_p = pulses - self._last_pulses
        self._last_pulses = pulses

        delta_l = delta_p / self.cfg.pulses_per_litre
        self.total_l += delta_l

        self._window.append((now, pulses))
        while len(self._window) > 2 and now - self._window[1][0] >= self.cfg.flow_window_s:
            self._window.popleft()
        t0, p0 = self._window[0]
        if now - t0 > 0:
            self._flow = (pulses - p0) / self.cfg.pulses_per_litre / (now - t0) * 60.0
        return Reading(ts=now, delta_l=delta_l, flow_lpm=self._flow, total_l=self.total_l)
