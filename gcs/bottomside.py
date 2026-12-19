"""Bottomside runner for MnfltyBridge and AdminServer (R26, R33-R34)."""
from __future__ import annotations

import argparse
import time

from gcs.admin.server import AdminServer
from gcs.config.manager import ConfigManager
from gcs.core.logging_setup import setup_logging
from gcs.mnflty.bridge import BridgeConfig, MnfltyBridge


def main() -> None:
    parser = argparse.ArgumentParser(description="Run bottomside AdminServer and MnfltyBridge")
    parser.add_argument("config", nargs="?", default="configs/gcs_config.json")
    parser.add_argument("--serial-port", default="COM3")
    parser.add_argument("--baudrate", type=int, default=115200)
    args = parser.parse_args()

    cfg = ConfigManager(args.config)
    setup_logging(**cfg.section("logging"))
    admin_cfg = cfg.section("admin")
    mnflty_cfg = cfg.section("mnflty")

    admin = AdminServer(
        host=str(admin_cfg.get("host", "0.0.0.0")),
        port=int(admin_cfg.get("port", 14660)),
        service_whitelist=admin_cfg.get("service_whitelist", ["bridge", "camera_streamer"]),
    )
    bridge = MnfltyBridge(
        BridgeConfig(
            host="0.0.0.0",
            port=int(mnflty_cfg.get("port", 7331)),
            serial_port=args.serial_port,
            baudrate=args.baudrate,
        )
    )
    admin.start()
    bridge.start()
    try:
        while True:
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        bridge.stop()
        admin.stop()


if __name__ == "__main__":
    main()