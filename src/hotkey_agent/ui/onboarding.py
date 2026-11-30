"""First-run / diagnostics dialog and the pure environment checks behind it.

The ``check_*`` functions are blocking and GUI-free: the app runs them in a worker thread and hands the
results to :meth:`OnboardingDialog.set_results`. Credentials files are never read; login state comes from
``claude auth status`` only.

The optional "Windows-MCP installed locally" check offers a "Встановити" button that runs
``uv tool install --python 3.14 windows-mcp==<pinned>`` in a worker thread, only on an explicit click.
"""

from __future__ import annotations

import contextlib
import json
import logging
import shutil
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import Signal
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from hotkey_agent.claude_session import resolve_claude_command
from hotkey_agent.config import Config
from hotkey_agent.i18n import t
from hotkey_agent.mcp_proxy import upstream
from hotkey_agent.ui import style, theme

log = logging.getLogger(__name__)

CREATE_NO_WINDOW = 0x08000000
VERSION_TIMEOUT_S = 15
MCP_TIMEOUT_S = 180
INSTALL_TIMEOUT_S = 900
UPSTREAM_PYTHON = "3.14"  # same as the proxy's uvx --python

FIX_CLAUDE = "irm https://claude.ai/install.ps1 | iex"
FIX_LOGIN = "claude auth login"
FIX_UV = "winget install astral-sh.uv"

CHECK_KEYS = ("claude", "login", "uv", "mcp", "mcp_tool")
ACTION_INSTALL_MCP = "install_windows_mcp"


@dataclass
class CheckResult:
    name: str
    ok: bool
    message: str
    fix: str = ""
    optional: bool = False   # a failed optional check does not block "all ok"
    action: str = ""         # e.g. ACTION_INSTALL_MCP: the dialog offers a button that runs the fix


def install_windows_mcp_command(version: str) -> str:
    return f"uv tool install --python {UPSTREAM_PYTHON} windows-mcp=={version}"


def _uv_exe(cfg: Config) -> str | None:
    """uv next to the configured uvx (same installation), else uv on PATH."""
    uvx = (cfg.general.uvx_command or ["uvx"])[0]
    found = shutil.which(uvx)
    if found:
        sibling = Path(found).with_name("uv" + Path(found).suffix)
        if sibling.is_file():
            return str(sibling)
    return shutil.which("uv")


def find_installed_tool(cfg: Config) -> Path | None:
    """windows-mcp.exe of a uv tool install at the pinned version (what the proxy prefers over uvx)."""
    try:
        return upstream.find_installed_windows_mcp(cfg.tools.windows_mcp_version, uv=_uv_exe(cfg))
    except Exception:  # noqa: BLE001 - a diagnostic must never crash the dialog
        log.exception("installed windows-mcp lookup failed")
        return None


def _run(argv: list[str], timeout: float) -> subprocess.CompletedProcess:
    return subprocess.run(
        argv, capture_output=True, text=True, timeout=timeout, creationflags=CREATE_NO_WINDOW,
        stdin=subprocess.DEVNULL, encoding="utf-8", errors="replace",
    )


def _title(key: str) -> str:
    return t(f"onboarding.check.{key}.title")


def _claude_argv(cfg: Config) -> list[str]:
    return resolve_claude_command(cfg)


def check_claude(cfg: Config) -> CheckResult:
    name = _title("claude")
    todo = t("onboarding.check.claude.todo")
    try:
        argv = _claude_argv(cfg)
        proc = _run([*argv, "--version"], VERSION_TIMEOUT_S)
    except FileNotFoundError:
        return CheckResult(name, False, todo, FIX_CLAUDE)
    except subprocess.TimeoutExpired:
        return CheckResult(name, False, t("onboarding.msg.timeout"), FIX_CLAUDE)
    except OSError as exc:
        return CheckResult(name, False, f"{todo} ({exc.__class__.__name__})", FIX_CLAUDE)
    if proc.returncode != 0:
        return CheckResult(name, False, todo, FIX_CLAUDE)
    version = (proc.stdout or "").strip().splitlines()
    suffix = f": {version[0]}" if version else ""
    return CheckResult(name, True, t("onboarding.check.claude.ok") + suffix, "")


def _uses_api_key(data: dict) -> bool:
    method = str(data.get("authMethod") or "").lower()
    source = str(data.get("apiKeySource") or "").lower()
    if "api" in method and "key" in method.replace("_", " ").replace("-", " "):
        return True
    return source not in ("", "none", "null", "false")


