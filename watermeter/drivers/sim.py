"""Simulated plumbing: household demand, injectable leaks/bursts, a motor valve with
travel time (and an optional jam) and a pulse-counting flow sensor."""
from __future__ import annotations

import random
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

from .base import FlowSensor, MotorValve


class Scenario:
    """Deterministic household demand plus injected faults. Times are epoch seconds."""

    def __init__(self, seed: int = 1, utc_offset_hours: float = 3.0):
        self.seed = seed
        self.offset = utc_offset_hours
        self._days: Dict[int, List[Tuple[float, float, float]]] = {}
        # (start, end or None, lpm, passes_closed_valve)
        self.leaks: List[Tuple[float, Optional[float], float, bool]] = []

    def add_leak(self, start: float, lpm: float, end: Optional[float] = None,
                 passes_closed_valve: bool = False) -> None:
        self.leaks.append((start, end, lpm, passes_closed_valve))

    def _day_events(self, day: int):
        if day not in self._days:
            rng = random.Random(self.seed * 100003 + day)
            ev = []
            for hour, n in ((6.5, 3), (12.5, 2), (18.5, 4), (21.0, 2)):
                for _ in range(n):
                    local_h = hour + rng.uniform(-0.7, 0.7)
                    start = day * 86400 + ((local_h - self.offset) % 24) * 3600
                    dur = rng.uniform(20, 300)
                    ev.append((start, start + dur, rng.uniform(3, 9)))
            self._days[day] = ev
        return self._days[day]

    def flow_lpm(self, now: float, valve_open: bool) -> float:
        total = 0.0
        if valve_open:
            day = int(now // 86400)
            for d in (day - 1, day, day + 1):
                for s, e, rate in self._day_events(d):
                    if s <= now < e:
                        total += rate
        for s, e, lpm, passes_closed in self.leaks:
            if s <= now and (e is None or now < e) and (valve_open or passes_closed):
                total += lpm
        return total


class SimMotorValve(MotorValve):
    def __init__(self, timeout_s: float, travel_s: float, start_open: bool = False):
        super().__init__(timeout_s)
        self.travel_s = travel_s
        self.position = 1.0 if start_open else 0.0
        self.jammed = False
        self._dir = 0
        self._last = None

    def _before_poll(self, now: float) -> None:
        if self._last is not None and self._dir and not self.jammed:
            self.position += self._dir * (now - self._last) / self.travel_s
            self.position = min(1.0, max(0.0, self.position))
        self._last = now

    def _drive(self, direction: int) -> None:
        self._dir = direction

    def _limit_open(self) -> bool:
        return self.position >= 1.0

    def _limit_closed(self) -> bool:
        return self.position <= 0.0

    def water_passes(self) -> bool:
        return self.position > 0.05


class SimFlowSensor(FlowSensor):
    def __init__(self, clock, valve: SimMotorValve, scenario: Scenario, pulses_per_litre: float):
        self.clock, self.valve, self.scenario = clock, valve, scenario
        self.ppl = pulses_per_litre
        self._last = None
        self._pulses_f = 0.0

    def pulse_count(self) -> int:
        now = self.clock()
        self.valve._before_poll(now)
        if self._last is not None:
            lpm = self.scenario.flow_lpm(now, self.valve.water_passes())
            self._pulses_f += lpm / 60.0 * (now - self._last) * self.ppl
        self._last = now
        return int(self._pulses_f)


def local_ts(year, month, day, hour=0, minute=0, offset_hours=3.0) -> float:
    tz = timezone(timedelta(hours=offset_hours))
    return datetime(year, month, day, hour, minute, tzinfo=tz).timestamp()
