from __future__ import annotations

import struct
from dataclasses import dataclass
from enum import Enum

MAX_CAMERAS = 4
TOPIC_VIDEO_FRAME = "video.frame"
TOPIC_VIDEO_STATUS = "video.status"
_MAGIC = b"TRV1"
_HDR = struct.Struct("!4sBIQHHI")
HEADER_SIZE = _HDR.size
MAX_PAYLOAD_BYTES = 16 * 1024 * 1024


class CameraState(str, Enum):
    ONLINE = "online"
    STALE = "stale"
    OFFLINE = "offline"


@dataclass(frozen=True)
class VideoPacket:
    cam_id: int
    seq: int
    timestamp_ms: int
    width: int
    height: int
    jpeg_data: bytes


@dataclass(frozen=True)
class VideoFrame:
    cam_id: int
    seq: int
    timestamp_ms: int
    width: int
    height: int
    jpeg_data: bytes
    received_monotonic: float


@dataclass(frozen=True)
class CameraStatus:
    cam_id: int
    state: CameraState
    seq: int = 0
    fps: float = 0.0
    latency_ms: int | None = None
    last_seen_monotonic: float = 0.0


def pack_video_packet(
    cam_id: int,
    seq: int,
    timestamp_ms: int,
    width: int,
    height: int,
    jpeg_data: bytes,
) -> bytes:
    if len(jpeg_data) > MAX_PAYLOAD_BYTES:
        raise ValueError("JPEG payload too large")
    hdr = _HDR.pack(
        _MAGIC,
        cam_id & 0xFF,
        seq & 0xFFFFFFFF,
        max(0, int(timestamp_ms)),
        max(0, int(width)) & 0xFFFF,
        max(0, int(height)) & 0xFFFF,
        len(jpeg_data),
    )
    return hdr + jpeg_data


def unpack_video_packet(buf: bytes | bytearray | memoryview) -> VideoPacket:
    view = memoryview(buf)
    if len(view) < HEADER_SIZE:
        raise ValueError("Incomplete video packet header")
    magic, cam_id, seq, ts_ms, w, h, size = _HDR.unpack_from(view, 0)
    if magic != _MAGIC:
        raise ValueError("Invalid video packet magic")
    if size > MAX_PAYLOAD_BYTES:
        raise ValueError("Video payload too large")
    end = HEADER_SIZE + size
    if len(view) < end:
        raise ValueError("Incomplete video packet payload")
    return VideoPacket(
        cam_id=cam_id,
        seq=seq,
        timestamp_ms=ts_ms,
        width=w,
        height=h,
        jpeg_data=bytes(view[HEADER_SIZE:end]),
    )
