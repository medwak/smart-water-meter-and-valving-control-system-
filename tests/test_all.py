import time
import unittest
from decimal import Decimal

from watermeter.config import Config, load_config
from watermeter.controller import Controller
from watermeter.drivers import build_drivers
from watermeter.drivers.sim import Scenario, local_ts
from watermeter.leak import LeakDetector
from watermeter.models import AlarmKind, ValveState
from watermeter.remote import CommandAuth, handle_command, sign
from watermeter.storage import Storage
from watermeter.tariff import Tariff

T0 = local_ts(2026, 12, 16, 0, 0)


def make(scn=None, cfg=None, db=":memory:"):
    cfg = cfg or Config()
    cfg.billing.initial_balance = cfg.billing.initial_balance if cfg.billing.initial_balance != "0" else "1000"
    now = [T0]
    sc = scn or Scenario()
    sensor, valve = build_drivers(cfg, lambda: now[0], sc)
    ctrl = Controller(cfg, sensor, valve, Storage(db), lambda: now[0])
    ctrl.start()
    return ctrl, now, sc


def run(ctrl, now, seconds):
    for _ in range(int(seconds)):
        now[0] += 1
        ctrl.tick()


class TariffTests(unittest.TestCase):
    def test_straddles_tiers(self):
        t = Tariff([[1000, 100.0], [None, 200.0]])
        # 500 L at 100/m3 = 50 ; 500 L at 200/m3 = 100
        self.assertEqual(t.cost(500, 1000), Decimal("150"))
        self.assertEqual(t.cost(5000, 1000), Decimal("200"))

    def test_config_rejects_free_water(self):
        cfg = Config()
        cfg.billing.tiers = [[1000, 50.0]]
        with self.assertRaises(ValueError):
            cfg.validate()

    def test_unknown_config_key_rejected(self):
        import json, tempfile, os
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump({"leak": {"burts_lpm": 5}}, f)
        try:
            with self.assertRaises(ValueError):
                load_config(f.name)
        finally:
            os.unlink(f.name)


class LeakTests(unittest.TestCase):
    def test_short_use_no_alarm_and_burst_alarm(self):
        d = LeakDetector(Config().leak, 3.0)
        raised = []
        for t in range(0, 600):
            raised += d.update(T0 + 12 * 3600 + t, 6.0)
        self.assertEqual(raised, [])
        raised = []
        for t in range(30):
            raised += d.update(T0 + 12 * 3600 + t, 45.0)
        self.assertEqual(raised, [AlarmKind.BURST])

    def test_continuous_resets_on_gap(self):
        d = LeakDetector(Config().leak, 3.0)
        raised = []
        for t in range(0, 7200 * 3):
            flow = 0.0 if t % 3000 < 60 else 1.0  # a 60 s pause every 50 min
            raised += d.update(T0 + 8 * 3600 + t, flow)
        self.assertNotIn(AlarmKind.LEAK, raised)

    def test_night_flow(self):
        d = LeakDetector(Config().leak, 3.0)
        raised = []
        for t in range(0, 1200):
            raised += d.update(T0 + 2 * 3600 + t, 1.0)  # 02:00 local
        self.assertIn(AlarmKind.NIGHT_FLOW, raised)


