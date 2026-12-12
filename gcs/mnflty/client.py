from __future__ import annotations

import logging
import socket
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from gcs.mnflty.messages import (
    TOPIC_MNFLTY_COMMAND,
    TOPIC_MNFLTY_ERROR,
    TOPIC_MNFLTY_REPLY,
    TOPIC_MNFLTY_STATE,
    MnfltyConnectionState,
    MnfltyErrorEvent,
    MnfltyLinkState,
    PayloadCommand,
    PayloadReply,
)
from gcs.mnflty.protocol import (
    MAX_SEQ,
    ActionId,
    ErrorCode,
    ProtocolError,
    WireFrame,
    decode_reply,
    encode_frame,
    validate_action_id,
    validate_payload_id,
    validate_value,
)


class BusPublisherLike:
    def publish(self, topic: str, payload: Any) -> None: ...
    def subscribe(self, topic: str, callback: Callable[[Any], None]) -> None: ...


class BaseServiceLike:
    """Compatible with a ThreadService interface providing start()/stop()."""

    def start(self) -> None: ...
    def stop(self) -> None: ...


@dataclass
class MnfltyClientConfig:
    host: str = "127.0.0.1"
    port: int = 7331
    connect_timeout: float = 1.0
    io_timeout: float = 0.25
    reply_timeout: float = 1.5
    heartbeat_interval: float = 1.0
    reconnect_initial_delay: float = 0.25
    reconnect_max_delay: float = 5.0
    max_consecutive_failures: int = 3


