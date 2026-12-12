from __future__ import annotations

import logging
import socket
import threading
import time
from dataclasses import dataclass, field
from typing import Any

import pytest

from gcs.mnflty.bridge import BridgeConfig, MnfltyBridge
from gcs.mnflty.client import MnfltyClientConfig, MnfltyClientService
from gcs.mnflty.messages import (
    TOPIC_MNFLTY_COMMAND,
    TOPIC_MNFLTY_ERROR,
    TOPIC_MNFLTY_REPLY,
    TOPIC_MNFLTY_STATE,
    MnfltyConnectionState,
    PayloadCommand,
)
from gcs.mnflty.protocol import (
    ActionId,
    ErrorCode,
    PayloadId,
    ProtocolError,
    WireFrame,
    WireReply,
    decode_frame,
    decode_reply,
    encode_frame,
    encode_reply,
)


class FakeBus:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subscribers: dict[str, list[Any]] = {}
        self.events: list[tuple[str, Any]] = []

    def subscribe(self, topic: str, callback: Any) -> None:
        with self._lock:
            self._subscribers.setdefault(topic, []).append(callback)

    def publish(self, topic: str, payload: Any) -> None:
        with self._lock:
            self.events.append((topic, payload))
            callbacks = list(self._subscribers.get(topic, []))
        for cb in callbacks:
            cb(payload)

    def by_topic(self, topic: str) -> list[Any]:
        with self._lock:
            return [payload for t, payload in self.events if t == topic]


@dataclass
class FakeSerialPort:
    port: str
    baudrate: int
    timeout: float
    fail_on_next_read: bool = False
    is_open: bool = True
    written: list[bytes] = field(default_factory=list)
    _incoming: list[bytes] = field(default_factory=list)
    _cond: threading.Condition = field(default_factory=threading.Condition)
    _closed_event: threading.Event = field(default_factory=threading.Event)

    def push_reply(self, line: bytes) -> None:
        with self._cond:
            self._incoming.append(line)
            self._cond.notify_all()

    def write(self, data: bytes) -> int:
        with self._cond:
            if not self.is_open:
                raise OSError("serial closed")
            self.written.append(data)
            return len(data)

    def readline(self) -> bytes:
        with self._cond:
            if self.fail_on_next_read:
                self.fail_on_next_read = False
                raise OSError("usb disconnect")
            deadline = time.monotonic() + max(self.timeout, 0.05)
            while not self._incoming and self.is_open and not self._closed_event.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return b""
                self._cond.wait(timeout=remaining)
            if self._incoming:
                return self._incoming.pop(0)
            return b""

    def close(self) -> None:
        with self._cond:
            self.is_open = False
            self._closed_event.set()
            self._cond.notify_all()


