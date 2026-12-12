from __future__ import annotations

import socket
import threading
import time
from typing import Any

from gcs.video.messages import (
    TOPIC_VIDEO_FRAME,
    TOPIC_VIDEO_STATUS,
    CameraState,
    VideoFrame,
    pack_video_packet,
    unpack_video_packet,
)
from gcs.video.receiver import ReceiverConfig, VideoReceiverService


class FakeVideoBus:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subs: dict[str, list[Any]] = {}
        self.events: list[tuple[str, Any]] = []

    def subscribe(self, topic: str, handler: Any) -> None:
        with self._lock:
            self._subs.setdefault(topic, []).append(handler)

    def publish(self, topic: str, payload: Any = None) -> None:
        with self._lock:
            self.events.append((topic, payload))
            handlers = list(self._subs.get(topic, []))
        for handler in handlers:
            handler(payload)

    def by_topic(self, topic: str) -> list[Any]:
        with self._lock:
            return [payload for t, payload in self.events if t == topic]


def _wait_until(predicate: Any, timeout: float = 2.5) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return bool(predicate())


def test_video_packet_pack_and_unpack() -> None:
    jpeg_bytes = b"\xff\xd8\xff\xe0test-jpeg-payload\xff\xd9"
    ts_ms = 1_700_000_123_456
    packet = pack_video_packet(
        cam_id=2,
        seq=42,
        timestamp_ms=ts_ms,
        width=1280,
        height=720,
        jpeg_data=jpeg_bytes,
    )
    unpacked = unpack_video_packet(packet)
    assert unpacked.cam_id == 2
    assert unpacked.seq == 42
    assert unpacked.timestamp_ms == ts_ms
    assert unpacked.width == 1280
    assert unpacked.height == 720
    assert unpacked.jpeg_data == jpeg_bytes


def test_video_receiver_drops_stale_queued_frames() -> None:
    bus = FakeVideoBus()
    receiver = VideoReceiverService(
        bus=bus,
        config=ReceiverConfig(
            bind_host="127.0.0.1",
            bind_port=0,
            max_queued_per_cam=1,
            status_interval=0.2,
        ),
    )
    receiver._on_packet(1, 1, 1000, 640, 480, b"f1")
    receiver._on_packet(1, 2, 1033, 640, 480, b"f2")
    receiver._on_packet(1, 3, 1066, 640, 480, b"f3")
    assert receiver.dropped_frames(1) == 2
    latest = receiver.latest_frame(1)
    assert latest is not None and latest.seq == 3 and latest.jpeg_data == b"f3"


def test_video_receiver_frames_and_offline_recovery() -> None:
    bus = FakeVideoBus()
    receiver = VideoReceiverService(
        bus=bus,
        config=ReceiverConfig(
            bind_host="127.0.0.1",
            bind_port=0,
            offline_timeout=0.25,
            max_queued_per_cam=1,
            status_interval=0.05,
        ),
    )
    receiver.start()
    port = receiver.wait_until_bound()
    sock = socket.create_connection(("127.0.0.1", port), timeout=1.0)
    sock.settimeout(1.0)
    try:
        jpeg = b"\xff\xd8\xff\xe0frame-bytes\xff\xd9"
        now_ms = int(time.time() * 1000)
        for seq in range(1, 5):
            pkt = pack_video_packet(
                cam_id=1,
                seq=seq,
                timestamp_ms=now_ms - 10,
                width=640,
                height=480,
                jpeg_data=jpeg,
            )
            sock.sendall(pkt)
            time.sleep(0.02)
        assert _wait_until(lambda: len(bus.by_topic(TOPIC_VIDEO_FRAME)) >= 1)
        frames = [f for f in bus.by_topic(TOPIC_VIDEO_FRAME) if isinstance(f, VideoFrame)]
        assert frames[-1].cam_id == 1
        assert frames[-1].jpeg_data == jpeg
        sock.close()
        assert _wait_until(
            lambda: any(
                s.cam_id == 1 and s.state == CameraState.OFFLINE
                for s in bus.by_topic(TOPIC_VIDEO_STATUS)
            )
        )
        sock2 = socket.create_connection(("127.0.0.1", port), timeout=1.0)
        try:
            pkt2 = pack_video_packet(
                cam_id=1,
                seq=10,
                timestamp_ms=int(time.time() * 1000),
                width=640,
                height=480,
                jpeg_data=jpeg,
            )
            sock2.sendall(pkt2)
            assert _wait_until(
                lambda: any(
                    s.cam_id == 1 and s.state != CameraState.OFFLINE and s.seq >= 10
                    for s in bus.by_topic(TOPIC_VIDEO_STATUS)
                )
            )
        finally:
            sock2.close()
    finally:
        receiver.stop()
