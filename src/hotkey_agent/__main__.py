"""Entry point.

`--mcp-proxy` runs the MCP proxy instead of the GUI (source runs; the frozen build ships hk-mcp-proxy.exe).
`--uninstall-cleanup` (called by the uninstaller) removes autostart and the admin scheduled task.
"""

from __future__ import annotations

import sys


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args and args[0] == "--mcp-proxy":
        from hotkey_agent.mcp_proxy.__main__ import main as proxy_main

        return proxy_main(args[1:])
    from hotkey_agent import admin_task

    handled = admin_task.handle_cli(args)
    if handled is not None:
        return handled
    from hotkey_agent.app import run

    return run(args)


if __name__ == "__main__":
    sys.exit(main())
