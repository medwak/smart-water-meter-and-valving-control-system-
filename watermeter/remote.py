"""Remote control: HMAC-signed commands with timestamp + nonce (replay protection),
a small stdlib HTTP API and an optional MQTT bridge.

Opening a water valve or crediting an account remotely is security-sensitive, so every
command must be signed with a shared secret; /status is read-only.
Canonical signed string:  cmd | canonical-json(args) | ts | nonce   (HMAC-SHA256, hex)
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Dict, Tuple

from .controller import Controller

MIN_SECRET_BYTES = 16


def _canon(cmd: str, args: dict, ts, nonce: str) -> bytes:
    body = json.dumps(args, sort_keys=True, separators=(",", ":"))
    return f"{cmd}|{body}|{ts}|{nonce}".encode()


def sign(secret: bytes, cmd: str, args: dict, ts, nonce: str) -> str:
    return hmac.new(secret, _canon(cmd, args, ts, nonce), hashlib.sha256).hexdigest()


class CommandAuth:
    def __init__(self, secret: bytes, window_s: float = 60.0, clock: Callable[[], float] = time.time):
        if len(secret) < MIN_SECRET_BYTES:
            raise ValueError(f"secret must be at least {MIN_SECRET_BYTES} bytes")
        self.secret, self.window_s, self.clock = secret, window_s, clock
        self._seen: Dict[str, float] = {}
        self._lock = threading.Lock()

    def verify(self, msg: dict) -> Tuple[bool, str]:
        try:
            cmd, args, ts, nonce, sig = msg["cmd"], msg.get("args", {}), msg["ts"], msg["nonce"], msg["sig"]
            if not (isinstance(cmd, str) and isinstance(args, dict) and isinstance(nonce, str)
                    and isinstance(sig, str) and isinstance(ts, (int, float)) and nonce):
                return False, "malformed"
        except (KeyError, TypeError):
            return False, "malformed"
        now = self.clock()
        if abs(now - ts) > self.window_s:
            return False, "stale timestamp"
        expected = sign(self.secret, cmd, args, ts, nonce)
        if not hmac.compare_digest(expected, sig):
            return False, "bad signature"
        with self._lock:
            self._seen = {n: t for n, t in self._seen.items() if now - t <= 2 * self.window_s}
            if nonce in self._seen:
                return False, "replayed nonce"
            self._seen[nonce] = now
        return True, "ok"


def handle_command(ctrl: Controller, auth: CommandAuth, msg: dict) -> dict:
    ok, why = auth.verify(msg)
    if not ok:
        return {"ok": False, "message": f"rejected: {why}"}
    cmd, args = msg["cmd"], msg.get("args", {})
    if cmd == "open":
        return ctrl.cmd_open("remote").to_dict()
    if cmd == "close":
        return ctrl.cmd_close("remote").to_dict()
    if cmd == "ack":
        return ctrl.cmd_ack("remote").to_dict()
    if cmd == "topup":
        return ctrl.topup(args.get("amount"), args.get("ref"), "remote").to_dict()
    if cmd == "status":
        return {"ok": True, "status": ctrl.status()}
    return {"ok": False, "message": "unknown command"}


class ApiServer:
    def __init__(self, ctrl: Controller, auth: CommandAuth, host: str, port: int):
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def _send(self, code: int, obj: dict) -> None:
                data = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                if self.path == "/status":
                    self._send(200, outer.ctrl.status())
                else:
                    self._send(404, {"ok": False, "message": "not found"})

            def do_POST(self):
                if self.path != "/command":
                    return self._send(404, {"ok": False, "message": "not found"})
                try:
                    n = int(self.headers.get("Content-Length", "0"))
                    if n <= 0 or n > 4096:
                        return self._send(413, {"ok": False, "message": "bad size"})
                    msg = json.loads(self.rfile.read(n))
                    if not isinstance(msg, dict):
                        raise ValueError
                except (ValueError, json.JSONDecodeError):
                    return self._send(400, {"ok": False, "message": "bad json"})
                res = handle_command(outer.ctrl, outer.auth, msg)
                self._send(200 if res.get("ok") else 403 if "rejected" in res.get("message", "") else 409, res)

            def log_message(self, *a):  # keep stdout clean
                pass

        self.ctrl, self.auth = ctrl, auth
        self._httpd = ThreadingHTTPServer((host, port), Handler)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


class MqttBridge:
    """Publishes telemetry to <prefix>/telemetry; accepts signed commands on <prefix>/cmd and
    answers on <prefix>/reply. Needs `pip install paho-mqtt`. Not exercised by the unit tests
    (requires a broker): test against your own broker before deploying."""

    def __init__(self, ctrl: Controller, auth: CommandAuth, cfg):
        try:
            import paho.mqtt.client as mqtt
        except ImportError as exc:
            raise RuntimeError("paho-mqtt is required for MQTT: pip install paho-mqtt") from exc
        self.ctrl, self.auth, self.cfg = ctrl, auth, cfg
        try:
            self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        except AttributeError:  # paho 1.x
            self.client = mqtt.Client()
        if cfg.username:
            self.client.username_pw_set(cfg.username, os.environ.get(cfg.password_env, ""))
        if cfg.tls:
            self.client.tls_set()
        self.client.on_connect = self._on_connect
        self.client.on_message = self._on_message
        self._last_pub = 0.0

    def _on_connect(self, client, userdata, *args):
        client.subscribe(f"{self.cfg.prefix}/cmd", qos=1)

    def _on_message(self, client, userdata, message):
        try:
            msg = json.loads(message.payload)
            res = handle_command(self.ctrl, self.auth, msg) if isinstance(msg, dict) \
                else {"ok": False, "message": "rejected: malformed"}
        except ValueError:
            res = {"ok": False, "message": "rejected: bad json"}
        client.publish(f"{self.cfg.prefix}/reply", json.dumps(res), qos=1)

    def start(self) -> None:
        self.client.connect_async(self.cfg.host, self.cfg.port, keepalive=60)
        self.client.loop_start()

    def maybe_publish(self, now: float) -> None:
        if now - self._last_pub >= self.cfg.telemetry_s:
            self._last_pub = now
            self.client.publish(f"{self.cfg.prefix}/telemetry", json.dumps(self.ctrl.status()), qos=0)

    def stop(self) -> None:
        self.client.loop_stop()
        self.client.disconnect()
