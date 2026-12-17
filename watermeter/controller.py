"""Meter + valve supervisor: billing, leak/burst/credit/quota policies, command handling.

Safety model
  * Burst (and, if enabled, continuous leak) closes the valve and LATCHES: it will not
    reopen until an operator acknowledges the alarm.
  * Credit/quota closures are automatic and reopen by themselves once resolved.
  * The desired valve state is persisted, so a reboot cannot reopen a latched valve.
"""
from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Callable, Optional

from .config import Config
from .drivers.base import FlowSensor, Valve
from .leak import LeakDetector
from .meter import FlowMeter
from .models import (CLOSE_PRIORITY, AlarmKind, CloseReason, CommandResult, Reading,
                     ValveState)
from .storage import Storage
from .tariff import Tariff

RETRY_S = 30.0
CLOSED_FLOW_SETTLE_S = 5.0
CLOSED_FLOW_LIMIT_L = 1.0


class Controller:
    def __init__(self, cfg: Config, sensor: FlowSensor, valve: Valve, store: Storage,
                 clock: Callable[[], float] = time.time):
        self.cfg, self.sensor, self.valve, self.store, self.clock = cfg, sensor, valve, store, clock
        self._lock = threading.RLock()
        self.tariff = Tariff(cfg.billing.tiers)
        st = store.load_state()
        self.meter = FlowMeter(sensor, cfg.sensor, total_l=float(st.get("total_l", 0.0)))
        self.leak = LeakDetector(cfg.leak, cfg.utc_offset_hours)
        self.cycle_key: str = st.get("cycle_key", "")
        self.cycle_l = float(st.get("cycle_l", 0.0))
        self.cycle_cost = Decimal(st.get("cycle_cost", "0"))
        self.balance = Decimal(st.get("balance", cfg.billing.initial_balance))
        self.desired_open: bool = bool(st.get("desired_open", cfg.initial_open))
        rc = st.get("close_reason")
        self.close_reason: Optional[CloseReason] = CloseReason(rc) if rc else None
        self.latched = {AlarmKind(x) for x in st.get("latched", [])}

        self._last_reading: Optional[Reading] = None
        self._last_save = float("-inf")
        self._last_prune = float("-inf")
        self._last_cmd = float("-inf")
        self._last_state: Optional[ValveState] = None
        self._closed_since: Optional[float] = None
        self._closed_flow_l = 0.0
        self._closed_flow_alarmed = False
        self._low_credit_warned = False

    # ------------------------------------------------------------------ helpers
    @property
    def prepaid(self) -> bool:
        return self.cfg.billing.mode == "prepaid"

    def _event(self, kind: str, detail: str = "") -> None:
        self.store.log_event(self.clock(), kind, detail)

    def _cycle_key(self, now: float) -> str:
        tz = timezone(timedelta(hours=self.cfg.utc_offset_hours))
        return datetime.fromtimestamp(now, tz=tz).strftime("%Y-%m")

    def _state_dict(self, balance: Optional[Decimal] = None) -> dict:
        return {
            "total_l": self.meter.total_l,
            "cycle_key": self.cycle_key,
            "cycle_l": self.cycle_l,
            "cycle_cost": str(self.cycle_cost),
            "balance": str(self.balance if balance is None else balance),
            "desired_open": self.desired_open,
            "close_reason": self.close_reason.value if self.close_reason else None,
            "latched": sorted(a.value for a in self.latched),
        }

    def _save(self, now: float, force: bool = False) -> None:
        if force or now - self._last_save >= self.cfg.save_interval_s:
            self.store.apply(self._state_dict())
            if self._last_reading:
                self.store.log_reading(now, self.meter.total_l, self._last_reading.flow_lpm)
            self._last_save = now
            if now - self._last_prune > 3600:
                self.store.prune(now - self.cfg.retention_days * 86400)
                self._last_prune = now

    # ------------------------------------------------------------------ valve
    def _reconcile(self, now: float) -> None:
        """Drive the valve toward the desired state; retry sparingly."""
        state = self.valve.state
        if state == ValveState.FAULT:
            return
        if state in (ValveState.OPENING, ValveState.CLOSING):
            if self.valve.moving_toward == self.desired_open:
                return
        elif state == (ValveState.OPEN if self.desired_open else ValveState.CLOSED):
            return
        if now - self._last_cmd < RETRY_S:
            return
        self._last_cmd = now
        self.valve.command(self.desired_open, now)

    def _close(self, reason: CloseReason, now: float, detail: str = "") -> None:
        was_open = self.desired_open
        if was_open or self.close_reason is None or \
                CLOSE_PRIORITY[reason] > CLOSE_PRIORITY[self.close_reason]:
            self.close_reason = reason
        self.desired_open = False
        self._last_cmd = float("-inf")
        if was_open:
            self._event("VALVE_CLOSE", f"{reason.value} {detail}".strip())
        self._reconcile(now)
        self._save(now, force=True)

    def _resume_if_clear(self, now: float) -> None:
        """Reopen after an automatic (credit/quota) closure once it no longer applies."""
        if self.desired_open or self.latched or self.close_reason not in (CloseReason.CREDIT,
                                                                          CloseReason.QUOTA):
            return
        if self.prepaid and self.balance <= 0:
            return
        q = self.cfg.billing.monthly_quota_l
        if q > 0 and self.cycle_l >= q:
            return
        self.desired_open, self.close_reason = True, None
        self._last_cmd = float("-inf")
        self._event("VALVE_OPEN", "auto-resume")
        self._reconcile(now)
        self._save(now, force=True)

    # ------------------------------------------------------------------ main loop
    def start(self) -> None:
        with self._lock:
            now = self.clock()
            self.valve.poll(now)
            self._event("START", f"desired={'open' if self.desired_open else 'closed'} "
                                 f"latched={sorted(a.value for a in self.latched)}")
            self._reconcile(now)

    def tick(self) -> Reading:
        with self._lock:
            now = self.clock()
            state = self.valve.poll(now)
            if state != self._last_state:
                self._event("VALVE_STATE", state.value)
                self._last_state = state
                if state == ValveState.CLOSED:
                    self._closed_since, self._closed_flow_l = now, 0.0
                    self._closed_flow_alarmed = False
                elif state != ValveState.CLOSING:
                    self._closed_since = None
            if state == ValveState.FAULT and AlarmKind.VALVE_FAULT not in self.latched:
                self.latched.add(AlarmKind.VALVE_FAULT)
                self._event("ALARM", "valve_fault: did not reach commanded position")
                self._save(now, force=True)
            self._reconcile(now)

            r = self.meter.update(now)
            self._last_reading = r
            self._bill(now, r)
            self._detect(now, r)
            self._policies(now)
            self._save(now)
            return r

    def _bill(self, now: float, r: Reading) -> None:
        key = self._cycle_key(now)
        if key != self.cycle_key:
            if self.cycle_key:
                self._event("CYCLE_END", f"{self.cycle_key} litres={self.cycle_l:.1f} "
                                         f"cost={self.cycle_cost:.2f} {self.cfg.billing.currency}")
            self.cycle_key, self.cycle_l, self.cycle_cost = key, 0.0, Decimal(0)
            self._save(now, force=True)
            self._resume_if_clear(now)
        if r.delta_l > 0:
            cost = self.tariff.cost(self.cycle_l, r.delta_l)
            self.cycle_l += r.delta_l
            self.cycle_cost += cost
            if self.prepaid:
                self.balance -= cost

    def _detect(self, now: float, r: Reading) -> None:
        for kind in self.leak.update(now, r.flow_lpm):
            if kind == AlarmKind.BURST:
                self.latched.add(kind)
                self._event("ALARM", f"burst: {r.flow_lpm:.1f} L/min")
                self._close(CloseReason.BURST, now)
            elif kind == AlarmKind.LEAK:
                self._event("ALARM", f"continuous leak: {r.flow_lpm:.2f} L/min")
                if self.cfg.leak.leak_shutoff:
                    self.latched.add(kind)
                    self._close(CloseReason.LEAK, now)
            elif kind == AlarmKind.NIGHT_FLOW:
                self._event("ALARM", f"night flow: {r.flow_lpm:.2f} L/min")

        # Flow through a valve that reports closed: seat leak, debris or failed limit switch
        if self._closed_since is not None and self.valve.state == ValveState.CLOSED \
                and now - self._closed_since >= CLOSED_FLOW_SETTLE_S:
            self._closed_flow_l += r.delta_l
            if self._closed_flow_l >= CLOSED_FLOW_LIMIT_L and not self._closed_flow_alarmed:
                self._closed_flow_alarmed = True
                self._event("ALARM", f"flow_when_closed: {self._closed_flow_l:.1f} L")

    def _policies(self, now: float) -> None:
        b = self.cfg.billing
        if self.desired_open:
            if self.prepaid and self.balance <= 0:
                self._close(CloseReason.CREDIT, now)
            elif b.monthly_quota_l > 0 and self.cycle_l >= b.monthly_quota_l:
                self._close(CloseReason.QUOTA, now)
        if self.prepaid:
            low = Decimal(b.low_credit)
            if 0 < self.balance <= low and not self._low_credit_warned:
                self._low_credit_warned = True
                self._event("LOW_CREDIT", f"{self.balance:.2f} {b.currency}")
            elif self.balance > low:
                self._low_credit_warned = False

    # ------------------------------------------------------------------ commands
    def cmd_open(self, source: str = "local") -> CommandResult:
        with self._lock:
            now = self.clock()
            if self.latched:
                names = ", ".join(sorted(a.value for a in self.latched))
                return CommandResult(False, f"alarms latched ({names}); acknowledge first")
            if self.prepaid and self.balance <= 0:
                return CommandResult(False, "no credit")
            q = self.cfg.billing.monthly_quota_l
            if q > 0 and self.cycle_l >= q:
                return CommandResult(False, "monthly quota reached")
            self.desired_open, self.close_reason = True, None
            self._last_cmd = float("-inf")
            self._event("VALVE_OPEN", source)
            self._reconcile(now)
            self._save(now, force=True)
            return CommandResult(True, "opening")

    def cmd_close(self, source: str = "local") -> CommandResult:
        with self._lock:
            self._close(CloseReason.MANUAL, self.clock(), source)
            return CommandResult(True, "closing")

    def cmd_ack(self, source: str = "local") -> CommandResult:
        """Clear latched alarms (and a valve fault so it can be retried). Does not open."""
        with self._lock:
            self.valve.clear_fault()
            self._event("ACK", f"{source} cleared={sorted(a.value for a in self.latched)}")
            self.latched.clear()
            self._save(self.clock(), force=True)
            return CommandResult(True, "alarms acknowledged; valve not opened")

    def topup(self, amount, ref: str, source: str = "remote") -> CommandResult:
        """Add credit. `ref` (e.g. M-Pesa receipt) makes it idempotent against retried callbacks."""
        with self._lock:
            try:
                amt = Decimal(str(amount))
            except Exception:
                return CommandResult(False, "invalid amount")
            if not amt.is_finite() or amt <= 0:
                return CommandResult(False, "amount must be positive")
            if not ref or not isinstance(ref, str):
                return CommandResult(False, "ref required")
            now = self.clock()
            new_balance = self.balance + amt
            if not self.store.apply(self._state_dict(balance=new_balance),
                                    topup=(ref, str(amt), now)):
                return CommandResult(False, "duplicate ref; not credited again")
            self.balance = new_balance
            self._last_save = now
            self._event("TOPUP", f"{amt} ref={ref} source={source}")
            self._resume_if_clear(now)
            return CommandResult(True, f"balance {self.balance:.2f} {self.cfg.billing.currency}")

    def status(self) -> dict:
        with self._lock:
            r = self._last_reading
            return {
                "ts": self.clock(),
                "total_l": round(self.meter.total_l, 3),
                "flow_lpm": round(r.flow_lpm, 3) if r else 0.0,
                "valve": self.valve.state.value,
                "desired": "open" if self.desired_open else "closed",
                "close_reason": self.close_reason.value if self.close_reason else None,
                "latched": sorted(a.value for a in self.latched),
                "mode": self.cfg.billing.mode,
                "balance": f"{self.balance:.2f}",
                "currency": self.cfg.billing.currency,
                "cycle": self.cycle_key,
                "cycle_l": round(self.cycle_l, 1),
                "cycle_cost": f"{self.cycle_cost:.2f}",
            }

    def shutdown(self) -> None:
        with self._lock:
            self._save(self.clock(), force=True)
            self.valve.close_hw()  # stops the motor / de-energises coil; valve stays as-is
            self.sensor.close()
            self.store.close()
