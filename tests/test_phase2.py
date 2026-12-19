"""Unit tests for Phase 2 MAVLink and Admin modules (R20-R24, R33-R34)."""
from __future__ import annotations

import time
from typing import Any, Optional

from pymavlink import mavutil

from gcs.admin.client import AdminClient
from gcs.admin.server import AdminServer
from gcs.core.events import EventBus
from gcs.core.messages import (
    AdminCommandRequest,
    ArmRequest,
    InputFrame,
    ModeRequest,
    Topics,
)
from gcs.mavlink.service import MavlinkService


class _FakeMav:
    def __init__(self) -> None:
        self.manual_calls: list[tuple[int, int, int, int, int, int]] = []
        self.cmd_long_calls: list[tuple[Any, ...]] = []
        self.set_mode_calls: list[tuple[Any, ...]] = []

    def manual_control_send(
        self, target_sys: int, x: int, y: int, z: int, r: int, buttons: int
    ) -> None:
        self.manual_calls.append((target_sys, x, y, z, r, buttons))

    def command_long_send(self, *args: Any) -> None:
        self.cmd_long_calls.append(args)

    def set_mode_send(self, *args: Any) -> None:
        self.set_mode_calls.append(args)


class _FakeMsg:
    def __init__(self, msg_type: str, **fields: Any) -> None:
        self._msg_type = msg_type
        self._fields = fields

    def get_type(self) -> str:
        return self._msg_type

    def get_srcSystem(self) -> int:
        return int(self._fields.get("src_system", 1))

    def get_srcComponent(self) -> int:
        return int(self._fields.get("src_component", 1))

    def __getattr__(self, name: str) -> Any:
        if name in self._fields:
            return self._fields[name]
        raise AttributeError(name)


class _FakeConn:
    def __init__(self) -> None:
        self.target_system = 1
        self.target_component = 1
        self.mav = _FakeMav()
        self.inbox: list[_FakeMsg] = []
        self.modes_set: list[int] = []
        self.closed = False

    def recv_match(self, blocking: bool = False) -> Optional[_FakeMsg]:
        if self.inbox:
            return self.inbox.pop(0)
        return None

    def set_mode(self, mode_id: int) -> None:
        self.modes_set.append(mode_id)

    def close(self) -> None:
        self.closed = True


