"""First-run / diagnostics dialog and the pure environment checks behind it.

The ``check_*`` functions are blocking and GUI-free: the app runs them in a worker thread and hands the
results to :meth:`OnboardingDialog.set_results`. Credentials files are never read; login state comes from
``claude auth status`` only.
"""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
from dataclasses import dataclass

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
from hotkey_agent.ui import style, theme

log = logging.getLogger(__name__)

CREATE_NO_WINDOW = 0x08000000
VERSION_TIMEOUT_S = 15
MCP_TIMEOUT_S = 180

FIX_CLAUDE = "irm https://claude.ai/install.ps1 | iex"
FIX_LOGIN = "claude auth login"
FIX_UV = "winget install astral-sh.uv"

CHECK_KEYS = ("claude", "login", "uv", "mcp")


@dataclass
class CheckResult:
    name: str
    ok: bool
    message: str
    fix: str = ""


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
    """First run downloads Python 3.14 and dependencies, so this may take minutes."""
    name = _title("mcp")
    todo = t("onboarding.check.mcp.todo")
    version = cfg.tools.windows_mcp_version
    exe = shutil.which("uvx") or "uvx"
    argv = [exe, "--python", "3.14", "--from", f"windows-mcp=={version}", "windows-mcp", "--help"]
    fix = " ".join(argv[1:])
    fix = f"uvx {fix}"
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


def run_all(cfg: Config) -> list[CheckResult]:
    return [check_claude(cfg), check_login(cfg), check_uv(cfg), check_windows_mcp(cfg)]


class OnboardingDialog(QDialog):
    recheck_requested = Signal()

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
        for key in CHECK_KEYS:
            icon = QLabel("…")
            title = QLabel(_title(key))
            style.set_role(title, "title")
            message = QLabel(t("onboarding.checking"))
            message.setWordWrap(True)
            style.set_role(message, "muted")
            copy_btn = QPushButton(t("onboarding.copy_command"))
            copy_btn.setVisible(False)
            row = {"icon": icon, "title": title, "message": message, "copy": copy_btn, "fix": ""}
            copy_btn.clicked.connect(lambda _c=False, r=row: self._copy_fix(r))
            top = QHBoxLayout()
            top.addWidget(icon)
            top.addWidget(title, 1)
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

    def _on_recheck(self) -> None:
        self.recheck_button.setEnabled(False)
        self.summary_label.setText("")
        for row in self._rows:
            row["icon"].setText("…")
            row["message"].setText(t("onboarding.checking"))
            row["copy"].setVisible(False)
            row["fix"] = ""
        self.recheck_requested.emit()

    def _copy_fix(self, row: dict) -> None:
        if row["fix"]:
            QGuiApplication.clipboard().setText(row["fix"])

    def set_results(self, results: list[CheckResult]) -> None:
        for row, res in zip(self._rows, results, strict=False):
            row["icon"].setText("✔" if res.ok else "✘")
            row["icon"].setStyleSheet(f"color: {theme.SUCCESS if res.ok else theme.ERROR};")
            row["title"].setText(res.name)
            row["message"].setText(res.message)
            row["fix"] = res.fix
            row["copy"].setVisible(not res.ok and bool(res.fix))
        self.recheck_button.setEnabled(True)
        all_ok = len(results) == len(self._rows) and all(r.ok for r in results)
        self.summary_label.setText(t("onboarding.all_ok") if all_ok else "")
