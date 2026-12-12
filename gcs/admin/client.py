"""GCS admin client and EventBus bridge service (R33, R34)."""
from __future__ import annotations

import json
import logging
import socket
import time
from typing import Any, Optional

from gcs.core.interfaces import MessageBus
from gcs.core.messages import AdminCommandResult, Topics
from gcs.core.service import ThreadService

log = logging.getLogger(__name__)


class AdminClient:
    """Sends admin requests over the dedicated admin socket (separate from MAVLink)."""

    def __init__(self, host: str = "127.0.0.1", port: int = 14660, timeout_s: float = 2.0) -> None:
        self.host = str(host)
        self.port = int(port)
        self.timeout_s = float(timeout_s)

    def send_command(self, command: str, target: Optional[str] = None) -> AdminCommandResult:
        now = time.monotonic()
        req = {"command": command, "target": target}
        try:
            with socket.create_connection((self.host, self.port), timeout=self.timeout_s) as sock:
                sock.settimeout(self.timeout_s)
                sock.sendall((json.dumps(req) + "\n").encode("utf-8"))
                chunks: list[bytes] = []
                while True:
                    chunk = sock.recv(4096)
                    if not chunk:
                        break
                    chunks.append(chunk)
                    if b"\n" in chunk:
                        break
            raw = b"".join(chunks).decode("utf-8", errors="replace").strip()
            parsed = json.loads(raw) if raw else {}
            return AdminCommandResult(
                timestamp=time.monotonic(),
                command=str(parsed.get("command", command)),
                ok=bool(parsed.get("ok", False)),
                message=str(parsed.get("message", "")),
                data=parsed.get("data"),
            )
        except Exception as exc:
            return AdminCommandResult(
                timestamp=now,
                command=command,
                ok=False,
                message=f"admin request failed: {exc}",
                data=None,
            )

    def status(self) -> AdminCommandResult:
        return self.send_command("status")

    def restart_service(self, service_name: str) -> AdminCommandResult:
        return self.send_command("restart_service", target=service_name)

    def reboot(self) -> AdminCommandResult:
        return self.send_command("reboot")

    def power_off(self) -> AdminCommandResult:
        return self.send_command("power_off")


class AdminService(ThreadService):
    """Listens to ADMIN_COMMAND_REQUEST on the EventBus and publishes ADMIN_COMMAND_RESULT."""

    def __init__(self, bus: MessageBus, admin_config: dict[str, Any]) -> None:
        super().__init__("AdminService")
        self._bus = bus
        self._client = AdminClient(
            host=str(admin_config.get("host", "127.0.0.1")),
            port=int(admin_config.get("port", 14660)),
            timeout_s=float(admin_config.get("timeout_s", 2.0)),
        )
        self._bus.subscribe(Topics.ADMIN_COMMAND_REQUEST, self._on_request)

    @property
    def client(self) -> AdminClient:
        return self._client

    def _on_request(self, req: Any) -> None:
        cmd = str(getattr(req, "command", "")).strip()
        target = getattr(req, "target", None)
        result = self._client.send_command(cmd, target=target)
        self._bus.publish(Topics.ADMIN_COMMAND_RESULT, result)

    def run(self) -> None:
        while not self._stop_evt.wait(0.2):
            pass