"""Upstream launcher: prefer an installed windows-mcp uv tool at the pinned version, else uvx.

Headless; never starts uvx or the real windows-mcp (the "installed tool" is a stand-in)."""

import queue
import sys
from pathlib import Path

import pytest

from hotkey_agent.mcp_proxy import upstream as up

FAKE_WMCP = Path(__file__).parent / "fake_windows_mcp.py"
UVX_ARGV = ["uvx-not-installed-xyz", "--python", "3.14", "--from", "windows-mcp==0.9.0", "windows-mcp", "serve",
            "--no-control", "--tools", "Click,Type"]


@pytest.fixture(autouse=True)
def _reset_flag(monkeypatch):
    monkeypatch.setattr(up, "_installed_tool_failed", False)


def make_tool(root: Path, version: str = "0.9.0", meta_version: str | None = None, exe: bool = True) -> Path:
    env = root / "windows-mcp"
    dist = env / "Lib" / "site-packages" / f"windows_mcp-{version}.dist-info"
    dist.mkdir(parents=True)
    (dist / "METADATA").write_text(f"Metadata-Version: 2.4\nName: windows-mcp\nVersion: {meta_version or version}\n",
                                   encoding="utf-8")
    (env / "Scripts").mkdir()
    path = env / "Scripts" / "windows-mcp.exe"
    if exe:
        path.write_bytes(b"MZ")
    return path


def find(root: Path, version: str = "0.9.0") -> Path | None:
    return up.find_installed_windows_mcp(version, {"UV_TOOL_DIR": str(root)}, query_uv=False)


def test_find_installed_tool_at_pinned_version(tmp_path):
    exe = make_tool(tmp_path)
    assert find(tmp_path) == exe
    assert up.installed_tool_version(tmp_path / "windows-mcp") == "0.9.0"


def test_version_pin_is_enforced(tmp_path):
    make_tool(tmp_path, version="0.9.1")
    assert find(tmp_path, "0.9.0") is None


def test_inconsistent_or_ambiguous_metadata_is_rejected(tmp_path):
    make_tool(tmp_path / "a", version="0.9.0", meta_version="0.9.1")
    assert find(tmp_path / "a") is None
    make_tool(tmp_path / "b")
    (tmp_path / "b" / "windows-mcp" / "Lib" / "site-packages" / "windows_mcp-0.8.0.dist-info").mkdir()
    assert find(tmp_path / "b") is None


def test_missing_exe_or_tool(tmp_path):
    make_tool(tmp_path / "a", exe=False)
    assert find(tmp_path / "a") is None
    assert find(tmp_path / "nothing") is None


def test_default_tool_dir_is_appdata(tmp_path, monkeypatch):
    monkeypatch.setattr(up.sys, "platform", "win32")
    exe = make_tool(tmp_path / "uv" / "tools")
    assert up.find_installed_windows_mcp("0.9.0", {"APPDATA": str(tmp_path)}, query_uv=False) == exe


def test_uv_tool_dir_is_queried_when_default_dir_is_empty(tmp_path, monkeypatch):
    exe = make_tool(tmp_path / "custom")
    monkeypatch.setattr(up, "_uv_tool_dir", lambda uv: tmp_path / "custom")
    assert up.find_installed_windows_mcp("0.9.0", {"APPDATA": str(tmp_path / "empty")}) == exe


def test_pinned_version():
    assert up.pinned_version(UVX_ARGV) == ("0.9.0", 5)
    assert up.pinned_version(["python", "fake.py"]) is None
    assert up.pinned_version(["uvx", "--from", "windows-mcp", "windows-mcp"]) is None   # unpinned
    assert up.pinned_version(["uvx", "--from", "other==1.0", "windows-mcp"]) is None
    assert up.pinned_version(["uvx", "--from"]) is None


def test_prefer_installed_tool_rewrites_only_the_uvx_form():
    exe = Path("C:/tools/windows-mcp/Scripts/windows-mcp.exe")
    seen = []

    def finder(v):
        seen.append(v)
        return exe

    assert up.prefer_installed_tool(UVX_ARGV, finder) == [str(exe), "serve", "--no-control", "--tools", "Click,Type"]
    assert seen == ["0.9.0"]
    assert up.prefer_installed_tool(UVX_ARGV, lambda v: None) == UVX_ARGV
    other = [sys.executable, str(FAKE_WMCP)]
    assert up.prefer_installed_tool(other, finder) == other
    up._installed_tool_failed = True
    assert up.prefer_installed_tool(UVX_ARGV, finder) == UVX_ARGV


def _upstream(argv, finder):
    exits: queue.Queue = queue.Queue()
    u = up.Upstream(argv, up.upstream_env(), lambda m: None, lambda m: None, exits.put, tool_finder=finder)
    return u, exits


def test_upstream_starts_installed_tool(tmp_path):
    # The "installed tool" is python running the fake server: [exe, *rest] = [python, fake_windows_mcp.py].
    argv = ["uvx-not-installed-xyz", "--from", "windows-mcp==0.9.0", "windows-mcp", str(FAKE_WMCP)]
    u, _ = _upstream(argv, lambda v: Path(sys.executable))
    u.start()
    try:
        assert u.via_installed_tool and u.launch_argv == [sys.executable, str(FAKE_WMCP)]
        resp = u.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                        "clientInfo": {"name": "t", "version": "0"}}, 10)
        assert "result" in resp
    finally:
        u.close(grace=0)


def test_upstream_falls_back_to_uvx_when_tool_does_not_start(tmp_path):
    # Preferred exe does not exist -> the uvx-form argv (here: python ignoring the extra args) is used.
    argv = [sys.executable, str(FAKE_WMCP), "--from", "windows-mcp==0.9.0", "windows-mcp", "serve"]
    u, _ = _upstream(argv, lambda v: tmp_path / "missing" / "windows-mcp.exe")
    u.start()
    try:
        assert not u.via_installed_tool and u.launch_argv == argv
        assert up._installed_tool_failed  # the rest of this proxy process uses uvx
    finally:
        u.close(grace=0)


def test_tool_dying_before_initialize_switches_to_uvx(tmp_path):
    argv = ["uvx-not-installed-xyz", "--from", "windows-mcp==0.9.0", "windows-mcp", "-c", "import sys; sys.exit(4)"]
    u, exits = _upstream(argv, lambda v: Path(sys.executable))
    u.start()
    assert exits.get(timeout=10) is u
    assert up._installed_tool_failed
    assert up.prefer_installed_tool(UVX_ARGV, lambda v: Path(sys.executable)) == UVX_ARGV
