"""Leak / burst detection from the flow-rate stream. Edge-triggered: each call
returns only alarms that have newly appeared."""
from __future__ import annotations

from typing import List, Optional, Set

from .config import LeakConfig
from .models import AlarmKind


class LeakDetector:
    def __init__(self, cfg: LeakConfig, utc_offset_hours: float = 0.0):
        self.cfg = cfg
        self.offset = utc_offset_hours
        self.active: Set[AlarmKind] = set()
        self._burst_since: Optional[float] = None
        self._run_since: Optional[float] = None
        self._gap_since: Optional[float] = None
        self._night_since: Optional[float] = None

    def _in_night(self, now: float) -> bool:
        hour = ((now / 3600.0) + self.offset) % 24.0
        s, e = self.cfg.night_start_h, self.cfg.night_end_h
        return (s <= hour < e) if s <= e else (hour >= s or hour < e)

    def _raise(self, kind: AlarmKind, out: List[AlarmKind]) -> None:
        if kind not in self.active:
            self.active.add(kind)
            out.append(kind)

    def update(self, now: float, flow_lpm: float) -> List[AlarmKind]:
        c = self.cfg
        out: List[AlarmKind] = []

        # Burst: very high flow sustained for a short time
        if flow_lpm >= c.burst_lpm:
            if self._burst_since is None:
                self._burst_since = now
            if now - self._burst_since >= c.burst_s:
                self._raise(AlarmKind.BURST, out)
        else:
            self._burst_since = None
            self.active.discard(AlarmKind.BURST)

        # Continuous flow: never a real pause for a long time (taps and showers stop eventually)
        if flow_lpm >= c.leak_min_lpm:
            self._gap_since = None
            if self._run_since is None:
                self._run_since = now
            if now - self._run_since >= c.leak_minutes * 60.0:
                self._raise(AlarmKind.LEAK, out)
        elif self._run_since is not None:
            if self._gap_since is None:
                self._gap_since = now
            if now - self._gap_since >= c.gap_s:
                self._run_since = self._gap_since = None
                self.active.discard(AlarmKind.LEAK)

        # Night flow: any sustained flow while everyone should be asleep
        if self._in_night(now) and flow_lpm >= c.night_min_lpm:
            if self._night_since is None:
                self._night_since = now
            if now - self._night_since >= c.night_s:
                self._raise(AlarmKind.NIGHT_FLOW, out)
        else:
            self._night_since = None
            self.active.discard(AlarmKind.NIGHT_FLOW)

        return out