def check_login(cfg: Config) -> CheckResult:
    name = _title("login")
    todo = t("onboarding.check.login.todo")
    try:
        argv = _claude_argv(cfg)
        proc = _run([*argv, "auth", "status"], VERSION_TIMEOUT_S)
    except FileNotFoundError:
        return CheckResult(name, False, t("onboarding.check.claude.todo"), FIX_CLAUDE)
    except subprocess.TimeoutExpired:
        return CheckResult(name, False, t("onboarding.msg.timeout"), FIX_LOGIN)
    except OSError as exc:
        return CheckResult(name, False, f"{todo} ({exc.__class__.__name__})", FIX_LOGIN)
    try:
        data = json.loads(proc.stdout or "")
    except ValueError:
        return CheckResult(name, False, todo, FIX_LOGIN)
    if not isinstance(data, dict) or data.get("loggedIn") is not True:
        return CheckResult(name, False, t("onboarding.msg.not_logged_in"), FIX_LOGIN)
    if _uses_api_key(data):
        return CheckResult(name, False, t("onboarding.msg.api_key"), FIX_LOGIN)
    return CheckResult(name, True, t("onboarding.check.login.ok"), "")


def check_uv(cfg: Config) -> CheckResult:
    name = _title("uv")
    todo = t("onboarding.check.uv.todo")
    exe = shutil.which("uvx") or "uvx"
    try:
        proc = _run([exe, "--version"], VERSION_TIMEOUT_S)
    except FileNotFoundError:
        return CheckResult(name, False, todo, FIX_UV)
    except subprocess.TimeoutExpired:
        return CheckResult(name, False, t("onboarding.msg.timeout"), FIX_UV)
    except OSError as exc:
        return CheckResult(name, False, f"{todo} ({exc.__class__.__name__})", FIX_UV)
    if proc.returncode != 0:
        return CheckResult(name, False, todo, FIX_UV)
    return CheckResult(name, True, t("onboarding.check.uv.ok"), "")


def check_windows_mcp(cfg: Config) -> CheckResult:
    """First run downloads Python 3.14 and dependencies, so this may take minutes (instant when installed)."""
    name = _title("mcp")
    todo = t("onboarding.check.mcp.todo")
    version = cfg.tools.windows_mcp_version
    exe = shutil.which("uvx") or "uvx"
    argv = [exe, "--python", UPSTREAM_PYTHON, "--from", f"windows-mcp=={version}", "windows-mcp", "--help"]
    fix = " ".join(argv[1:])
    fix = f"uvx {fix}"
    installed = find_installed_tool(cfg)
    if installed is not None:  # what the proxy will start: check that one
        argv = [str(installed), "--help"]
    try:
        proc = _run(argv, MCP_TIMEOUT_S)
    except FileNotFoundError:
        return CheckResult(name, False, t("onboarding.check.uv.todo"), FIX_UV)
    except subprocess.TimeoutExpired:
        return CheckResult(name, False, t("onboarding.msg.timeout"), fix)
    except OSError as exc:
        return CheckResult(name, False, f"{todo} ({exc.__class__.__name__})", fix)
    if proc.returncode != 0:
        return CheckResult(name, False, todo, fix)
    return CheckResult(name, True, t("onboarding.check.mcp.ok"), "")


def check_windows_mcp_tool(cfg: Config) -> CheckResult:
    """Optional: windows-mcp installed as a uv tool at the pinned version (starts without uvx)."""
    name = _title("mcp_tool")
    version = cfg.tools.windows_mcp_version
    if find_installed_tool(cfg) is not None:
        return CheckResult(name, True, t("onboarding.check.mcp_tool.ok", version=version), "", optional=True)
    fix = install_windows_mcp_command(version)
    return CheckResult(name, False, t("onboarding.check.mcp_tool.todo", version=version, command=fix), fix,
                       optional=True, action=ACTION_INSTALL_MCP if _uv_exe(cfg) else "")


