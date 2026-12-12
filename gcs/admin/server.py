"""Bottomside admin TCP server over a dedicated port (R33, R34)."""
from __future__ import annotations

import json
import logging
import os
import platform
import socket
import subprocess
import time
from typing import Any, Callable, Iterable, Optional

from gcs.core.service import ThreadService

log = logging.getLogger(__name__)

CommandRunner = Callable[[list[str]], tuple[int, str]]


def default_command_runner(cmd: list[str]) -> tuple[int, str]:
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=10, check=False)
    output = (proc.stdout or proc.stderr or "").strip()
    return proc.returncode, output


class AdminServer(ThreadService):
    """Listens on a dedicated admin socket and executes whitelisted admin commands."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 14660,
        service_whitelist: Optional[Iterable[str]] = None,
        command_runner: CommandRunner = default_command_runner,
    ) -> None:
        super().__init__("AdminServer")
        self._host = str(host)
        self._port = int(port)
        raw_services = service_whitelist or ("bridge", "camera_streamer")
        self._whitelist: set[str] = {
            str(s).strip() for s in raw_services if str(s).strip()
        }
        self._runner = command_runner
        self._sock: Optional[socket.socket] = None
        self.bound_port: int = self._port

    @property
    def whitelist(self) -> frozenset[str]:
        return frozenset(self._whitelist)

    def handle_request(self, payload: dict[str, Any]) -> dict[str, Any]:
        cmd = str(payload.get("command", "")).strip().lower()
        target = payload.get("target")

        if cmd == "status":
            return {
                "ok": True,
                "command": "status",
                "message": "admin server healthy",
                "data": {
                    "host": self._host,
                    "port": self.bound_port,
                    "pid": os.getpid(),
                    "platform": platform.system(),
                    "uptime_s": round(time.monotonic(), 2),
                    "whitelisted_services": sorted(self._whitelist),
                },
            }

        if cmd == "restart_service":
            service_name = str(target or "").strip()
            if not service_name or service_name not in self._whitelist:
                return {
                    "ok": False,
                    "command": "restart_service",
                    "message": f"service '{service_name}' is not in whitelist",
                    "data": {"service": service_name, "allowed": sorted(self._whitelist)},
                }
            rc, out = self._runner(["systemctl", "restart", service_name])
            return {
                "ok": rc == 0,
                "command": "restart_service",
                "message": out or f"restart {service_name} rc={rc}",
                "data": {"service": service_name, "returncode": rc},
            }

        if cmd == "reboot":
            rc, out = self._runner(["shutdown", "-r", "now"])
            return {
                "ok": rc == 0,
                "command": "reboot",
                "message": out or f"reboot rc={rc}",
                "data": {"returncode": rc},
            }

        if cmd == "power_off":
            rc, out = self._runner(["shutdown", "-h", "now"])
            return {
                "ok": rc == 0,
                "command": "power_off",
                "message": out or f"power_off rc={rc}",
                "data": {"returncode": rc},
            }

        return {
            "ok": False,
            "command": cmd or "unknown",
            "message": f"unsupported admin command '{cmd}'",
            "data": None,
        }

    def _serve_client(self, conn: socket.socket) -> None:
        conn.settimeout(1.0)
        with conn:
            chunks: list[bytes] = []
            while True:
                try:
                    data = conn.recv(4096)
                except socket.timeout:
                    if self._stop_evt.is_set():
                        return
                    continue
                if not data:
                    break
                chunks.append(data)
                if b"\n" in data:
                    break
            raw = b"".join(chunks).decode("utf-8", errors="replace").strip()
            if not raw:
                return
            try:
                req = json.loads(raw)
                if not isinstance(req, dict):
                    resp = {
                        "ok": False,
                        "command": "",
                        "message": "invalid request object",
                        "data": None,
                    }
                else:
                    resp = self.handle_request(req)
            except json.JSONDecodeError:
                resp = {"ok": False, "command": "", "message": "invalid JSON", "data": None}
            conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))

    def run(self) -> None:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.settimeout(0.25)
        try:
            srv.bind((self._host, self._port))
            srv.listen(8)
            self.bound_port = srv.getsockname()[1]
            self._sock = srv
        except Exception:
            log.exception("Failed to bind AdminServer on %s:%s", self._host, self._port)
            srv.close()
            return

        try:
            while not self._stop_evt.is_set():
                try:
                    conn, _ = srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                try:
                    self._serve_client(conn)
                except Exception:
                    log.exception("Admin client handling error")
        finally:
            try:
                srv.close()
            except Exception:
                pass
            self._sock = None