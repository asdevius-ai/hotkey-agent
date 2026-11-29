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

# Fail-closed policy: a PowerShell call runs WITHOUT confirmation only if every pipeline segment starts
# with an allowlisted read-only cmdlet, or the whole script is a plain program/URL launch. Anything else
# (unknown cmdlets, aliases, .NET calls, subexpressions, redirection, encoded commands, unknown argument
# shape) needs an explicit "Так" in the island. The system prompt also tells the model to ask first.
_PS_READONLY = frozenset({
    "get-process", "get-childitem", "get-item", "get-itemproperty", "get-content", "get-date", "get-location",
    "get-clipboard", "get-command", "get-help", "get-service", "get-computerinfo", "get-culture",
    "get-volume", "get-psdrive", "get-ciminstance", "get-wmiobject", "get-startapps", "get-appxpackage",
    "get-netadapter", "get-netipaddress", "get-host", "get-uptime", "get-member", "get-random",
    "select-object", "where-object", "sort-object", "measure-object", "group-object", "format-table",
    "format-list", "format-wide", "out-string", "convertto-json", "convertto-csv", "test-path",
    "resolve-path", "split-path", "join-path", "write-output", "select-string", "test-connection",
    "foreach-object",
})
_PS_FORBIDDEN = re.compile(
    r"(?i)(\[[^\]]*\]\s*::|\$\(|@\(|`|>|<|&|\binvoke-|\biex\b|-enc|-encodedcommand|\bnew-object\b|"
    r"\badd-type\b|-verb\b|\brunas\b|\bscriptblock\b|\{)"
)
_PS_LAUNCH = re.compile(
    r"(?i)^\s*(start-process|start|saps)\s+(-filepath\s+)?(\"[^\"';|&$`]+\"|'[^\"';|&$`]+'|[\w.:/\\\-]+)"
    r"(\s+-windowstyle\s+(normal|maximized|minimized))?\s*$"
)
_PS_ARG_KEYS = ("command", "script", "code", "cmd")
_READ_MODES = frozenset({"read", "list", "search", "inspect", "info", "get", "query"})


def _powershell_needs_confirm(script: str) -> bool:
    script = script.strip()
    if not script:
        return True
    if _PS_LAUNCH.match(script):
        return False
    if _PS_FORBIDDEN.search(script):
        return True
    for statement in re.split(r"[;\n\r]+", script):
        for segment in statement.split("|"):
            seg = segment.strip()
            if not seg:
                continue
            first = seg.split()[0].lower()
            if first not in _PS_READONLY:
                return True
    return False


def is_destructive_call(tool: str, args: dict) -> bool:
    """True when this tool call must be confirmed by the user in the island before it runs (fail closed)."""
    if not isinstance(args, dict):
        return tool in ("PowerShell", "Process", "FileSystem", "Registry")
    if tool == "PowerShell":
        scripts = [args[k] for k in _PS_ARG_KEYS if isinstance(args.get(k), str)]
        if len(scripts) != 1:
            return True  # unknown or ambiguous argument shape
        return _powershell_needs_confirm(scripts[0])
    if tool in ("Process", "FileSystem", "Registry"):
        # windows-mcp 0.9.0: Process mode list|kill; FileSystem read|write|copy|move|delete|list|search|info;
        # Registry get|set|delete|list.
        mode = str(args.get("mode") or args.get("action") or args.get("operation") or "").lower()
        if mode not in _READ_MODES:
            return True
        return any(_truthy(args.get(k)) for k in ("kill", "delete", "write"))
    if tool == "App":
        # mode launch (by Start-menu name) | launch_executable (any exe + args) | resize | switch.
        # launch_executable can run e.g. powershell.exe with arbitrary arguments -> always confirm.
        mode = str(args.get("mode") or "launch").lower()
        return mode not in ("launch", "resize", "switch") or bool(args.get("executable") or args.get("args"))
    return False


def _truthy(v: object) -> bool:
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes", "on")
    return bool(v)


# Arguments the proxy removes before forwarding (they would write files to disk).
STRIP_ARGS: dict[str, tuple[str, ...]] = {"Snapshot": ("save_path",), "Screenshot": ("save_path",)}


def allowed_tools(whitelist: list[str] | tuple[str, ...], vision: bool) -> list[str]:
    """Effective upstream tool set (without AskUser)."""
    tools = [t for t in whitelist if t in KNOWN_UPSTREAM_TOOLS and t not in VISION_TOOLS]
    if vision:
        tools += sorted(VISION_TOOLS)
    return tools


def claude_tool_name(tool: str) -> str:
    return f"mcp__{MCP_SERVER_NAME}__{tool}"