def install_windows_mcp(cfg: Config) -> tuple[bool, str]:
    """Run ``uv tool install --python 3.14 windows-mcp==<pinned>`` (blocking; call from a worker thread).

    Returns (ok, message for the dialog). The version stays the pinned one; nothing runs without a click."""
    uv = _uv_exe(cfg)
    if uv is None:
        return False, t("onboarding.check.uv.todo")
    version = cfg.tools.windows_mcp_version
    argv = [uv, "tool", "install", "--python", UPSTREAM_PYTHON, f"windows-mcp=={version}"]
    try:
        proc = _run(argv, INSTALL_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return False, t("onboarding.msg.timeout")
    except OSError as exc:
        return False, t("onboarding.install_failed", detail=exc.__class__.__name__)
    if proc.returncode != 0:
        lines = [ln.strip() for ln in (proc.stderr or proc.stdout or "").splitlines() if ln.strip()]
        detail = lines[-1][:200] if lines else f"code {proc.returncode}"
        return False, t("onboarding.install_failed", detail=detail)
    if find_installed_tool(cfg) is None:  # installed something, but not the pinned version
        return False, t("onboarding.install_failed", detail=f"windows-mcp=={version}")
    return True, t("onboarding.install_done")


def run_all(cfg: Config) -> list[CheckResult]:
    return [check_claude(cfg), check_login(cfg), check_uv(cfg), check_windows_mcp(cfg),
            check_windows_mcp_tool(cfg)]


class OnboardingDialog(QDialog):
    recheck_requested = Signal()
    _install_finished = Signal(int, bool, str)  # row index, ok, message (emitted by the worker thread)

    def __init__(self, cfg: Config, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._cfg = cfg
        self.setWindowTitle(t("onboarding.title"))
        self.setMinimumWidth(520)
        style.apply(self)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(style.MARGIN, style.MARGIN, style.MARGIN, style.MARGIN)
        layout.setSpacing(style.SPACING)
        layout.addWidget(QLabel(t("onboarding.intro")))

        self._rows: list[dict] = []
        for index, key in enumerate(CHECK_KEYS):
            icon = QLabel("…")
            title = QLabel(_title(key))
            style.set_role(title, "title")
            message = QLabel(t("onboarding.checking"))
            message.setWordWrap(True)
            style.set_role(message, "muted")
            copy_btn = QPushButton(t("onboarding.copy_command"))
            copy_btn.setVisible(False)
            install_btn = QPushButton(t("onboarding.install"))
            install_btn.setVisible(False)
            row = {"icon": icon, "title": title, "message": message, "copy": copy_btn, "install": install_btn,
                   "fix": "", "action": ""}
            copy_btn.clicked.connect(lambda _c=False, r=row: self._copy_fix(r))
            install_btn.clicked.connect(lambda _c=False, i=index: self._on_install(i))
            top = QHBoxLayout()
            top.addWidget(icon)
            top.addWidget(title, 1)
            top.addWidget(install_btn)
            top.addWidget(copy_btn)
            layout.addLayout(top)
            layout.addWidget(message)
            self._rows.append(row)

        self.summary_label = QLabel()
        layout.addWidget(self.summary_label)

        bottom = QHBoxLayout()
        self.recheck_button = QPushButton(t("onboarding.recheck"))
        self.recheck_button.clicked.connect(self._on_recheck)
        self.done_button = QPushButton(t("onboarding.done"))
        self.done_button.clicked.connect(self.accept)
        style.mark_primary(self.done_button)
        bottom.addWidget(self.recheck_button)
        bottom.addStretch(1)
        bottom.addWidget(self.done_button)
        layout.addLayout(bottom)
        self._install_finished.connect(self._on_install_finished)
        self._installing = False

    def _on_recheck(self) -> None:
        self.recheck_button.setEnabled(False)
        self.summary_label.setText("")
        for row in self._rows:
            row["icon"].setText("…")
            row["message"].setText(t("onboarding.checking"))
            row["copy"].setVisible(False)
            row["install"].setVisible(False)
            row["fix"] = ""
            row["action"] = ""
        self.recheck_requested.emit()

    def _on_install(self, index: int) -> None:
        """Explicit click only: run the install in a worker thread, then re-check everything."""
        row = self._rows[index]
        if self._installing or row["action"] != ACTION_INSTALL_MCP:
            return
        self._installing = True
        row["install"].setEnabled(False)
        row["message"].setText(t("onboarding.installing"))
        cfg = self._cfg

        def work() -> None:
            try:
                ok, msg = install_windows_mcp(cfg)
            except Exception as exc:  # noqa: BLE001
                ok, msg = False, t("onboarding.install_failed", detail=exc.__class__.__name__)
            with contextlib.suppress(RuntimeError):  # RuntimeError: the dialog was deleted meanwhile
                self._install_finished.emit(index, ok, msg)  # queued to the GUI thread

        threading.Thread(target=work, name="onboarding-install", daemon=True).start()

    def _on_install_finished(self, index: int, ok: bool, message: str) -> None:
        self._installing = False
        row = self._rows[index]
        row["install"].setEnabled(True)
        row["message"].setText(message)
        if ok:
            self._on_recheck()

    def _copy_fix(self, row: dict) -> None:
        if row["fix"]:
            QGuiApplication.clipboard().setText(row["fix"])

    def set_results(self, results: list[CheckResult]) -> None:
        for row, res in zip(self._rows, results, strict=False):
            if res.ok:
                icon, color = "✔", theme.SUCCESS
            elif res.optional:
                icon, color = "!", theme.WARNING
            else:
                icon, color = "✘", theme.ERROR
            row["icon"].setText(icon)
            row["icon"].setStyleSheet(f"color: {color};")
            row["title"].setText(res.name)
            row["message"].setText(res.message)
            row["fix"] = res.fix
            row["action"] = res.action
            row["copy"].setVisible(not res.ok and bool(res.fix))
            row["install"].setVisible(not res.ok and res.action == ACTION_INSTALL_MCP)
            row["install"].setEnabled(not self._installing)
        self.recheck_button.setEnabled(True)
        all_ok = len(results) == len(self._rows) and all(r.ok or r.optional for r in results)
        self.summary_label.setText(t("onboarding.all_ok") if all_ok else "")
