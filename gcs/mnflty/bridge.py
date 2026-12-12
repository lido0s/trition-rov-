from __future__ import annotations

import logging
import socket
import threading
from collections.abc import Callable
from dataclasses import dataclass, field

from gcs.mnflty.protocol import (
    ErrorCode,
    ProtocolError,
    WireFrame,
    WireReply,
    decode_frame,
    decode_reply,
    encode_frame,
    encode_reply,
)

try:
    import serial  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    serial = None


class SerialPortLike:
    """Minimal interface for real Serial ports or fakes in tests."""

    is_open: bool

    def write(self, data: bytes) -> int: ...
    def readline(self) -> bytes: ...
    def close(self) -> None: ...


SerialFactory = Callable[[str, int, float], SerialPortLike]


def default_serial_factory(port: str, baudrate: int, timeout: float) -> SerialPortLike:
    if serial is None:
        raise RuntimeError("pyserial is not installed")
    return serial.Serial(port=port, baudrate=baudrate, timeout=timeout)


@dataclass
class BridgeConfig:
    host: str = "0.0.0.0"
    port: int = 7331
    serial_port: str = "COM3"
    baudrate: int = 115200
    serial_timeout: float = 0.25
    reconnect_delay: float = 1.0
    log_file: str | None = None


@dataclass
class _ClientConn:
    conn: socket.socket
    addr: tuple[str, int]
    lock: threading.Lock = field(default_factory=threading.Lock)

    def send_line(self, raw: bytes) -> bool:
        payload = raw if raw.endswith(b"\n") else raw + b"\n"
        with self.lock:
            try:
                self.conn.sendall(payload)
                return True
            except OSError:
                return False

    def close(self) -> None:
        with self.lock:
            try:
                self.conn.close()
            except OSError:
                pass


