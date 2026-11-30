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

# What typical tasks need. Every tool definition is sent to the model on every turn, so a smaller default
# set means a shorter prompt and faster answers. Move, WaitFor, MultiSelect, MultiEdit and DisplayInventory
# are still known (and gated) and can be re-enabled by the user in the settings.
DEFAULT_WHITELIST: tuple[str, ...] = (
    "Click", "Type", "Scroll", "Shortcut", "Wait", "Snapshot", "App", "PowerShell", "Clipboard", "Process",
)

# Only allowed when the user enabled the screenshot/vision fallback.
VISION_TOOLS = frozenset({"Screenshot"})

# Optional Chromium/Electron tools served by the proxy itself via cdp.py (never forwarded upstream).
# Allowed only when cfg.cdp.enabled. Must match the names in cdp.CDP_TOOLS.
CDP_TOOLS: tuple[str, ...] = ("BrowserTabs", "BrowserText", "BrowserClick", "BrowserType")
# BrowserType text containing any of these needs confirmation (CR, LF, VT, FF, NEL and the Unicode
# line/paragraph separators that some editors treat as a new line).
LINE_BREAKS = ("\r", "\n", "\v", "\f", "\x85", " ", " ")

# Tools that act on the desktop / system: blocked while paused, denied after cancel / kill-switch.
PAUSE_TOOLS = frozenset({
    "Click", "Type", "Scroll", "Move", "Shortcut", "MultiSelect", "MultiEdit", "App", "PowerShell",
    "Clipboard", "Process", "FileSystem", "Registry", "BrowserClick", "BrowserType",
})

# Fail-closed allowlist policy. A PowerShell call runs WITHOUT confirmation only if:
#   * it is a single line of plain printable ASCII made only of _PS_SAFE_CHARS (no ( ) { } [ ] $ ; & < > ` @ %
#     , newlines, non-ASCII "smart" quotes, ...), and
#   * it is either a launch of a bare program name / http(s) URL, or a pipeline whose every segment starts with
#     an allowlisted read-only cmdlet that cannot read file contents, the clipboard or secrets.
# Everything else needs an explicit "Так" in the island. The model cannot widen this.
_PS_READONLY = frozenset({
    "get-process", "get-childitem", "get-date", "get-location", "get-command", "get-help", "get-service",
    "get-computerinfo", "get-culture", "get-volume", "get-psdrive", "get-startapps", "get-appxpackage",
    "get-netadapter", "get-netipaddress", "get-host", "get-uptime", "get-random",
    "select-object", "where-object", "sort-object", "measure-object", "group-object", "format-table",
    "format-list", "format-wide", "out-string", "convertto-json", "convertto-csv", "test-path",
    "test-connection",
})
_PS_SAFE_CHARS = re.compile(r"^[A-Za-z0-9 \t\-_.:\\/*'\"=|+?#~]+$")
_PS_FORBIDDEN = re.compile(r"(?i)(\binvoke-|\biex\b|-enc|-encodedcommand|-verb\b|\brunas\b|\\\\|::)")
_URL = re.compile(r"(?i)^https?://[A-Za-z0-9\-._~:/?#=&%+]+$")
_BARE_NAME = re.compile(r"^[A-Za-z0-9_\-]+(\.exe)?$")
# Program names that would open a command interpreter / script host / system tool: always confirm.
SHELL_PROGRAMS = frozenset({
    "powershell", "pwsh", "cmd", "wt", "windowsterminal", "bash", "wsl", "wscript", "cscript", "mshta",
    "rundll32", "regsvr32", "reg", "regedit", "msiexec", "certutil", "bitsadmin", "schtasks", "sc", "net",
    "netsh", "diskpart", "bcdedit", "control", "mmc", "taskkill", "shutdown", "format", "explorer",
    "python", "pythonw", "node", "conhost", "openconsole",
})
_PS_LAUNCH = re.compile(
    r"(?i)^(start-process|start|saps)\s+(-filepath\s+)?(?P<q>['\"]?)(?P<target>[^'\"\s]+)(?P=q)"
    r"(\s+-windowstyle\s+(normal|maximized|minimized))?$"
)
_PS_ARG_KEYS = ("command", "script", "code", "cmd")
_READ_MODES = frozenset({"read", "list", "search", "inspect", "info", "get", "query"})


