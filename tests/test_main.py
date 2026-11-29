"""Entry point flags (no GUI, no registry or Task Scheduler changes)."""

from __future__ import annotations

import pytest

from hotkey_agent import __main__ as entry
from hotkey_agent import admin_task, autostart


@pytest.fixture
def no_system(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    monkeypatch.setattr(admin_task, "cleanup_all", lambda: calls.append("cleanup"))
    monkeypatch.setattr(admin_task, "task_exists", lambda: calls.append("query") or True)
    monkeypatch.setattr(autostart, "is_enabled", lambda: calls.append("run?") or False)
    return calls


def test_uninstall_dry_run_changes_nothing(no_system: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    assert entry.main(["--uninstall-cleanup", "--dry-run"]) == 0
    assert "cleanup" not in no_system
    assert {"query", "run?"} <= set(no_system)
    out = capsys.readouterr().out
    assert "dry-run ok" in out and "Run value=no" in out and "=yes" in out


def test_uninstall_dry_run_flag_order_does_not_matter(no_system: list[str]) -> None:
    assert entry.main(["--dry-run", "--uninstall-cleanup"]) == 0
    assert "cleanup" not in no_system


def test_uninstall_cleanup_still_cleans(no_system: list[str]) -> None:
    assert entry.main(["--uninstall-cleanup"]) == 0
    assert no_system == ["cleanup"]


def test_dry_run_reports_import_failure(no_system: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    def boom() -> bool:
        raise RuntimeError("x")

    monkeypatch.setattr(autostart, "is_enabled", boom)
    assert entry.main(["--uninstall-cleanup", "--dry-run"]) == 1
    assert "cleanup" not in no_system


def test_dry_run_without_stdout(no_system: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sys.stdout", None)  # windowed frozen exe
    assert entry.main(["--uninstall-cleanup", "--dry-run"]) == 0