def _wait_until(predicate: Any, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return bool(predicate())


def test_protocol_encode_decode_and_validation() -> None:
    for pid in (
        PayloadId.GRIPPER_1,
        PayloadId.GRIPPER_2,
        PayloadId.PUMP_1,
        PayloadId.PUMP_2,
    ):
        frame = WireFrame(
            seq=12,
            payload_id=int(pid),
            action_id=int(ActionId.OPEN_OR_FWD),
            value=200,
        )
        assert decode_frame(encode_frame(frame)) == frame

    reply = WireReply(
        ok=True,
        seq=12,
        payload_id=int(PayloadId.PUMP_1),
        action_id=int(ActionId.SET_VALUE),
        value=150,
    )
    assert decode_reply(encode_reply(reply)) == reply

    err = WireReply(
        ok=False,
        seq=12,
        error_code=int(ErrorCode.OUT_OF_RANGE),
        message="value out of range",
    )
    decoded_err = decode_reply(encode_reply(err))
    assert not decoded_err.ok
    assert decoded_err.error_code == int(ErrorCode.OUT_OF_RANGE)

    with pytest.raises(ProtocolError) as exc_info:
        decode_frame(b"MSG 1 99 1 0\n")
    assert exc_info.value.code == ErrorCode.UNKNOWN_PAYLOAD

    with pytest.raises(ProtocolError) as range_exc:
        encode_frame(WireFrame(seq=1, payload_id=1, action_id=1, value=999))
    assert range_exc.value.code == ErrorCode.OUT_OF_RANGE


def test_bridge_multiclient_reconnect_and_logs(tmp_path: Any) -> None:
    ports: list[FakeSerialPort] = []
    ports_lock = threading.Lock()

    def serial_factory(port: str, baudrate: int, timeout: float) -> FakeSerialPort:
        p = FakeSerialPort(port=port, baudrate=baudrate, timeout=timeout)
        with ports_lock:
            ports.append(p)
        return p

    log_path = tmp_path / "mnflty_bridge.log"
    bridge = MnfltyBridge(
        config=BridgeConfig(
            host="127.0.0.1",
            port=0,
            serial_port="FAKE_USB",
            baudrate=115200,
            serial_timeout=0.05,
            reconnect_delay=0.05,
            log_file=str(log_path),
        ),
        serial_factory=serial_factory,
    )
    bridge.start()

    c1 = socket.create_connection(("127.0.0.1", bridge.bound_port), timeout=1.0)
    c2 = socket.create_connection(("127.0.0.1", bridge.bound_port), timeout=1.0)
    c1.settimeout(1.0)
    c2.settimeout(1.0)

    try:
        assert _wait_until(lambda: len(ports) >= 1 and ports[0].is_open)
        first_port = ports[0]

        c1.sendall(b"MSG 7 1 2 255\n")
        assert _wait_until(lambda: len(first_port.written) == 1)
        assert first_port.written[0] == b"MSG 7 1 2 255\n"

        first_port.push_reply(b"OK 7 1 2 255\n")
        assert c1.recv(1024) == b"OK 7 1 2 255\n"
        assert c2.recv(1024) == b"OK 7 1 2 255\n"

        with first_port._cond:
            first_port.fail_on_next_read = True
            first_port._cond.notify_all()

        assert _wait_until(lambda: len(ports) >= 2 and ports[1].is_open)
        second_port = ports[1]
        c2.sendall(b"MSG 8 3 4 120\n")
        assert _wait_until(lambda: len(second_port.written) == 1)
        assert second_port.written[0] == b"MSG 8 3 4 120\n"
    finally:
        c1.close()
        c2.close()
        bridge.stop()
        lg = logging.getLogger("mnflty.bridge")
        for h in list(lg.handlers):
            h.close()
            lg.removeHandler(h)

    log_text = log_path.read_text(encoding="utf-8")
    assert "TRAFFIC TCP<-RX MSG 7 1 2 255" in log_text
    assert "TRAFFIC SER->TCP OK 7 1 2 255" in log_text


def test_client_heartbeat_timeout_and_reconnect() -> None:
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    srv.settimeout(0.1)
    port = int(srv.getsockname()[1])

    received_lines: list[bytes] = []
    recv_lock = threading.Lock()
    stop_srv = threading.Event()
    active_conns: list[socket.socket] = []

    def serve() -> None:
        while not stop_srv.is_set():
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            conn.settimeout(0.1)
            with recv_lock:
                active_conns.append(conn)
            buf = b""
            while not stop_srv.is_set():
                try:
                    data = conn.recv(1024)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if not data:
                    break
                buf += data
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    full = line + b"\n"
                    with recv_lock:
                        received_lines.append(full)
                    parts = line.decode("ascii", errors="ignore").split()
                    if len(parts) == 5 and parts[0] == "MSG":
                        seq_s, pid_s, act_s, val_s = parts[1], parts[2], parts[3], parts[4]
                        if act_s == str(int(ActionId.HEARTBEAT)) or seq_s == "5":
                            reply = f"OK {seq_s} {pid_s} {act_s} {val_s}\n".encode("ascii")
                            try:
                                conn.sendall(reply)
                            except OSError:
                                break
            try:
                conn.close()
            except OSError:
                pass

    srv_thread = threading.Thread(target=serve, daemon=True)
    srv_thread.start()

    bus = FakeBus()
    client = MnfltyClientService(
        bus=bus,
        config=MnfltyClientConfig(
            host="127.0.0.1",
            port=port,
            connect_timeout=0.2,
            io_timeout=0.05,
            reply_timeout=0.15,
            heartbeat_interval=0.12,
            reconnect_initial_delay=0.05,
            reconnect_max_delay=0.2,
            max_consecutive_failures=2,
        ),
    )
    client.start()

    try:
        assert _wait_until(lambda: client.state == MnfltyConnectionState.CONNECTED)
        assert _wait_until(
            lambda: any(
                f" {int(ActionId.HEARTBEAT)} " in line.decode("ascii", errors="ignore")
                for line in received_lines
            )
        )
        bus.publish(
            TOPIC_MNFLTY_COMMAND,
            PayloadCommand(
                payload_id=int(PayloadId.GRIPPER_1),
                action_id=int(ActionId.OPEN_OR_FWD),
                value=255,
                seq=5,
            ),
        )
        assert _wait_until(
            lambda: any(getattr(r, "seq", None) == 5 for r in bus.by_topic(TOPIC_MNFLTY_REPLY))
        )
        bus.publish(
            TOPIC_MNFLTY_COMMAND,
            PayloadCommand(
                payload_id=int(PayloadId.PUMP_2),
                action_id=int(ActionId.STOP),
                value=0,
                seq=99,
            ),
        )
        assert _wait_until(
            lambda: any(getattr(e, "seq", None) == 99 for e in bus.by_topic(TOPIC_MNFLTY_ERROR))
        )
        with recv_lock:
            for c in active_conns:
                try:
                    c.close()
                except OSError:
                    pass
        assert _wait_until(
            lambda: any(
                s.state == MnfltyConnectionState.DISCONNECTED
                for s in bus.by_topic(TOPIC_MNFLTY_STATE)
            )
        )
        assert _wait_until(lambda: client.state == MnfltyConnectionState.CONNECTED)
    finally:
        client.stop()
        stop_srv.set()
        with recv_lock:
            for c in active_conns:
                try:
                    c.close()
                except OSError:
                    pass
        srv.close()
        srv_thread.join(timeout=1.0)
