"""Process-tree helpers shared by claude_session and mcp_proxy (owner: orchestrator).

Programs the agent opens for the user (Notepad, a browser, ...) are descendants of windows-mcp, which is a
descendant of claude. Killing a whole tree, or a kill-on-close Job Object, would close those programs and
lose the user's data on kill-switch / cancel / exit. So we only kill *infrastructure* processes and never
descend into (or kill) anything else.
"""

from __future__ import annotations

import contextlib
import logging

import psutil

log = logging.getLogger(__name__)

# Lower-case image names of processes that belong to the agent's own plumbing.
INFRA_PROCESS_NAMES = frozenset({
    "claude.exe", "node.exe", "hk-mcp-proxy.exe", "python.exe", "pythonw.exe", "uv.exe", "uvx.exe",
    "windows-mcp.exe", "powershell.exe", "pwsh.exe", "conhost.exe",
})


def _name(p: psutil.Process) -> str:
    try:
        return p.name().lower()
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return ""


def infra_tree(root_pid: int) -> list[psutil.Process]:
    """Root plus descendants reachable only through infrastructure processes (root first)."""
    try:
        root = psutil.Process(root_pid)
    except psutil.NoSuchProcess:
        return []
    result = [root]
    stack = [root]
    while stack:
        parent = stack.pop()
        try:
            children = parent.children(recursive=False)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
        for child in children:
            if _name(child) in INFRA_PROCESS_NAMES:
                result.append(child)
                stack.append(child)
            # else: a user-facing program the agent launched -> leave it and its subtree alone
    return result


def kill_infra_tree(root_pid: int, timeout: float = 3.0) -> None:
    """Kill the root and its infrastructure descendants (deepest first). Never raises."""
    procs = infra_tree(root_pid)
    for p in reversed(procs):
        try:
            p.kill()
        except (psutil.NoSuchProcess, psutil.AccessDenied) as e:
            log.debug("kill %s failed: %s", getattr(p, "pid", "?"), type(e).__name__)
    with contextlib.suppress(Exception):  # best effort
        psutil.wait_procs(procs, timeout=timeout)