class MnfltyClientService:
    """GCS-side MNFLTY client service publishing link state, replies, and errors to the bus."""

    def __init__(
        self,
        bus: BusPublisherLike,
        config: MnfltyClientConfig | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self._bus = bus
        self.config = config or MnfltyClientConfig()
        self._logger = logger or logging.getLogger("mnflty.client")

        self._stop_event = threading.Event()
        self._sock_lock = threading.Lock()
        self._sock: socket.socket | None = None
        self._seq_lock = threading.Lock()
        self._seq = 0

        self._pending_lock = threading.Lock()
        self._pending_sent_at: dict[int, float] = {}
        self._failures = 0
        self._state = MnfltyConnectionState.DISCONNECTED
        self._threads: list[threading.Thread] = []
        self._subscribed = False

    @property
    def state(self) -> MnfltyConnectionState:
        return self._state

    def _next_seq(self) -> int:
        with self._seq_lock:
            self._seq = (self._seq % MAX_SEQ) + 1
            return self._seq

    def _publish_state(self, state: MnfltyConnectionState, detail: str = "") -> None:
        self._state = state
        self._bus.publish(
            TOPIC_MNFLTY_STATE,
            MnfltyLinkState(
                state=state,
                host=self.config.host,
                port=self.config.port,
                detail=detail,
                consecutive_failures=self._failures,
            ),
        )

    def _publish_error(self, code: int, message: str, seq: int | None = None) -> None:
        self._bus.publish(
            TOPIC_MNFLTY_ERROR,
            MnfltyErrorEvent(code=code, message=message, seq=seq),
        )

    def start(self) -> None:
        if self._threads:
            return
        self._stop_event.clear()
        if not self._subscribed:
            self._bus.subscribe(TOPIC_MNFLTY_COMMAND, self._on_bus_command)
            self._subscribed = True

        worker = threading.Thread(target=self._run_loop, name="mnflty-client", daemon=True)
        self._threads = [worker]
        worker.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop_event.set()
        self._close_socket()
        for t in self._threads:
            t.join(timeout=timeout)
        self._threads.clear()
        self._publish_state(MnfltyConnectionState.DISCONNECTED, "stopped")

    def _close_socket(self) -> None:
        with self._sock_lock:
            sock = self._sock
            self._sock = None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    def send_command(
        self,
        payload_id: int,
        action_id: int,
        value: int = 0,
        seq: int | None = None,
    ) -> int:
        validate_payload_id(payload_id)
        validate_action_id(action_id)
        validate_value(value)
        frame_seq = seq if seq is not None else self._next_seq()
        frame = WireFrame(
            seq=frame_seq,
            payload_id=int(payload_id),
            action_id=int(action_id),
            value=int(value),
        )
        encoded = encode_frame(frame)

        with self._sock_lock:
            sock = self._sock
            if sock is None:
                raise ConnectionError("MNFLTY client is not connected")
            try:
                sock.sendall(encoded)
            except OSError as exc:
                self._close_socket()
                raise ConnectionError(f"failed sending MNFLTY frame: {exc}") from exc

        with self._pending_lock:
            self._pending_sent_at[frame_seq] = time.monotonic()
        return frame_seq

    def _on_bus_command(self, msg: Any) -> None:
        if not isinstance(msg, PayloadCommand):
            return
        try:
            self.send_command(
                payload_id=msg.payload_id,
                action_id=msg.action_id,
                value=msg.value,
                seq=msg.seq,
            )
        except Exception as exc:
            self._failures += 1
            self._publish_error(int(ErrorCode.SERIAL_FAULT), str(exc), seq=msg.seq)
            if self._failures >= self.config.max_consecutive_failures:
                self._publish_state(MnfltyConnectionState.DEGRADED, str(exc))

    def _connect_once(self) -> socket.socket | None:
        self._publish_state(MnfltyConnectionState.CONNECTING, "connecting")
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(self.config.connect_timeout)
        try:
            sock.connect((self.config.host, self.config.port))
            sock.settimeout(self.config.io_timeout)
            with self._sock_lock:
                self._sock = sock
            self._failures = 0
            self._publish_state(MnfltyConnectionState.CONNECTED, "connected")
            return sock
        except OSError as exc:
            try:
                sock.close()
            except OSError:
                pass
            self._failures += 1
            next_state = (
                MnfltyConnectionState.DEGRADED
                if self._failures >= self.config.max_consecutive_failures
                else MnfltyConnectionState.DISCONNECTED
            )
            self._publish_state(next_state, str(exc))
            return None

    def _expire_timed_out_commands(self) -> None:
        now = time.monotonic()
        expired: list[int] = []
        with self._pending_lock:
            for seq, sent_at in list(self._pending_sent_at.items()):
                if now - sent_at > self.config.reply_timeout:
                    expired.append(seq)
                    del self._pending_sent_at[seq]
        for seq in expired:
            self._failures += 1
            self._publish_error(
                int(ErrorCode.SERIAL_FAULT),
                f"reply timeout after {self.config.reply_timeout:.2f}s",
                seq=seq,
            )
            over_limit = self._failures >= self.config.max_consecutive_failures
            if over_limit and self._state == MnfltyConnectionState.CONNECTED:
                self._publish_state(MnfltyConnectionState.DEGRADED, "reply timeout")

    def _handle_line(self, raw_line: bytes) -> None:
        try:
            reply = decode_reply(raw_line)
        except ProtocolError as exc:
            self._publish_error(int(exc.code), exc.message)
            return

        rtt_ms: float | None = None
        with self._pending_lock:
            sent_at = self._pending_sent_at.pop(reply.seq, None)
        if sent_at is not None:
            rtt_ms = (time.monotonic() - sent_at) * 1000.0

        self._failures = 0
        if self._state != MnfltyConnectionState.CONNECTED:
            self._publish_state(MnfltyConnectionState.CONNECTED, "recovered")

        self._bus.publish(
            TOPIC_MNFLTY_REPLY,
            PayloadReply(
                ok=reply.ok,
                seq=reply.seq,
                payload_id=reply.payload_id,
                action_id=reply.action_id,
                value=reply.value,
                error_code=reply.error_code,
                message=reply.message,
                rtt_ms=rtt_ms,
            ),
        )
        if not reply.ok:
            self._publish_error(reply.error_code, reply.message, seq=reply.seq)

    def _run_loop(self) -> None:
        backoff = self.config.reconnect_initial_delay
        buf = b""

        while not self._stop_event.is_set():
            sock = self._connect_once()
            if sock is None:
                self._stop_event.wait(backoff)
                backoff = min(backoff * 2.0, self.config.reconnect_max_delay)
                continue

            backoff = self.config.reconnect_initial_delay
            last_hb = 0.0
            buf = b""

            while not self._stop_event.is_set():
                now = time.monotonic()
                hb_due = (now - last_hb) >= self.config.heartbeat_interval
                if self.config.heartbeat_interval > 0 and hb_due:
                    try:
                        self.send_command(
                            payload_id=1,
                            action_id=int(ActionId.HEARTBEAT),
                            value=0,
                        )
                        last_hb = now
                    except ConnectionError as exc:
                        self._logger.warning("Heartbeat failed: %s", exc)
                        break

                self._expire_timed_out_commands()

                try:
                    chunk = sock.recv(1024)
                except socket.timeout:
                    continue
                except OSError:
                    break

                if not chunk:
                    break

                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    if line.strip():
                        self._handle_line(line + b"\n")

            self._close_socket()
            if not self._stop_event.is_set():
                self._publish_state(MnfltyConnectionState.DISCONNECTED, "connection lost")
                self._stop_event.wait(backoff)
                backoff = min(backoff * 2.0, self.config.reconnect_max_delay)