class SystemTests(unittest.TestCase):
    def test_metering_accuracy(self):
        ctrl, now, sc = make()
        ctrl.cmd_open()
        sc.add_leak(T0 + 100, 6.0, T0 + 220)  # 6 L/min for 2 min = 12 L (plus household)
        sc.flow_lpm = lambda n, o: 6.0 if (o and T0 + 100 <= n < T0 + 220) else 0.0
        run(ctrl, now, 400)
        self.assertAlmostEqual(ctrl.meter.total_l, 12.0, delta=0.4)

    def test_burst_closes_and_latches(self):
        ctrl, now, sc = make()
        ctrl.cmd_open()
        sc.add_leak(T0 + 3600, 60.0)
        run(ctrl, now, 3600 + 120)
        self.assertEqual(ctrl.valve.state, ValveState.CLOSED)
        self.assertIn(AlarmKind.BURST, ctrl.latched)
        self.assertFalse(ctrl.cmd_open().ok)          # cannot reopen while latched
        sc.leaks.clear()
        ctrl.cmd_ack()
        self.assertTrue(ctrl.cmd_open().ok)

    def test_latch_survives_reboot(self):
        import os, tempfile
        d = tempfile.mkdtemp()
        db = os.path.join(d, "m.db")
        ctrl, now, sc = make(db=db)
        ctrl.cmd_open()
        sc.add_leak(T0 + 3600, 60.0)
        run(ctrl, now, 3600 + 120)
        ctrl.shutdown()
        ctrl2, now2, _ = make(db=db)
        self.assertIn(AlarmKind.BURST, ctrl2.latched)
        self.assertFalse(ctrl2.desired_open)
        self.assertFalse(ctrl2.cmd_open().ok)
        ctrl2.shutdown()

    def test_prepaid_cutoff_and_idempotent_topup(self):
        cfg = Config()
        cfg.billing.initial_balance = "0.05"
        ctrl, now, sc = make(cfg=cfg)
        sc.flow_lpm = lambda n, o: 10.0 if o else 0.0
        ctrl.cmd_open()
        run(ctrl, now, 200)
        self.assertEqual(ctrl.close_reason.value, "credit")
        self.assertEqual(ctrl.valve.state, ValveState.CLOSED)
        self.assertTrue(ctrl.topup(100, "MPESA1").ok)
        run(ctrl, now, 20)
        self.assertEqual(ctrl.valve.state, ValveState.OPEN)  # auto-resumed
        before = ctrl.balance
        self.assertFalse(ctrl.topup(100, "MPESA1").ok)        # retried callback
        self.assertEqual(ctrl.balance, before)
        self.assertFalse(ctrl.topup(-5, "X").ok)
        self.assertFalse(ctrl.topup(5, "").ok)

    def test_valve_fault_alarm(self):
        ctrl, now, sc = make()
        ctrl.cmd_open()
        run(ctrl, now, 20)
        ctrl.valve.jammed = True
        ctrl.cmd_close()
        run(ctrl, now, 60)
        self.assertEqual(ctrl.valve.state, ValveState.FAULT)
        self.assertIn(AlarmKind.VALVE_FAULT, ctrl.latched)

    def test_quota(self):
        cfg = Config()
        cfg.billing.monthly_quota_l = 100
        ctrl, now, sc = make(cfg=cfg)
        sc.flow_lpm = lambda n, o: 20.0 if o else 0.0
        ctrl.cmd_open()
        run(ctrl, now, 400)
        self.assertEqual(ctrl.close_reason.value, "quota")
        self.assertFalse(ctrl.cmd_open().ok)


class AuthTests(unittest.TestCase):
    def setUp(self):
        self.secret = b"0123456789abcdef-secret"
        self.t = [1000.0]
        self.auth = CommandAuth(self.secret, 60, lambda: self.t[0])
        self.ctrl, self.now, _ = make()

    def msg(self, cmd, args=None, nonce="n1", ts=None, secret=None):
        args = args or {}
        ts = self.t[0] if ts is None else ts
        return {"cmd": cmd, "args": args, "ts": ts, "nonce": nonce,
                "sig": sign(secret or self.secret, cmd, args, ts, nonce)}

    def test_valid_replay_stale_forged(self):
        self.assertTrue(handle_command(self.ctrl, self.auth, self.msg("status"))["ok"])
        self.assertIn("replayed", handle_command(self.ctrl, self.auth, self.msg("status"))["message"])
        self.assertIn("stale", handle_command(self.ctrl, self.auth, self.msg("status", nonce="n2", ts=1.0))["message"])
        self.assertIn("signature", handle_command(self.ctrl, self.auth,
                      self.msg("open", nonce="n3", secret=b"x" * 32))["message"])
        self.assertIn("malformed", handle_command(self.ctrl, self.auth, {"cmd": "open"})["message"])

    def test_args_are_signed(self):
        m = self.msg("topup", {"amount": 10, "ref": "A"})
        m["args"]["amount"] = 10000
        self.assertIn("signature", handle_command(self.ctrl, self.auth, m)["message"])

    def test_short_secret_refused(self):
        with self.assertRaises(ValueError):
            CommandAuth(b"short")


if __name__ == "__main__":
    unittest.main()
