"""Entry point. `--mcp-proxy` runs the MCP proxy instead of the GUI (used by the frozen build)."""

from __future__ import annotations

import sys


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args and args[0] == "--mcp-proxy":
        from hotkey_agent.mcp_proxy.__main__ import main as proxy_main

        return proxy_main(args[1:])
    from hotkey_agent.app import run

    return run(args)


if __name__ == "__main__":
    sys.exit(main())
