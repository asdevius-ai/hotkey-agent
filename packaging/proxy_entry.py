"""PyInstaller entry script of ``hk-mcp-proxy.exe`` (console subsystem, see hotkey-agent.spec)."""

import sys

from hotkey_agent.mcp_proxy.__main__ import main

if __name__ == "__main__":
    sys.exit(main())
