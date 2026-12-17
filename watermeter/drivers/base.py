"""Driver interfaces. The valve state machine is shared by simulated and real hardware;
subclasses only supply the pin-level operations."""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Optional

from ..models import ValveState


class FlowSensor(ABC):
    @abstractmethod
    def pulse_count(self) -> int:
        """Cumulative pulses since the driver started."""

    def close(self) -> None:
        pass


class Valve(ABC):
    state: ValveState = ValveState.UNKNOWN
    _target: Optional[bool] = None  # True=opening, False=closing, None=idle

    @property
    def moving_toward(self) -> Optional[bool]:
        return self._target

    @abstractmethod
    def command(self, want_open: bool, now: float) -> None: ...

    @abstractmethod
    def poll(self, now: float) -> ValveState: ...

    def clear_fault(self) -> None:
        if self.state == ValveState.FAULT:
            self.state = ValveState.UNKNOWN

    def close_hw(self) -> None:
        pass


class MotorValve(Valve):
    """Motorised ball valve: drive open or closed until a limit switch trips; fault on timeout."""

    def __init__(self, timeout_s: float):
        self.timeout_s = timeout_s
        self.state = ValveState.UNKNOWN
        self._target = None
        self._started = 0.0

    # --- supplied by subclasses -------------------------------------------------
    @abstractmethod
    def _drive(self, direction: int) -> None:
        """+1 open, -1 close, 0 stop. MUST never energise both directions at once."""

    @abstractmethod
    def _limit_open(self) -> bool: ...

    @abstractmethod
    def _limit_closed(self) -> bool: ...

    def _before_poll(self, now: float) -> None:
        pass

    # --- shared logic ------------------------------------------------------------
    def command(self, want_open: bool, now: float) -> None:
        self._before_poll(now)
        if want_open and self._limit_open():
            self._drive(0)
            self._target, self.state = None, ValveState.OPEN
            return
        if not want_open and self._limit_closed():
            self._drive(0)
            self._target, self.state = None, ValveState.CLOSED
            return
        self._target = want_open
        self._started = now
        self.state = ValveState.OPENING if want_open else ValveState.CLOSING
        self._drive(1 if want_open else -1)

    def poll(self, now: float) -> ValveState:
        self._before_poll(now)
        if self._target is not None:
            if self._limit_open() if self._target else self._limit_closed():
                self._drive(0)
                self.state = ValveState.OPEN if self._target else ValveState.CLOSED
                self._target = None
            elif now - self._started > self.timeout_s:
                self._drive(0)
                self.state = ValveState.FAULT
                self._target = None
        elif self.state != ValveState.FAULT:
            if self._limit_open():
                self.state = ValveState.OPEN
            elif self._limit_closed():
                self.state = ValveState.CLOSED
            else:
                self.state = ValveState.UNKNOWN  # moved by hand, or limit switch failure
        return self.state

    def close_hw(self) -> None:
        self._drive(0)


class SolenoidValve(Valve):
    """Single-coil valve, no position feedback; state is assumed after a settle time.
    Normally-closed type: energised = open, so a power loss closes the valve."""

    def __init__(self, settle_s: float):
        self.settle_s = settle_s
        self.state = ValveState.UNKNOWN
        self._target = None
        self._started = 0.0

    @abstractmethod
    def _energise(self, on: bool) -> None: ...

    def command(self, want_open: bool, now: float) -> None:
        self._energise(want_open)
        self._target, self._started = want_open, now
        self.state = ValveState.OPENING if want_open else ValveState.CLOSING

    def poll(self, now: float) -> ValveState:
        if self._target is not None and now - self._started >= self.settle_s:
            self.state = ValveState.OPEN if self._target else ValveState.CLOSED
            self._target = None
        return self.state

    def close_hw(self) -> None:
        self._energise(False)
