"""Single source of truth for which Windows-MCP tools are allowed, gated by pause, or need confirmation.

Owner: orchestrator. Used by config defaults, claude_session (allowedTools), mcp_proxy (enforcement),
macros (classification).
"""

from __future__ import annotations

import re

MCP_SERVER_NAME = "hk"
ASK_USER_TOOL = "AskUser"

# All tools of windows-mcp 0.9.0 we know about (verified against the pinned version in stage 2c).
KNOWN_UPSTREAM_TOOLS = frozenset({
    "Click", "Type", "Scroll", "Move", "Shortcut", "Wait", "WaitFor", "Snapshot", "Screenshot", "App",
    "PowerShell", "FileSystem", "Clipboard", "Process", "MultiSelect", "MultiEdit", "Registry", "Scrape",
    "Notification", "DisplayInventory", "ControlStatus",
})

DEFAULT_WHITELIST: tuple[str, ...] = (
    "Click", "Type", "Scroll", "Move", "Shortcut", "Wait", "WaitFor", "Snapshot", "App", "PowerShell",
    "Clipboard", "Process", "MultiSelect", "MultiEdit", "DisplayInventory",
)

# Only allowed when the user enabled the screenshot/vision fallback.
VISION_TOOLS = frozenset({"Screenshot"})

# Tools that act on the desktop / system: blocked while paused, denied after cancel / kill-switch.
PAUSE_TOOLS = frozenset({
    "Click", "Type", "Scroll", "Move", "Shortcut", "MultiSelect", "MultiEdit", "App", "PowerShell",
    "Clipboard", "Process", "FileSystem", "Registry",
})

# PowerShell commands that need explicit user confirmation before they run (heuristic, case-insensitive).
# The system prompt additionally tells the model to ask via AskUser before destructive actions.
_DESTRUCTIVE_PS = re.compile(
    r"(?ix)\b("
    r"remove-item|rm|rmdir|del|erase|rd|clear-content|clear-recyclebin|format-volume|format|"
    r"stop-process|kill|taskkill|stop-service|restart-service|set-service|"
    r"stop-computer|restart-computer|shutdown|logoff|"
    r"set-itemproperty|new-itemproperty|remove-itemproperty|reg|regedit|bcdedit|diskpart|"
    r"set-executionpolicy|set-mppreference|netsh|net\s+user|net\s+localgroup|"
    r"invoke-expression|iex|start-process\s+.*-verb\s+runas|"
    r"send-mailmessage|invoke-webrequest|invoke-restmethod|iwr|irm|curl|wget|"
    r"move-item|rename-item|set-content|out-file|add-content|copy-item"
    r")\b"
)


def is_destructive_call(tool: str, args: dict) -> bool:
    """True when this tool call must be confirmed by the user in the island before it runs."""
    if tool == "PowerShell":
        cmd = str(args.get("command") or args.get("script") or "")
        return bool(_DESTRUCTIVE_PS.search(cmd))
    if tool == "Process":
        mode = str(args.get("mode") or args.get("action") or "").lower()
        return mode not in ("", "list")
    if tool in ("FileSystem", "Registry"):
        mode = str(args.get("mode") or args.get("action") or "").lower()
        return mode not in ("read", "list", "search", "inspect", "info", "get")
    return False


def allowed_tools(whitelist: list[str] | tuple[str, ...], vision: bool) -> list[str]:
    """Effective upstream tool set (without AskUser)."""
    tools = [t for t in whitelist if t in KNOWN_UPSTREAM_TOOLS and t not in VISION_TOOLS]
    if vision:
        tools += sorted(VISION_TOOLS)
    return tools


def claude_tool_name(tool: str) -> str:
    return f"mcp__{MCP_SERVER_NAME}__{tool}"
