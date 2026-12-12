from __future__ import annotations

import logging
import socket
import threading
import time
from collections import deque
from dataclasses import dataclass

from gcs.core.interfaces import MessageBus
from gcs.core.service import ThreadService
from gcs.video.messages import (
    HEADER_SIZE,
    TOPIC_VIDEO_FRAME,
    TOPIC_VIDEO_STATUS,
    CameraState,
    CameraStatus,
    VideoFrame,
    unpack_video_packet,
)

log = logging.getLogger(__name__)


@dataclass
class ReceiverConfig:
    bind_host: str = "0.0.0.0"
    bind_port: int = 7441
    offline_timeout: float = 1.5
    max_queued_per_cam: int = 1
    status_interval: float = 0.5


class VideoReceiverService(ThreadService):
    def __init__(self, bus: MessageBus, config: ReceiverConfig | None = None) -> None:
        super().__init__("VideoReceiver")
        self._bus = bus
        self._cfg = config or ReceiverConfig()
        self._max_q = max(1, int(self._cfg.max_queued_per_cam))
        self._sock: socket.socket | None = None
        self._bound_port: int = self._cfg.bind_port
        self._bound_evt = threading.Event()
        self._lock = threading.Lock()
        self._queues: dict[int, deque[VideoFrame]] = {}
        self._dropped: dict[int, int] = {}
        self._frame_times: dict[int, list[float]] = {}
        self._last_seen: dict[int, float] = {}
        self._last_seq: dict[int, int] = {}
        self._last_latency: dict[int, int | None] = {}
        self._state: dict[int, CameraState] = {}
        self._threads: list[threading.Thread] = []

    @property
    def bound_port(self) -> int:
        with self._lock:
            return self._bound_port

    def wait_until_bound(self, timeout: float = 1.5) -> int:
        self._bound_evt.wait(timeout=timeout)
        return self.bound_port

    def latest_frame(self, cam_id: int) -> VideoFrame | None:
        with self._lock:
            q = self._queues.get(cam_id)
            return q[-1] if q else None

    def pop_frame(self, cam_id: int) -> VideoFrame | None:
        with self._lock:
            q = self._queues.get(cam_id)
            return q.popleft() if q else None

    def dropped_frames(self, cam_id: int) -> int:
        with self._lock:
            return self._dropped.get(cam_id, 0)

    def _open_server(self) -> socket.socket:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind((self._cfg.bind_host, self._cfg.bind_port))
        srv.listen(8)
        srv.settimeout(0.1)
        with self._lock:
            self._bound_port = int(srv.getsockname()[1])
        self._bound_evt.set()
        return srv

    def _recv_exact(self, conn: socket.socket, nbytes: int) -> bytes | None:
        chunks = bytearray()
        while len(chunks) < nbytes and not self._stop_evt.is_set():
            try:
                chunk = conn.recv(nbytes - len(chunks))
            except TimeoutError:
                continue
            except OSError:
                return None
            if not chunk:
                return None
            chunks.extend(chunk)
        return bytes(chunks) if len(chunks) == nbytes else None

    def _handle_client(self, conn: socket.socket) -> None:
        conn.settimeout(0.2)
        try:
            while not self._stop_evt.is_set():
                hdr = self._recv_exact(conn, HEADER_SIZE)
                if hdr is None:
                    break
                size = int.from_bytes(hdr[-4:], "big")
                body = self._recv_exact(conn, size)
                if body is None:
                    break
                try:
                    pkt = unpack_video_packet(hdr + body)
                except ValueError:
                    log.debug("Dropping invalid video packet", exc_info=True)
                    continue
                self._on_packet(
                    pkt.cam_id, pkt.seq, pkt.timestamp_ms, pkt.width, pkt.height, pkt.jpeg_data
                )
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _on_packet(
        self,
        cam_id: int,
        seq: int,
        timestamp_ms: int,
        width: int,
        height: int,
        jpeg_data: bytes,
    ) -> None:
        now_mono = time.monotonic()
        now_ms = int(time.time() * 1000)
        latency = max(0, now_ms - timestamp_ms) if timestamp_ms > 0 else None
        frame = VideoFrame(
            cam_id=cam_id,
            seq=seq,
            timestamp_ms=timestamp_ms,
            width=width,
            height=height,
            jpeg_data=jpeg_data,
            received_monotonic=now_mono,
        )
        with self._lock:
            q = self._queues.setdefault(cam_id, deque(maxlen=self._max_q))
            if len(q) == q.maxlen:
                self._dropped[cam_id] = self._dropped.get(cam_id, 0) + 1
            q.append(frame)
            self._last_seen[cam_id] = now_mono
            self._last_seq[cam_id] = seq
            self._last_latency[cam_id] = latency
            self._state[cam_id] = CameraState.ONLINE
            times = [t for t in self._frame_times.get(cam_id, []) if now_mono - t <= 1.0]
            times.append(now_mono)
            self._frame_times[cam_id] = times
            status = CameraStatus(
                cam_id=cam_id,
                state=CameraState.ONLINE,
                seq=seq,
                fps=float(len(times)),
                latency_ms=latency,
                last_seen_monotonic=now_mono,
            )
        self._bus.publish(TOPIC_VIDEO_FRAME, frame)
        self._bus.publish(TOPIC_VIDEO_STATUS, status)

    def _emit_statuses(self) -> None:
        now_mono = time.monotonic()
        out: list[CameraStatus] = []
        with self._lock:
            for cam_id, last_seen in list(self._last_seen.items()):
                if now_mono - last_seen >= self._cfg.offline_timeout:
                    state = CameraState.OFFLINE
                    fps = 0.0
                else:
                    state = self._state.get(cam_id, CameraState.ONLINE)
                    times = [t for t in self._frame_times.get(cam_id, []) if now_mono - t <= 1.0]
                    self._frame_times[cam_id] = times
                    fps = float(len(times))
                self._state[cam_id] = state
                out.append(
                    CameraStatus(
                        cam_id=cam_id,
                        state=state,
                        seq=self._last_seq.get(cam_id, 0),
                        fps=fps,
                        latency_ms=self._last_latency.get(cam_id),
                        last_seen_monotonic=last_seen,
                    )
                )
        for st in out:
            self._bus.publish(TOPIC_VIDEO_STATUS, st)

    def run(self) -> None:
        self._sock = self._open_server()
        last_status = 0.0
        try:
            while not self._stop_evt.is_set():
                try:
                    conn, _ = self._sock.accept()
                    t = threading.Thread(
                        target=self._handle_client,
                        args=(conn,),
                        name=f"VideoClient-{self._bound_port}",
                        daemon=True,
                    )
                    t.start()
                    self._threads.append(t)
                except TimeoutError:
                    pass
                except OSError:
                    if not self._stop_evt.is_set():
                        log.warning("Video accept error", exc_info=True)
                    break
                now = time.monotonic()
                if now - last_status >= self._cfg.status_interval:
                    last_status = now
                    self._emit_statuses()
        finally:
            if self._sock is not None:
                try:
                    self._sock.close()
                except OSError:
                    pass
                self._sock = None
