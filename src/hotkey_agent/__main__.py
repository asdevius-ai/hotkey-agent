"""Entry point.

`--mcp-proxy` runs the MCP proxy instead of the GUI (source runs; the frozen build ships hk-mcp-proxy.exe).
`--uninstall-cleanup` (called by the uninstaller) removes autostart and the admin scheduled task.
`--uninstall-cleanup --dry-run` changes nothing: it checks what the cleanup would remove and that the GUI
modules import (the build script's smoke check of the frozen exe; no window, no hotkeys). Exit 0 = ok.
"""

from __future__ import annotations

import contextlib
import sys

DRY_RUN_FLAG = "--dry-run"


def _emit(text: str) -> None:
    stream = sys.stdout  # None in the windowed frozen exe
    if stream is not None:
        with contextlib.suppress(OSError, ValueError):
            print(text, file=stream)


def uninstall_dry_run() -> int:
    from hotkey_agent import admin_task, autostart

    try:
        run_value = autostart.is_enabled()
        task = admin_task.task_exists()
        import hotkey_agent.app  # noqa: F401  (the whole GUI import graph, without a QApplication)
    except Exception as exc:
        _emit(f"dry-run failed: {type(exc).__name__}: {exc}")
        return 1
    _emit(f"dry-run ok; would remove: Run value={'yes' if run_value else 'no'}, "
          f"task {admin_task.TASK_NAME}={'yes' if task else 'no'}")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args and args[0] == "--mcp-proxy":
        from hotkey_agent.mcp_proxy.__main__ import main as proxy_main

        return proxy_main(args[1:])
    from hotkey_agent import admin_task

    if admin_task.UNINSTALL_FLAG in args and DRY_RUN_FLAG in args:
        return uninstall_dry_run()
    handled = admin_task.handle_cli(args)
    if handled is not None:
        return handled
    from hotkey_agent.app import run

    return run(args)


if __name__ == "__main__":
    sys.exit(main())
