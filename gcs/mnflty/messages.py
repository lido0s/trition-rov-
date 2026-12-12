from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum


class MnfltyConnectionState(str, Enum):
    DISCONNECTED = "disconnected"
    CONNECTING = "connecting"
    CONNECTED = "connected"
    DEGRADED = "degraded"


TOPIC_MNFLTY_COMMAND = "mnflty.command"
TOPIC_MNFLTY_REPLY = "mnflty.reply"
TOPIC_MNFLTY_STATE = "mnflty.state"
TOPIC_MNFLTY_ERROR = "mnflty.error"


@dataclass(frozen=True)
class PayloadCommand:
    payload_id: int
    action_id: int
    value: int = 0
    seq: int | None = None
    timestamp: float = field(default_factory=time.monotonic)


@dataclass(frozen=True)
class PayloadReply:
    ok: bool
    seq: int
    payload_id: int = 0
    action_id: int = 0
    value: int = 0
    error_code: int = 0
    message: str = ""
    rtt_ms: float | None = None
    timestamp: float = field(default_factory=time.monotonic)


@dataclass(frozen=True)
class MnfltyLinkState:
    state: MnfltyConnectionState
    host: str
    port: int
    detail: str = ""
    consecutive_failures: int = 0
    timestamp: float = field(default_factory=time.monotonic)


@dataclass(frozen=True)
class MnfltyErrorEvent:
    code: int
    message: str
    seq: int | None = None
    timestamp: float = field(default_factory=time.monotonic)
