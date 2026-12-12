"""Topic names and immutable message payloads (R15, R20-R24, R33-R34)."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Optional


class Topics:
    # Phase 1
    INPUT_FRAME = "input.frame"
    INPUT_BUTTON = "input.button"
    DEVICE_CONNECTED = "device.connected"
    DEVICE_DISCONNECTED = "device.disconnected"
    CONFIG_RELOADED = "config.reloaded"

    # Phase 2: MAVLink & Vehicle Control (R20-R24)
    MAVLINK_HEARTBEAT = "mavlink.heartbeat"
    MAVLINK_LINK_STATE = "mavlink.link_state"
    MAVLINK_COMMAND_ACK = "mavlink.command_ack"
    MAVLINK_TELEMETRY = "mavlink.telemetry"
    MAVLINK_FAILSAFE = "mavlink.failsafe"
    VEHICLE_ARM_REQUEST = "vehicle.arm_request"
    VEHICLE_MODE_REQUEST = "vehicle.mode_request"

    # Phase 2: Admin Channel (R33-R34)
    ADMIN_COMMAND_REQUEST = "admin.command_request"
    ADMIN_COMMAND_RESULT = "admin.command_result"


@dataclass(frozen=True)
class InputFrame:
    timestamp: float
    commands: Mapping[str, float]
    buttons: frozenset[str]


@dataclass(frozen=True)
class ButtonPressed:
    name: str


@dataclass(frozen=True)
class DeviceConnected:
    name: str


@dataclass(frozen=True)
class MavlinkHeartbeat:
    timestamp: float
    system_id: int
    component_id: int
    armed: bool
    custom_mode: int
    mode_name: str = ""


@dataclass(frozen=True)
class MavlinkLinkState:
    timestamp: float
    connected: bool
    reason: str = ""
    seconds_since_heartbeat: Optional[float] = None


@dataclass(frozen=True)
class MavlinkCommandAck:
    timestamp: float
    command: int
    result: int
    confirmed: bool
    detail: str = ""


@dataclass(frozen=True)
class MavlinkTelemetry:
    timestamp: float
    armed: bool
    mode: str
    altitude_m: Optional[float] = None
    depth_m: Optional[float] = None
    battery_voltage_v: Optional[float] = None
    battery_remaining_pct: Optional[int] = None


@dataclass(frozen=True)
class FailsafeAlert:
    timestamp: float
    active: bool
    reason: str
    neutral_sent: bool = True


@dataclass(frozen=True)
class ArmRequest:
    arm: bool
    force: bool = False


@dataclass(frozen=True)
class ModeRequest:
    mode: str


@dataclass(frozen=True)
class AdminCommandRequest:
    command: str
    target: Optional[str] = None
    args: Mapping[str, Any] = ()  # type: ignore[assignment]


@dataclass(frozen=True)
class AdminCommandResult:
    timestamp: float
    command: str
    ok: bool
    message: str
    data: Optional[Mapping[str, Any]] = None