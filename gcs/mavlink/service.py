"""MAVLink link, motion, arm/mode, telemetry, and failsafe service (R20-R24)."""
from __future__ import annotations

import logging
import math
import time
from typing import Any, Callable, Optional

from pymavlink import mavutil

from gcs.core.interfaces import MessageBus
from gcs.core.messages import (
    FailsafeAlert,
    MavlinkCommandAck,
    MavlinkHeartbeat,
    MavlinkLinkState,
    MavlinkTelemetry,
    Topics,
)
from gcs.core.service import ThreadService

log = logging.getLogger(__name__)

DEFAULT_MODES: dict[str, int] = {
    "MANUAL": 19,
    "STABILIZE": 0,
    "ALT_HOLD": 2,
    "DEPTH_HOLD": 2,
    "POSHOLD": 16,
    "GUIDED": 4,
    "AUTO": 3,
    "RTL": 6,
}


def clamp_unit(val: float) -> float:
    if math.isnan(val) or math.isinf(val):
        return 0.0
    return max(-1.0, min(1.0, float(val)))


def to_manual_axis(val: float) -> int:
    """Map [-1.0, 1.0] to MAVLink MANUAL_CONTROL [-1000, 1000] (0 is neutral)."""
    return int(round(clamp_unit(val) * 1000.0))


