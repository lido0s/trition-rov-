from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum

MIN_VALUE = 0
MAX_VALUE = 255
MAX_SEQ = 999_999


class PayloadId(IntEnum):
    GRIPPER_1 = 1
    GRIPPER_2 = 2
    PUMP_1 = 3
    PUMP_2 = 4


class ActionId(IntEnum):
    HEARTBEAT = 0
    STOP = 1
    OPEN_OR_FWD = 2
    CLOSE_OR_REV = 3
    SET_VALUE = 4


class ErrorCode(IntEnum):
    UNKNOWN_PAYLOAD = 1
    UNKNOWN_ACTION = 2
    OUT_OF_RANGE = 3
    SERIAL_FAULT = 4
    MALFORMED_FRAME = 5


@dataclass(frozen=True)
class WireFrame:
    seq: int
    payload_id: int
    action_id: int
    value: int = 0


@dataclass(frozen=True)
class WireReply:
    ok: bool
    seq: int
    payload_id: int = 0
    action_id: int = 0
    value: int = 0
    error_code: int = 0
    message: str = ""


class ProtocolError(ValueError):
    def __init__(self, code: ErrorCode, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def validate_seq(seq: int) -> int:
    if isinstance(seq, bool) or not isinstance(seq, int) or not (0 <= seq <= MAX_SEQ):
        raise ProtocolError(ErrorCode.OUT_OF_RANGE, f"seq out of range: {seq}")
    return seq


def validate_value(value: int) -> int:
    in_range = MIN_VALUE <= value <= MAX_VALUE
    if isinstance(value, bool) or not isinstance(value, int) or not in_range:
        raise ProtocolError(ErrorCode.OUT_OF_RANGE, f"value out of range: {value}")
    return value


def validate_payload_id(payload_id: int) -> PayloadId:
    try:
        return PayloadId(int(payload_id))
    except (ValueError, TypeError) as exc:
        raise ProtocolError(ErrorCode.UNKNOWN_PAYLOAD, f"unknown payload_id: {payload_id}") from exc


def validate_action_id(action_id: int) -> ActionId:
    try:
        return ActionId(int(action_id))
    except (ValueError, TypeError) as exc:
        raise ProtocolError(ErrorCode.UNKNOWN_ACTION, f"unknown action_id: {action_id}") from exc


def encode_frame(frame: WireFrame) -> bytes:
    seq = validate_seq(frame.seq)
    payload = validate_payload_id(frame.payload_id)
    action = validate_action_id(frame.action_id)
    val = validate_value(frame.value)
    return f"MSG {seq} {int(payload)} {int(action)} {val}\n".encode("ascii")


def decode_frame(line: bytes | str) -> WireFrame:
    raw = line.decode("ascii", errors="strict") if isinstance(line, bytes) else line
    parts = raw.strip().split()
    if len(parts) != 5 or parts[0] != "MSG":
        raise ProtocolError(ErrorCode.MALFORMED_FRAME, f"malformed frame: {raw!r}")
    try:
        seq = int(parts[1])
        payload_id = int(parts[2])
        action_id = int(parts[3])
        value = int(parts[4])
    except ValueError as exc:
        raise ProtocolError(
            ErrorCode.MALFORMED_FRAME, f"non-integer field in frame: {raw!r}"
        ) from exc

    validate_seq(seq)
    validate_payload_id(payload_id)
    validate_action_id(action_id)
    validate_value(value)
    return WireFrame(seq=seq, payload_id=payload_id, action_id=action_id, value=value)


def encode_reply(reply: WireReply) -> bytes:
    seq = validate_seq(reply.seq)
    if reply.ok:
        payload = validate_payload_id(reply.payload_id)
        action = validate_action_id(reply.action_id)
        val = validate_value(reply.value)
        return f"OK {seq} {int(payload)} {int(action)} {val}\n".encode("ascii")
    code = int(reply.error_code) if reply.error_code else int(ErrorCode.MALFORMED_FRAME)
    safe_msg = (reply.message or "error").replace("\n", " ").replace("\r", " ").strip()
    return f"ERR {seq} {code} {safe_msg}\n".encode("ascii")


def decode_reply(line: bytes | str) -> WireReply:
    raw = line.decode("ascii", errors="strict") if isinstance(line, bytes) else line
    parts = raw.strip().split(maxsplit=3)
    if not parts:
        raise ProtocolError(ErrorCode.MALFORMED_FRAME, "empty reply")

    kind = parts[0]
    if kind == "OK":
        ok_parts = raw.strip().split()
        if len(ok_parts) != 5:
            raise ProtocolError(ErrorCode.MALFORMED_FRAME, f"malformed OK reply: {raw!r}")
        try:
            seq = int(ok_parts[1])
            payload_id = int(ok_parts[2])
            action_id = int(ok_parts[3])
            value = int(ok_parts[4])
        except ValueError as exc:
            raise ProtocolError(
                ErrorCode.MALFORMED_FRAME, f"non-integer OK field: {raw!r}"
            ) from exc
        validate_seq(seq)
        validate_payload_id(payload_id)
        validate_action_id(action_id)
        validate_value(value)
        return WireReply(ok=True, seq=seq, payload_id=payload_id, action_id=action_id, value=value)

    if kind == "ERR":
        if len(parts) < 3:
            raise ProtocolError(ErrorCode.MALFORMED_FRAME, f"malformed ERR reply: {raw!r}")
        try:
            seq = int(parts[1])
            err_code = int(parts[2])
        except ValueError as exc:
            raise ProtocolError(
                ErrorCode.MALFORMED_FRAME, f"non-integer ERR field: {raw!r}"
            ) from exc
        validate_seq(seq)
        msg = parts[3] if len(parts) == 4 else ""
        return WireReply(ok=False, seq=seq, error_code=err_code, message=msg)

    raise ProtocolError(ErrorCode.MALFORMED_FRAME, f"unknown reply prefix: {raw!r}")