def _wait_for(predicate, timeout_s: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def test_mavlink_heartbeat_telemetry_motion_arm_mode_and_failsafe() -> None:
    bus = EventBus()
    bus.start()
    try:
        link_events = []
        telem_events = []
        ack_events = []
        failsafe_events = []

        bus.subscribe(Topics.MAVLINK_LINK_STATE, link_events.append)
        bus.subscribe(Topics.MAVLINK_TELEMETRY, telem_events.append)
        bus.subscribe(Topics.MAVLINK_COMMAND_ACK, ack_events.append)
        bus.subscribe(Topics.MAVLINK_FAILSAFE, failsafe_events.append)

        fake_conn = _FakeConn()
        svc = MavlinkService(
            bus=bus,
            mav_config={
                "heartbeat_timeout_s": 0.15,
                "motion_rate_hz": 100.0,
                "input_timeout_s": 0.15,
            },
            connection_factory=lambda *_: fake_conn,
        )

        # Feed heartbeat + telemetry + command ack
        fake_conn.inbox.append(
            _FakeMsg(
                "HEARTBEAT",
                src_system=1,
                src_component=1,
                base_mode=mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED,
                custom_mode=19,
            )
        )
        fake_conn.inbox.append(_FakeMsg("GLOBAL_POSITION_INT", relative_alt=-2500))
        fake_conn.inbox.append(
            _FakeMsg(
                "COMMAND_ACK",
                command=mavutil.mavlink.MAV_CMD_COMPONENT_ARM_DISARM,
                result=mavutil.mavlink.MAV_RESULT_ACCEPTED,
            )
        )

        # Publish an input frame so input is fresh
        bus.publish(
            Topics.INPUT_FRAME,
            InputFrame(
                timestamp=time.monotonic(),
                commands={"surge": 0.5, "sway": -0.25, "heave": 0.0, "yaw": 1.0},
                buttons=frozenset(),
            ),
        )
        assert _wait_for(lambda: svc._last_input_t is not None)

        svc.step_once()
        assert svc.connected is True
        assert svc.armed is True
        assert svc.mode == "MANUAL"
        assert svc.failsafe_active is False
        assert len(fake_conn.mav.manual_calls) >= 1
        _, x, y, z, r, _ = fake_conn.mav.manual_calls[-1]
        assert (x, y, z, r) == (500, -250, 500, 1000)

       # Arm & mode requests
        bus.publish(Topics.VEHICLE_ARM_REQUEST, ArmRequest(arm=True))
        bus.publish(Topics.VEHICLE_MODE_REQUEST, ModeRequest(mode="STABILIZE"))
        assert _wait_for(lambda: len(fake_conn.mav.cmd_long_calls) == 1)
        assert _wait_for(
        lambda: any(call[-1] == 0 for call in fake_conn.mav.set_mode_calls)
        or 0 in fake_conn.modes_set
)

        assert _wait_for(lambda: len(link_events) >= 1 and link_events[-1].connected is True)
        assert _wait_for(lambda: len(telem_events) >= 1 and telem_events[-1].depth_m == 2.5)
        assert _wait_for(lambda: len(ack_events) >= 1 and ack_events[-1].confirmed is True)

        # Let input and heartbeat time out -> failsafe triggers with neutral commands
        time.sleep(0.2)
        svc._last_motion_send_t = 0.0
        svc.step_once()
        assert svc.failsafe_active is True
        assert svc.connected is False
        _, nx, ny, nz, nr, _ = fake_conn.mav.manual_calls[-1]
        assert (nx, ny, nz, nr) == (0, 0, 500, 0)
        assert _wait_for(lambda: any(ev.active for ev in failsafe_events))
    finally:
        bus.stop()


def test_admin_server_client_and_whitelist() -> None:
    ran_cmds: list[list[str]] = []

    def fake_runner(cmd: list[str]) -> tuple[int, str]:
        ran_cmds.append(cmd)
        return 0, f"ok:{' '.join(cmd)}"

    server = AdminServer(
        host="127.0.0.1",
        port=0,
        service_whitelist=["bridge", "camera_streamer"],
        command_runner=fake_runner,
    )
    server.start()
    try:
        assert _wait_for(lambda: server.bound_port > 0)
        client = AdminClient(host="127.0.0.1", port=server.bound_port, timeout_s=2.0)

        st = client.status()
        assert st.ok is True
        assert st.data is not None
        assert "bridge" in st.data["whitelisted_services"]

        allowed = client.restart_service("bridge")
        assert allowed.ok is True
        assert ran_cmds[-1] == ["systemctl", "restart", "bridge"]

        blocked = client.restart_service("unlisted_service")
        assert blocked.ok is False
        assert len(ran_cmds) == 1  # Not executed

        rb = client.reboot()
        assert rb.ok is True
        assert ran_cmds[-1] == ["shutdown", "-r", "now"]

        po = client.power_off()
        assert po.ok is True
        assert ran_cmds[-1] == ["shutdown", "-h", "now"]
    finally:
        server.stop()


def test_admin_bus_request_roundtrip() -> None:
    bus = EventBus()
    server = AdminServer(host="127.0.0.1", port=0, service_whitelist=["bridge"])
    bus.start()
    server.start()
    try:
        assert _wait_for(lambda: server.bound_port > 0)
        from gcs.admin.client import AdminService

        results = []
        bus.subscribe(Topics.ADMIN_COMMAND_RESULT, results.append)
        admin_cfg = {"host": "127.0.0.1", "port": server.bound_port, "timeout_s": 2.0}
        admin_svc = AdminService(bus, admin_cfg)
        admin_svc.start()
        try:
            bus.publish(Topics.ADMIN_COMMAND_REQUEST, AdminCommandRequest(command="status"))
            assert _wait_for(lambda: len(results) == 1 and results[0].ok is True)
        finally:
            admin_svc.stop()
    finally:
        server.stop()
        bus.stop()