def is_shell_program(name: str) -> bool:
    base = name.strip().strip("'\"").replace("\\", "/").rsplit("/", 1)[-1].lower()
    base = re.sub(r"\.(exe|com|bat|cmd)$", "", base)
    return (base in SHELL_PROGRAMS or "powershell" in base or "terminal" in base or "термінал" in base
            or "командний" in base or "command prompt" in base)


def _is_system_exe(path: str) -> bool:
    """An .exe directly in %SystemRoot% or %SystemRoot%\\System32 (not user-writable)."""
    import os
    from pathlib import PureWindowsPath

    root = os.environ.get("SYSTEMROOT", r"C:\Windows")
    p = PureWindowsPath(path)
    if p.suffix.lower() != ".exe" or not p.is_absolute():
        return False
    parent = str(p.parent).rstrip("\\").lower()
    return parent in (root.rstrip("\\").lower(), (root.rstrip("\\") + r"\System32").lower())


def _launch_is_safe(target: str) -> bool:
    if _URL.match(target):
        return True
    return bool(_BARE_NAME.match(target)) and not is_shell_program(target)


def _powershell_needs_confirm(script: str) -> bool:
    script = script.strip()
    if not script or "\n" in script or "\r" in script:
        return True
    if not script.isascii() or not _PS_SAFE_CHARS.match(script) or _PS_FORBIDDEN.search(script):
        return True
    launch = _PS_LAUNCH.match(script)
    if launch:
        return not _launch_is_safe(launch.group("target"))
    for segment in script.split("|"):
        seg = segment.strip()
        if not seg:
            return True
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
        # Launching a shell by name (PowerShell, cmd, Terminal, regedit, ...) followed by Type == arbitrary
        # command execution, so it needs confirmation too.
        mode = str(args.get("mode") or "launch").lower()
        if mode == "launch_executable" and not args.get("args") and not args.get("cwd"):
            exe = str(args.get("executable") or "")
            # A plain program without arguments (bare name or a file under %SystemRoot%) is as harmless as
            # launching it by its Start-menu name; shells / script hosts still need confirmation.
            return not (_launch_is_safe(exe) or _is_system_exe(exe)) or is_shell_program(exe)
        if mode not in ("launch", "resize", "switch") or args.get("executable") or args.get("args"):
            return True
        name = str(args.get("name") or "")
        # Check the alias too, so a later name normalisation can never turn a guarded name into an unguarded one.
        return mode == "launch" and (is_shell_program(name) or is_shell_program(normalize_app_name(name)))
    if tool == "BrowserType":
        # A line break may submit a form / send a message. (Typing into a password field is detected by the
        # proxy over CDP: it needs the live page.)
        text = args.get("text")
        return not isinstance(text, str) or any(c in text for c in LINE_BREAKS)
    if tool == "Shortcut":
        # Win+R (Run dialog) and Win+X (power-user menu) lead straight to command execution.
        keys = str(args.get("shortcut") or "").lower().replace(" ", "")
        return keys in ("win+r", "windows+r", "win+x", "windows+x")
    return False


def _truthy(v: object) -> bool:
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes", "on")
    return bool(v)


# Arguments the proxy removes before forwarding (they would write files to disk).
STRIP_ARGS: dict[str, tuple[str, ...]] = {"Snapshot": ("save_path",), "Screenshot": ("save_path",)}


def allowed_tools(whitelist: list[str] | tuple[str, ...], vision: bool) -> list[str]:
    """Effective upstream tool set (without AskUser and the proxy's own CDP tools)."""
    tools = [t for t in whitelist if t in KNOWN_UPSTREAM_TOOLS and t not in VISION_TOOLS]
    if vision:
        tools += sorted(VISION_TOOLS)
    return tools


def agent_tools(whitelist: list[str] | tuple[str, ...], vision: bool, cdp: bool) -> list[str]:
    """Every tool the agent may call besides AskUser: upstream tools plus, when enabled, the CDP tools."""
    tools = allowed_tools(whitelist, vision)
    if cdp:
        tools += [t for t in CDP_TOOLS if t not in tools]
    return tools


