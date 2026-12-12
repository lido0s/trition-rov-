from __future__ import annotations

import importlib
import logging
import socket
import time
from dataclasses import dataclass, field

from gcs.core.service import ThreadService
from gcs.video.messages import MAX_CAMERAS, pack_video_packet

log = logging.getLogger(__name__)


@dataclass
class CameraSourceSpec:
    cam_id: int
    device_index: int = 0
    width: int = 640
    height: int = 480
    jpeg_quality: int = 75
    fps: float = 30.0


@dataclass
class StreamerConfig:
    host: str = "127.0.0.1"
    port: int = 7441
    cameras: list[CameraSourceSpec] = field(default_factory=list)


class CameraStreamer(ThreadService):
    def __init__(self, config: StreamerConfig | None = None) -> None:
        super().__init__("CameraStreamer")
        self._cfg = config or StreamerConfig()

    def _try_cv2(self):
        try:
            return importlib.import_module("cv2")
        except ImportError:
            return None

    def run(self) -> None:
        cv2 = self._try_cv2()
        caps = []
        if cv2 is not None:
            for spec in self._cfg.cameras[:MAX_CAMERAS]:
                cap = cv2.VideoCapture(spec.device_index)
                if cap is not None and cap.isOpened():
                    cap.set(cv2.CAP_PROP_FRAME_WIDTH, spec.width)
                    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, spec.height)
                    caps.append((spec, cap))
        sock: socket.socket | None = None
        seq = 0
        try:
            while not self._stop_evt.is_set():
                if sock is None:
                    try:
                        sock = socket.create_connection(
                            (self._cfg.host, self._cfg.port), timeout=0.5
                        )
                    except OSError:
                        self._stop_evt.wait(0.25)
                        continue
                if not caps:
                    self._stop_evt.wait(0.1)
                    continue
                for spec, cap in caps:
                    if self._stop_evt.is_set():
                        break
                    ok, frame = cap.read()
                    if not ok or frame is None or cv2 is None:
                        continue
                    enc_ok, buf = cv2.imencode(
                        ".jpg",
                        frame,
                        [int(cv2.IMWRITE_JPEG_QUALITY), int(spec.jpeg_quality)],
                    )
                    if not enc_ok:
                        continue
                    seq += 1
                    pkt = pack_video_packet(
                        spec.cam_id,
                        seq,
                        int(time.time() * 1000),
                        spec.width,
                        spec.height,
                        buf.tobytes(),
                    )
                    try:
                        sock.sendall(pkt)
                    except OSError:
                        try:
                            sock.close()
                        except OSError:
                            pass
                        sock = None
                        break
                self._stop_evt.wait(0.03)
        finally:
            for _, cap in caps:
                try:
                    cap.release()
                except Exception:
                    pass
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
