"""Shared enums and small data types."""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class ValveState(str, Enum):
    OPEN = "open"
    CLOSED = "closed"
    OPENING = "opening"
    CLOSING = "closing"
    FAULT = "fault"      # did not reach the commanded position in time
    UNKNOWN = "unknown"  # between limits at rest, or not yet read


class CloseReason(str, Enum):
    MANUAL = "manual"
    CREDIT = "credit"
    QUOTA = "quota"
    FAULT = "fault"
    LEAK = "leak"
    BURST = "burst"


# When several reasons apply, the most serious one is remembered.
CLOSE_PRIORITY = {
    CloseReason.MANUAL: 1,
    CloseReason.CREDIT: 2,
    CloseReason.QUOTA: 3,
    CloseReason.FAULT: 4,
    CloseReason.LEAK: 5,
    CloseReason.BURST: 6,
}


class AlarmKind(str, Enum):
    BURST = "burst"
    LEAK = "leak"
    NIGHT_FLOW = "night_flow"
    FLOW_WHEN_CLOSED = "flow_when_closed"
    VALVE_FAULT = "valve_fault"


@dataclass
class Reading:
    ts: float
    delta_l: float   # litres since the previous update
    flow_lpm: float  # smoothed flow, litres per minute
    total_l: float   # lifetime totaliser


@dataclass
class CommandResult:
    ok: bool
    message: str

    def to_dict(self) -> dict:
        return {"ok": self.ok, "message": self.message}
