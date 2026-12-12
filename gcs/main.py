"""Builds every module and connects them through the event bus."""

from __future__ import annotations

import logging
import sys
import time

from gcs.admin import AdminService
from gcs.config.manager import ConfigManager, ConfigWatcher
from gcs.core.events import EventBus
from gcs.core.interfaces import MessageBus
from gcs.core.logging_setup import setup_logging
from gcs.core.messages import Topics
from gcs.input.gamepad import GamepadDevice
from gcs.input.keyboard import KeyboardDevice
from gcs.input.mapper import InputMapper
from gcs.input.sampler import InputSampler
from gcs.mavlink import MavlinkService
from gcs.mnflty.messages import TOPIC_MNFLTY_REPLY, TOPIC_MNFLTY_STATE
from gcs.phase3_wiring import Phase3Config, build_phase3_services
from gcs.video.messages import TOPIC_VIDEO_STATUS

log = logging.getLogger("gcs")


def attach_console(bus: MessageBus) -> None:
    """Operator notifications on the console (the GUI will subscribe the same way)."""
    bus.subscribe(Topics.DEVICE_CONNECTED, lambda e: print(f"[+] Controller connected: {e.name}"))
    bus.subscribe(Topics.DEVICE_DISCONNECTED, lambda _: print("[!] Controller DISCONNECTED"))
    bus.subscribe(Topics.INPUT_BUTTON, lambda e: print(f"[button] {e.name}"))
    bus.subscribe(
        Topics.MAVLINK_LINK_STATE,
        lambda e: print(
            f"[mavlink] {'CONNECTED' if e.connected else 'DISCONNECTED'}"
            f"{f' ({e.reason})' if e.reason else ''}"
        ),
    )
    bus.subscribe(
        Topics.MAVLINK_COMMAND_ACK,
        lambda e: print(f"[mavlink ack] cmd={e.command} confirmed={e.confirmed} ({e.detail})"),
    )
    bus.subscribe(
        Topics.MAVLINK_FAILSAFE,
        lambda e: print(
            f"[FAILSAFE {'ACTIVE' if e.active else 'CLEARED'}] reason={e.reason} "
            f"neutral_sent={e.neutral_sent}"
        ),
    )
    bus.subscribe(
        Topics.ADMIN_COMMAND_RESULT,
        lambda e: print(f"[admin] cmd={e.command} ok={e.ok} msg={e.message}"),
    )
    bus.subscribe(
        TOPIC_MNFLTY_STATE,
        lambda e: print(f"[mnflty] state={getattr(e, 'state', e)}"),
    )
    bus.subscribe(
        TOPIC_MNFLTY_REPLY,
        lambda e: print(f"[mnflty reply] {e}"),
    )
    bus.subscribe(
        TOPIC_VIDEO_STATUS,
        lambda e: print(f"[cam {e.cam_id}] {e.state.value} fps={e.fps:.1f} latency={e.latency_ms}"),
    )

    last_frame = {"t": 0.0}
    last_telem = {"t": 0.0}

    def show_frame(frame) -> None:  # throttled to 2 Hz
        if time.monotonic() - last_frame["t"] > 0.5 and any(frame.commands.values()):
            last_frame["t"] = time.monotonic()
            print({k: round(v, 2) for k, v in frame.commands.items()})

    def show_telemetry(telem) -> None:  # throttled to 1 Hz
        if time.monotonic() - last_telem["t"] > 1.0:
            last_telem["t"] = time.monotonic()
            print(
                f"[telem] armed={telem.armed} mode={telem.mode} "
                f"alt={telem.altitude_m}m depth={telem.depth_m}m"
            )

    bus.subscribe(Topics.INPUT_FRAME, show_frame)
    bus.subscribe(Topics.MAVLINK_TELEMETRY, show_telemetry)


def main() -> None:
    config = ConfigManager(sys.argv[1] if len(sys.argv) > 1 else "configs/gcs_config.json")
    setup_logging(**config.section("logging"))

    bus = EventBus()
    attach_console(bus)
    mapper = InputMapper(config, bus)
    devices = [GamepadDevice(bus), KeyboardDevice()]
    interval = config.section("input").get("config_poll_seconds", 1.0)

    mav_service = MavlinkService(bus, config.section("mavlink"))
    admin_service = AdminService(bus, config.section("admin"))
    phase3_cfg = Phase3Config.from_sections(
        config.section("mnflty"),
        config.section("video"),
    )
    phase3 = build_phase3_services(bus, phase3_cfg)

    watcher = ConfigWatcher(config, bus, interval)
    services = [
        bus,
        watcher,
        InputSampler(bus, devices, mapper, config),
        mav_service,
        admin_service,
        *phase3.as_services(),
    ]
    for service in services:
        service.start()
    log.info("GCS Phase 3 running. Ctrl+C to quit.")
    try:
        while True:
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        for service in reversed(services):
            service.stop()
        log.info("Shut down cleanly")