def claude_tool_name(tool: str) -> str:
    return f"mcp__{MCP_SERVER_NAME}__{tool}"


# ---- application names ---------------------------------------------------------------------------------

# Ukrainian (and a few common English) spellings of Windows inbox apps -> canonical English Start-menu name.
# NOTE (verified against windows-mcp 0.9.0, desktop/service.py `launch_app`): App(mode="launch") fuzzy-matches
# the name (score cutoff 70) against Get-StartApps / shell:AppsFolder display names, which are LOCALISED
# (on a Ukrainian Windows they are "Блокнот", "Калькулятор", "Файловий провідник", ...). So the canonical
# English name is for recognising an app, not something to blindly send to windows-mcp on every system;
# `system_app_executable` / `system_app_shortcut` give locale-independent ways to start the common ones.
APP_ALIASES: dict[str, str] = {
    "блокнот": "Notepad", "блокноті": "Notepad", "блокнота": "Notepad", "notepad": "Notepad",
    "калькулятор": "Calculator", "калькуляторі": "Calculator", "калькулятора": "Calculator",
    "calculator": "Calculator", "calc": "Calculator",
    "провідник": "File Explorer", "файловий провідник": "File Explorer", "провіднику": "File Explorer",
    "explorer": "File Explorer", "file explorer": "File Explorer",
    "параметри": "Settings", "параметри windows": "Settings", "налаштування windows": "Settings",
    "settings": "Settings",
    "paint": "Paint", "пейнт": "Paint", "програма paint": "Paint", "mspaint": "Paint",
    "термінал": "Terminal", "terminal": "Terminal", "windows terminal": "Terminal",
    "диспетчер завдань": "Task Manager", "task manager": "Task Manager", "taskmgr": "Task Manager",
    "командний рядок": "Command Prompt", "command prompt": "Command Prompt",
    "ножиці": "Snipping Tool", "snipping tool": "Snipping Tool",
}

# Canonical name -> program in %SystemRoot%\System32 that starts it (launch_executable needs a full path and
# starts instantly, without windows-mcp's Start-menu search and window-title wait).
SYSTEM_APP_EXES: dict[str, str] = {"Notepad": "notepad.exe", "Calculator": "calc.exe",
                                   "Task Manager": "taskmgr.exe"}
# Canonical name -> Windows shortcut that opens it (instant, language independent).
SYSTEM_APP_SHORTCUTS: dict[str, str] = {"File Explorer": "win+e", "Settings": "win+i",
                                        "Task Manager": "ctrl+shift+esc"}


def _app_key(name: str) -> str:
    s = " ".join(str(name or "").replace("«", " ").replace("»", " ").split()).strip(" '\"`.").casefold()
    return re.sub(r"\.exe$", "", s)


def normalize_app_name(name: str) -> str:
    """Canonical English name of a known Windows app ("Блокнот" -> "Notepad"); unknown names unchanged.

    Pure helper meant for the MCP proxy (not wired in yet). See the APP_ALIASES note: on a localised Windows
    the English name is NOT what windows-mcp's App(mode="launch") matches, so do not rewrite launch calls
    with it; use `system_app_executable` / `system_app_shortcut` instead.
    """
    if not isinstance(name, str):
        return name
    return APP_ALIASES.get(_app_key(name), name)


def system_app_executable(name: str, system_root: str | None = None) -> str | None:
    """Full path of the System32 program that starts this app (Notepad -> <SystemRoot>/System32/notepad.exe)."""
    import os
    from pathlib import PureWindowsPath

    exe = SYSTEM_APP_EXES.get(normalize_app_name(name))
    if exe is None:
        return None
    root = system_root or os.environ.get("SYSTEMROOT", r"C:\Windows")
    return str(PureWindowsPath(root) / "System32" / exe)


def system_app_shortcut(name: str) -> str | None:
    """Keyboard shortcut that opens this app on any Windows language (File Explorer -> "win+e"), or None."""
    return SYSTEM_APP_SHORTCUTS.get(normalize_app_name(name))
