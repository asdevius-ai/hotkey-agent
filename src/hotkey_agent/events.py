"""Task events emitted by claude_session / app and consumed by app and UI (ARCHITECTURE.md §7).

Sinks receive these from worker threads; UI code must marshal them to the GUI thread itself.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from hotkey_agent.stream_protocol import Usage

TaskStatus = Literal["success", "error", "stopped"]
SessionState = Literal["starting", "ready", "crashed", "restarting"]


@dataclass
class TaskStarted:
    task_id: str
    model: str


@dataclass
class TaskStep:
    task_id: str
    text: str  # human-readable step, e.g. t("step.app_launch", name="Блокнот")


@dataclass
class TaskToolCall:
    task_id: str
    tool: str
    args: dict
    ok: bool | None  # None when the call started, True/False when it finished


@dataclass
class TaskFinished:
    task_id: str
    status: TaskStatus
    short: str
    full: str
    model: str
    duration_ms: int
    usage: Usage
    cost_usd: float | None
    tool_calls: list[dict]


@dataclass
class SessionStatus:
    model: str
    state: SessionState
    detail: str


@dataclass
class RateLimitInfo:
    info: dict  # raw rate_limit_info from the CLI


@dataclass
class TaskQuestion:
    task_id: str
    call_id: str
    question: str
    options: list[str]
    allow_text: bool


@dataclass
class TaskConfirm:
    task_id: str
    call_id: str
    tool: str
    summary: str


@dataclass
class TaskPaused:
    task_id: str
    seconds_left: float


@dataclass
class TaskResumed:
    task_id: str


TaskEvent = (
    TaskStarted | TaskStep | TaskToolCall | TaskFinished | SessionStatus | RateLimitInfo
    | TaskQuestion | TaskConfirm | TaskPaused | TaskResumed
)