class MavlinkService(ThreadService):
    """Manages MAVLink connection, heartbeat, motion, arm/mode, telemetry, and failsafe."""

    def __init__(
        self,
        bus: MessageBus,
        mav_config: dict[str, Any],
        connection_factory: Callable[[str, int, int], Any] = mavutil.mavlink_connection,
    ) -> None:
        super().__init__("MavlinkService")
        self._bus = bus
        self._cfg = dict(mav_config)
        self._connection_factory = connection_factory

        self._connection_str: str = str(self._cfg.get("connection", "udpin:0.0.0.0:14550"))
        self._source_system: int = int(self._cfg.get("source_system", 255))
        self._source_component: int = int(self._cfg.get("source_component", 190))
        self._heartbeat_timeout_s: float = float(self._cfg.get("heartbeat_timeout_s", 2.5))
        self._motion_rate_hz: float = max(1.0, float(self._cfg.get("motion_rate_hz", 20.0)))
        self._input_timeout_s: float = float(self._cfg.get("input_timeout_s", 0.5))
        self._modes: dict[str, int] = {
            k.upper(): int(v) for k, v in (self._cfg.get("modes") or DEFAULT_MODES).items()
        }

        self._conn: Any = None
        self._last_heartbeat_t: Optional[float] = None
        self._last_input_t: Optional[float] = None
        self._last_motion_send_t: float = 0.0
        self._link_connected: bool = False
        self._failsafe_active: bool = False
        self._failsafe_reason: str = ""

        self._latest_motion: dict[str, float] = {
            "surge": 0.0,
            "sway": 0.0,
            "heave": 0.0,
            "yaw": 0.0,
        }
        self._armed: bool = False
        self._mode: str = str(self._cfg.get("default_mode", "MANUAL")).upper()
        self._altitude_m: Optional[float] = None
        self._depth_m: Optional[float] = None
        self._battery_v: Optional[float] = None
        self._battery_pct: Optional[int] = None

        self._bus.subscribe(Topics.INPUT_FRAME, self._on_input_frame)
        self._bus.subscribe(Topics.DEVICE_DISCONNECTED, self._on_device_disconnected)
        self._bus.subscribe(Topics.VEHICLE_ARM_REQUEST, self._on_arm_request)
        self._bus.subscribe(Topics.VEHICLE_MODE_REQUEST, self._on_mode_request)

    @property
    def connected(self) -> bool:
        return self._link_connected

    @property
    def failsafe_active(self) -> bool:
        return self._failsafe_active

    @property
    def armed(self) -> bool:
        return self._armed

    @property
    def mode(self) -> str:
        return self._mode

    def _on_input_frame(self, frame: Any) -> None:
        now = time.monotonic()
        self._last_input_t = now
        cmds = getattr(frame, "commands", {}) or {}
        self._latest_motion = {
            "surge": clamp_unit(float(cmds.get("surge", 0.0))),
            "sway": clamp_unit(float(cmds.get("sway", 0.0))),
            "heave": clamp_unit(float(cmds.get("heave", 0.0))),
            "yaw": clamp_unit(float(cmds.get("yaw", 0.0))),
        }

    def _on_device_disconnected(self, _: Any) -> None:
        self._zero_motion()

    def _on_arm_request(self, req: Any) -> None:
        arm = bool(getattr(req, "arm", False))
        force = bool(getattr(req, "force", False))
        self.send_arm(arm=arm, force=force)

    def _on_mode_request(self, req: Any) -> None:
        mode = str(getattr(req, "mode", "")).strip().upper()
        if mode:
            self.set_mode(mode)

    def _zero_motion(self) -> None:
        self._latest_motion = {"surge": 0.0, "sway": 0.0, "heave": 0.0, "yaw": 0.0}

    def _ensure_connection(self) -> None:
        if self._conn is not None:
            return
        self._conn = self._connection_factory(
            self._connection_str,
            self._source_system,
            self._source_component,
        )

    def send_arm(self, arm: bool, force: bool = False) -> None:
        self._ensure_connection()
        target_sys = getattr(self._conn, "target_system", 1) or 1
        target_comp = getattr(self._conn, "target_component", 1) or 1
        param2 = 21196.0 if force else 0.0
        self._conn.mav.command_long_send(
            target_sys,
            target_comp,
            mavutil.mavlink.MAV_CMD_COMPONENT_ARM_DISARM,
            0,
            1.0 if arm else 0.0,
            param2,
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
        )

    def set_mode(self, mode_name: str) -> None:
        self._ensure_connection()
        normalized = mode_name.strip().upper()
        custom_mode = self._modes.get(normalized)
        if custom_mode is None:
            log.warning("Unknown flight mode requested: %s", mode_name)
            return
        target_sys = getattr(self._conn, "target_system", 1) or 1
        self._conn.set_mode(custom_mode)
        if hasattr(self._conn.mav, "set_mode_send"):
            self._conn.mav.set_mode_send(
                target_sys,
                mavutil.mavlink.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED,
                custom_mode,
            )

    def send_manual_control(self, surge: float, sway: float, heave: float, yaw: float) -> None:
        if self._conn is None or not hasattr(self._conn, "mav"):
            return
        target_sys = getattr(self._conn, "target_system", 1) or 1
        # MANUAL_CONTROL: x=forward/surge [-1000..1000], y=right/sway [-1000..1000],
        # z=throttle/heave [0..1000 or centered], r=yaw [-1000..1000]
        x = to_manual_axis(surge)
        y = to_manual_axis(sway)
        z = int(round((clamp_unit(heave) + 1.0) * 500.0))
        r = to_manual_axis(yaw)
        self._conn.mav.manual_control_send(target_sys, x, y, z, r, 0)

    def _mode_name_from_custom(self, custom_mode: int) -> str:
        for name, code in self._modes.items():
            if code == custom_mode:
                return name
        return f"MODE_{custom_mode}"

    def _handle_message(self, msg: Any, now: float) -> None:
        msg_type = msg.get_type()
        if msg_type == "HEARTBEAT":
            # Ignore GCS own heartbeats if system_id matches source_system
            src_sys = getattr(msg, "get_srcSystem", lambda: 0)()
            src_comp = getattr(msg, "get_srcComponent", lambda: 0)()
            if src_sys == self._source_system and src_comp == self._source_component:
                return
            self._last_heartbeat_t = now
            base_mode = int(getattr(msg, "base_mode", 0))
            custom_mode = int(getattr(msg, "custom_mode", 0))
            armed = bool(base_mode & mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED)
            mode_name = self._mode_name_from_custom(custom_mode)
            armed_changed = armed != self._armed
            mode_changed = mode_name != self._mode
            self._armed = armed
            self._mode = mode_name

            if not self._link_connected:
                self._link_connected = True
                self._bus.publish(
                    Topics.MAVLINK_LINK_STATE,
                    MavlinkLinkState(
                        timestamp=now,
                        connected=True,
                        reason="heartbeat_received",
                        seconds_since_heartbeat=0.0,
                    ),
                )

            self._bus.publish(
                Topics.MAVLINK_HEARTBEAT,
                MavlinkHeartbeat(
                    timestamp=now,
                    system_id=src_sys,
                    component_id=src_comp,
                    armed=armed,
                    custom_mode=custom_mode,
                    mode_name=mode_name,
                ),
            )
            if armed_changed or mode_changed:
                self._publish_telemetry(now)

        elif msg_type == "COMMAND_ACK":
            cmd = int(getattr(msg, "command", 0))
            result = int(getattr(msg, "result", 0))
            confirmed = result == mavutil.mavlink.MAV_RESULT_ACCEPTED
            self._bus.publish(
                Topics.MAVLINK_COMMAND_ACK,
                MavlinkCommandAck(
                    timestamp=now,
                    command=cmd,
                    result=result,
                    confirmed=confirmed,
                    detail="ACCEPTED" if confirmed else f"RESULT_{result}",
                ),
            )

        elif msg_type == "GLOBAL_POSITION_INT":
            alt_mm = getattr(msg, "relative_alt", None)
            if alt_mm is not None:
                self._altitude_m = float(alt_mm) / 1000.0
                if self._altitude_m < 0.0:
                    self._depth_m = abs(self._altitude_m)
            self._publish_telemetry(now)

        elif msg_type == "VFR_HUD":
            alt = getattr(msg, "alt", None)
            if alt is not None:
                self._altitude_m = float(alt)
                if self._altitude_m < 0.0:
                    self._depth_m = abs(self._altitude_m)
            self._publish_telemetry(now)

        elif msg_type == "SCALED_PRESSURE":
            press_abs = getattr(msg, "press_abs", None)
            if press_abs is not None:
                # Approximate depth below 1013.25 hPa surface pressure in freshwater
                delta_hpa = max(0.0, float(press_abs) - 1013.25)
                self._depth_m = round(delta_hpa / 0.0980665, 3)
            self._publish_telemetry(now)

        elif msg_type == "SYS_STATUS":
            volt_mv = getattr(msg, "voltage_battery", None)
            if volt_mv is not None and int(volt_mv) >= 0:
                self._battery_v = round(float(volt_mv) / 1000.0, 2)
            rem = getattr(msg, "battery_remaining", None)
            if rem is not None and int(rem) >= 0:
                self._battery_pct = int(rem)
            self._publish_telemetry(now)

    def _publish_telemetry(self, now: float) -> None:
        self._bus.publish(
            Topics.MAVLINK_TELEMETRY,
            MavlinkTelemetry(
                timestamp=now,
                armed=self._armed,
                mode=self._mode,
                altitude_m=self._altitude_m,
                depth_m=self._depth_m,
                battery_voltage_v=self._battery_v,
                battery_remaining_pct=self._battery_pct,
            ),
        )

    def _evaluate_failsafe(self, now: float) -> tuple[bool, str]:
        reasons: list[str] = []
        hb_expired = (
            self._last_heartbeat_t is None
            or (now - self._last_heartbeat_t) > self._heartbeat_timeout_s
        )
        if hb_expired:
            if self._link_connected:
                self._link_connected = False
                age = (
                    None
                    if self._last_heartbeat_t is None
                    else round(now - self._last_heartbeat_t, 2)
                )
                self._bus.publish(
                    Topics.MAVLINK_LINK_STATE,
                    MavlinkLinkState(
                        timestamp=now,
                        connected=False,
                        reason="heartbeat_timeout",
                        seconds_since_heartbeat=age,
                    ),
                )
            reasons.append("mavlink_link_lost")

        if self._last_input_t is None or (now - self._last_input_t) > self._input_timeout_s:
            reasons.append("input_timeout")

        if reasons:
            return True, ",".join(reasons)
        return False, ""

    def step_once(self) -> None:
        """Execute one poll, failsafe check, and motion send tick."""
        self._ensure_connection()
        now = time.monotonic()

        recv_match = getattr(self._conn, "recv_match", None)
        if callable(recv_match):
            while not self._stop_evt.is_set():
                msg = recv_match(blocking=False)
                if msg is None:
                    break
                self._handle_message(msg, now)

        active, reason = self._evaluate_failsafe(now)
        if active:
            self._zero_motion()
            if not self._failsafe_active or reason != self._failsafe_reason:
                self._failsafe_active = True
                self._failsafe_reason = reason
                self._bus.publish(
                    Topics.MAVLINK_FAILSAFE,
                    FailsafeAlert(timestamp=now, active=True, reason=reason, neutral_sent=True),
                )
        elif self._failsafe_active:
            self._failsafe_active = False
            self._failsafe_reason = ""
            self._bus.publish(
                Topics.MAVLINK_FAILSAFE,
                FailsafeAlert(timestamp=now, active=False, reason="recovered", neutral_sent=False),
            )

        period = 1.0 / self._motion_rate_hz
        if (now - self._last_motion_send_t) >= period:
            self._last_motion_send_t = now
            self.send_manual_control(
                surge=self._latest_motion["surge"],
                sway=self._latest_motion["sway"],
                heave=self._latest_motion["heave"],
                yaw=self._latest_motion["yaw"],
            )

    def run(self) -> None:
        try:
            self._ensure_connection()
        except Exception:
            log.exception("Failed to open MAVLink connection '%s'", self._connection_str)
            return

        while not self._stop_evt.is_set():
            try:
                self.step_once()
            except Exception:
                log.exception("Error in MavlinkService loop")
            time.sleep(min(0.02, 0.5 / self._motion_rate_hz))

        try:
            self._zero_motion()
            self.send_manual_control(0.0, 0.0, 0.0, 0.0)
        except Exception:
            pass
        if self._conn is not None and hasattr(self._conn, "close"):
            try:
                self._conn.close()
            except Exception:
                pass