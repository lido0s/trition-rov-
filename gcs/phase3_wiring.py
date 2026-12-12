from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from gcs.core.interfaces import MessageBus
from gcs.mnflty.client import MnfltyClientConfig, MnfltyClientService
from gcs.video.messages import MAX_CAMERAS
from gcs.video.receiver import ReceiverConfig, VideoReceiverService
from gcs.video.streamer import CameraSourceSpec, CameraStreamer, StreamerConfig


@dataclass
class Phase3Config:
    mnflty_host: str = "127.0.0.1"
    mnflty_port: int = 7331
    mnflty_connect_timeout: float = 1.0
    mnflty_io_timeout: float = 0.25
    mnflty_reply_timeout: float = 1.5
    mnflty_heartbeat_interval: float = 1.0
    mnflty_reconnect_initial: float = 0.25
    mnflty_reconnect_max: float = 5.0
    mnflty_max_failures: int = 3

    video_bind_host: str = "0.0.0.0"
    video_bind_port: int = 7441
    video_offline_timeout: float = 1.5
    video_max_queued_per_cam: int = 1
    video_status_interval: float = 0.5

    streamer_enabled: bool = False
    streamer_host: str = "127.0.0.1"
    streamer_port: int = 7441
    streamer_cameras: list[dict[str, Any]] = field(default_factory=list)

    @classmethod
    def from_sections(
        cls,
        mnflty_cfg: Mapping[str, Any] | None = None,
        video_cfg: Mapping[str, Any] | None = None,
    ) -> Phase3Config:
        m = dict(mnflty_cfg or {})
        v = dict(video_cfg or {})
        st = dict(v.get("streamer") or {})
        cams = st.get("cameras", v.get("cameras", []))
        return cls(
            mnflty_host=str(m.get("host", "127.0.0.1")),
            mnflty_port=int(m.get("port", 7331)),
            mnflty_connect_timeout=float(m.get("connect_timeout", 1.0)),
            mnflty_io_timeout=float(m.get("io_timeout", 0.25)),
            mnflty_reply_timeout=float(m.get("reply_timeout", 1.5)),
            mnflty_heartbeat_interval=float(m.get("heartbeat_interval", 1.0)),
            mnflty_reconnect_initial=float(m.get("reconnect_initial_delay", 0.25)),
            mnflty_reconnect_max=float(m.get("reconnect_max_delay", 5.0)),
            mnflty_max_failures=int(m.get("max_consecutive_failures", 3)),
            video_bind_host=str(v.get("bind_host", "0.0.0.0")),
            video_bind_port=int(v.get("bind_port", 7441)),
            video_offline_timeout=float(v.get("offline_timeout", 1.5)),
            video_max_queued_per_cam=int(v.get("max_queued_per_cam", 1)),
            video_status_interval=float(v.get("status_interval", 0.5)),
            streamer_enabled=bool(st.get("enabled", v.get("streamer_enabled", False))),
            streamer_host=str(st.get("host", v.get("streamer_host", "127.0.0.1"))),
            streamer_port=int(st.get("port", v.get("streamer_port", 7441))),
            streamer_cameras=list(cams) if isinstance(cams, list) else [],
        )


@dataclass
class Phase3Services:
    mnflty_client: MnfltyClientService
    video_receiver: VideoReceiverService
    camera_streamer: CameraStreamer | None = None

    def as_services(self) -> list[Any]:
        items: list[Any] = [self.video_receiver, self.mnflty_client]
        if self.camera_streamer is not None:
            items.append(self.camera_streamer)
        return items


def build_phase3_services(bus: MessageBus, cfg: Phase3Config | None = None) -> Phase3Services:
    c = cfg or Phase3Config()
    mnflty_client = MnfltyClientService(
        bus=bus,
        config=MnfltyClientConfig(
            host=c.mnflty_host,
            port=c.mnflty_port,
            connect_timeout=c.mnflty_connect_timeout,
            io_timeout=c.mnflty_io_timeout,
            reply_timeout=c.mnflty_reply_timeout,
            heartbeat_interval=c.mnflty_heartbeat_interval,
            reconnect_initial_delay=c.mnflty_reconnect_initial,
            reconnect_max_delay=c.mnflty_reconnect_max,
            max_consecutive_failures=c.mnflty_max_failures,
        ),
    )
    video_receiver = VideoReceiverService(
        bus=bus,
        config=ReceiverConfig(
            bind_host=c.video_bind_host,
            bind_port=c.video_bind_port,
            offline_timeout=c.video_offline_timeout,
            max_queued_per_cam=c.video_max_queued_per_cam,
            status_interval=c.video_status_interval,
        ),
    )
    streamer: CameraStreamer | None = None
    if c.streamer_enabled:
        specs = [
            CameraSourceSpec(
                cam_id=int(cam["cam_id"]),
                device_index=int(cam.get("device_index", 0)),
                width=int(cam.get("width", 640)),
                height=int(cam.get("height", 480)),
                jpeg_quality=int(cam.get("jpeg_quality", 75)),
                fps=float(cam.get("fps", 30.0)),
            )
            for cam in c.streamer_cameras[:MAX_CAMERAS]
        ]
        streamer = CameraStreamer(
            config=StreamerConfig(host=c.streamer_host, port=c.streamer_port, cameras=specs)
        )
    return Phase3Services(
        mnflty_client=mnflty_client,
        video_receiver=video_receiver,
        camera_streamer=streamer,
    )
