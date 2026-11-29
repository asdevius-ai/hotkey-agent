"""`python -m hotkey_agent.mcp_proxy` / `hk-mcp-proxy.exe` entry point."""

from __future__ import annotations

import sys


def main(argv: list[str] | None = None) -> int:
    from hotkey_agent.mcp_proxy.proxy import run

    return run(sys.argv[1:] if argv is None else list(argv))


if __name__ == "__main__":
    sys.exit(main())
