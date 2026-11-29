"""Local action executors (no LLM): hotkeys, launching apps, URLs, PowerShell, volume, media, window layout.

Contract (ARCHITECTURE.md §11). The `Action` dataclass and `execute()` signature are fixed by the
orchestrator; the implementation of `execute()` belongs to the fast_path/actions implementer (stage 2b).

Action.value by kind:
    hotkey      str   "ctrl+shift+esc", "win+d", "alt+f4" (keys joined by "+", case-insensitive)
    launch      str   program name ("Блокнот", "notepad", "calc.exe") or absolute path; optional
                      dict form {"target": str, "args": list[str]}
    url         str   http(s) URL only
    powershell  str   script text (run hidden, non-interactive, -NoProfile, timeout 30 s)
    volume      dict  {"op": "up"|"down"|"set"|"mute"|"unmute"|"toggle_mute", "percent"?: int, "steps"?: int}
    media       str   "play_pause" | "next" | "prev" | "stop"
    window      str   "minimize_all" | "snap_left" | "snap_right" | "maximize" | "minimize" | "restore"
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

ActionKind = Literal["hotkey", "launch", "url", "powershell", "volume", "media", "window"]
ACTION_KINDS: tuple[str, ...] = ("hotkey", "launch", "url", "powershell", "volume", "media", "window")


@dataclass
class Action:
    kind: ActionKind
    value: Any = None
    meta: dict[str, Any] = field(default_factory=dict)  # free-form (e.g. source tool call), not executed

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"kind": self.kind, "value": self.value}
        if self.meta:
            d["meta"] = dict(self.meta)
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Action:
        kind = d.get("kind")
        if kind not in ACTION_KINDS:
            raise ValueError(f"unknown action kind: {kind!r}")
        return cls(kind=kind, value=d.get("value"), meta=dict(d.get("meta") or {}))


def execute(action: Action) -> tuple[bool, str]:
    """Run one action. Returns (ok, message). Never raises."""
    raise NotImplementedError  # implemented in stage 2b