class MnfltyBridge:
    """Bottomside TCP-to-PySerial bridge with multi-client TCP, reconnect, and traffic logs."""

    def __init__(
        self,
        config: BridgeConfig,
        serial_factory: SerialFactory = default_serial_factory,
        logger: logging.Logger | None = None,
    ) -> None:
        self.config = config
        self._serial_factory = serial_factory
        self._logger = logger or self._build_logger(config.log_file)
        self._stop_event = threading.Event()
        self._server_sock: socket.socket | None = None
        self._clients_lock = threading.Lock()
        self._clients: list[_ClientConn] = []
        self._serial_lock = threading.Lock()
        self._serial_port: SerialPortLike | None = None
        self._threads: list[threading.Thread] = []
        self._bound_port: int = config.port

    @property
    def bound_port(self) -> int:
        return self._bound_port

    @property
    def client_count(self) -> int:
        with self._clients_lock:
            return len(self._clients)

    @property
    def serial_connected(self) -> bool:
        with self._serial_lock:
            port = self._serial_port
            return port is not None and bool(getattr(port, "is_open", True))

    @staticmethod
    def _build_logger(log_file: str | None) -> logging.Logger:
        lg = logging.getLogger("mnflty.bridge")
        lg.setLevel(logging.INFO)
        lg.propagate = False
        if not lg.handlers:
            fmt = logging.Formatter(
                "%(asctime)s.%(msecs)03d [%(levelname)s] %(message)s", "%H:%M:%S"
            )
            sh = logging.StreamHandler()
            sh.setFormatter(fmt)
            lg.addHandler(sh)
            if log_file:
                fh = logging.FileHandler(log_file, encoding="utf-8")
                fh.setFormatter(fmt)
                lg.addHandler(fh)
        return lg

    def _log_traffic(self, direction: str, data: bytes) -> None:
        text = data.decode("ascii", errors="replace").rstrip("\r\n")
        self._logger.info("TRAFFIC %s %s", direction, text)

    def start(self) -> None:
        if self._threads:
            return
        self._stop_event.clear()

        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.settimeout(0.25)
        srv.bind((self.config.host, self.config.port))
        srv.listen(16)
        self._server_sock = srv
        self._bound_port = int(srv.getsockname()[1])

        accept_t = threading.Thread(
            target=self._accept_loop, name="mnflty-bridge-accept", daemon=True
        )
        serial_t = threading.Thread(
            target=self._serial_loop, name="mnflty-bridge-serial", daemon=True
        )
        self._threads = [accept_t, serial_t]
        for t in self._threads:
            t.start()
        self._logger.info(
            "MNFLTY bridge listening on %s:%s (serial=%s)",
            self.config.host,
            self._bound_port,
            self.config.serial_port,
        )

    def stop(self, timeout: float = 2.0) -> None:
        self._stop_event.set()
        if self._server_sock is not None:
            try:
                self._server_sock.close()
            except OSError:
                pass
            self._server_sock = None

        with self._clients_lock:
            clients = list(self._clients)
            self._clients.clear()
        for c in clients:
            c.close()

        self._close_serial()

        for t in self._threads:
            t.join(timeout=timeout)
        self._threads.clear()

    def _close_serial(self) -> None:
        with self._serial_lock:
            port = self._serial_port
            self._serial_port = None
        if port is not None:
            try:
                port.close()
            except Exception:
                pass

    def _broadcast_to_clients(self, raw_line: bytes) -> None:
        dead: list[_ClientConn] = []
        with self._clients_lock:
            snapshot = list(self._clients)
        for client in snapshot:
            if not client.send_line(raw_line):
                dead.append(client)
        if dead:
            with self._clients_lock:
                self._clients = [c for c in self._clients if c not in dead]
            for c in dead:
                c.close()

    def _write_serial(self, raw_line: bytes) -> bool:
        line = raw_line if raw_line.endswith(b"\n") else raw_line + b"\n"
        with self._serial_lock:
            port = self._serial_port
            if port is None or not getattr(port, "is_open", True):
                return False
            try:
                port.write(line)
                self._log_traffic("TCP->SER", line)
                return True
            except Exception as exc:
                self._logger.warning("Serial write failed (%s); closing port", exc)
                try:
                    port.close()
                except Exception:
                    pass
                self._serial_port = None
                return False

    def _accept_loop(self) -> None:
        assert self._server_sock is not None
        while not self._stop_event.is_set():
            try:
                conn, addr = self._server_sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            conn.settimeout(0.25)
            client = _ClientConn(conn=conn, addr=(str(addr[0]), int(addr[1])))
            with self._clients_lock:
                self._clients.append(client)
            self._logger.info("TCP client connected from %s:%s", client.addr[0], client.addr[1])
            t = threading.Thread(
                target=self._client_rx_loop,
                args=(client,),
                name=f"mnflty-tcp-{client.addr[0]}:{client.addr[1]}",
                daemon=True,
            )
            t.start()

    def _client_rx_loop(self, client: _ClientConn) -> None:
        buf = b""
        try:
            while not self._stop_event.is_set():
                try:
                    chunk = client.conn.recv(1024)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    raw_line, buf = buf.split(b"\n", 1)
                    line = raw_line + b"\n"
                    self._log_traffic("TCP<-RX", line)
                    try:
                        frame: WireFrame = decode_frame(line)
                    except ProtocolError as exc:
                        err_reply = encode_reply(
                            WireReply(
                                ok=False,
                                seq=0,
                                error_code=int(exc.code),
                                message=exc.message,
                            )
                        )
                        client.send_line(err_reply)
                        self._log_traffic("TCP->TX(ERR)", err_reply)
                        continue

                    encoded = encode_frame(frame)
                    if not self._write_serial(encoded):
                        err_reply = encode_reply(
                            WireReply(
                                ok=False,
                                seq=frame.seq,
                                error_code=int(ErrorCode.SERIAL_FAULT),
                                message="serial disconnected",
                            )
                        )
                        client.send_line(err_reply)
                        self._log_traffic("TCP->TX(ERR)", err_reply)
        finally:
            with self._clients_lock:
                if client in self._clients:
                    self._clients.remove(client)
            client.close()
            self._logger.info("TCP client disconnected %s:%s", client.addr[0], client.addr[1])

    def _serial_loop(self) -> None:
        while not self._stop_event.is_set():
            if not self.serial_connected:
                try:
                    port = self._serial_factory(
                        self.config.serial_port,
                        self.config.baudrate,
                        self.config.serial_timeout,
                    )
                    with self._serial_lock:
                        self._serial_port = port
                    self._logger.info("Serial port connected: %s", self.config.serial_port)
                except Exception as exc:
                    self._logger.warning(
                        "Serial open failed (%s); retrying in %.2fs",
                        exc,
                        self.config.reconnect_delay,
                    )
                    self._stop_event.wait(self.config.reconnect_delay)
                    continue

            with self._serial_lock:
                port = self._serial_port
            if port is None:
                continue

            try:
                raw = port.readline()
            except Exception as exc:
                self._logger.warning("Serial read error (%s); reconnecting", exc)
                self._close_serial()
                self._stop_event.wait(self.config.reconnect_delay)
                continue

            if not raw:
                continue

            if not raw.endswith(b"\n"):
                raw = raw + b"\n"

            self._log_traffic("SER<-RX", raw)
            try:
                reply = decode_reply(raw)
                normalized = encode_reply(reply)
            except ProtocolError:
                normalized = raw

            self._log_traffic("SER->TCP", normalized)
            self._broadcast_to_clients(normalized)
