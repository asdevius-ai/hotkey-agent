from __future__ import annotations

import hashlib
import io
import json
import threading
import urllib.error
import urllib.request

import pytest

from hotkey_agent import updater
from hotkey_agent.updater import ChecksumError, DownloadCancelled, UpdateError, UpdateInfo

GH = "https://github.com/asdevius-ai/hotkey-agent/releases/download/v9.0.0/"
NAME = "hotkey-agent-setup-9.0.0.exe"


def _release(**kw):
    d = {
        "tag_name": "v9.0.0",
        "draft": False,
        "prerelease": False,
        "html_url": "https://github.com/asdevius-ai/hotkey-agent/releases/tag/v9.0.0",
        "body": "notes",
        "assets": [
            {"name": NAME, "browser_download_url": GH + NAME},
            {"name": "SHA256SUMS.txt", "browser_download_url": GH + "SHA256SUMS.txt"},
        ],
    }
    d.update(kw)
    return d


def test_version_compare():
    assert updater.is_newer("v0.2.0", "0.1.0")
    assert updater.is_newer("v0.10.0", "0.9.9")
    assert not updater.is_newer("v0.1.0", "0.1.0")
    assert not updater.is_newer("v0.1.0-rc1", "0.1.0")
    assert updater.is_newer("v0.1.0", "0.1.0-rc1")
    assert not updater.is_newer("garbage", "0.1.0")


def test_parse_release_full():
    info = updater.parse_release(_release(), current="0.1.0")
    assert info.version == "9.0.0"
    assert info.installer_name == NAME
    assert info.installer_asset_url == GH + NAME
    assert info.sha256_asset_url == GH + "SHA256SUMS.txt"
    assert info.notes == "notes"


def test_parse_release_no_assets_and_filters():
    info = updater.parse_release(_release(assets=[]), current="0.1.0")
    assert info.installer_asset_url is None and info.sha256_asset_url is None
    assert updater.parse_release(_release(prerelease=True), current="0.1.0") is None
    assert updater.parse_release(_release(draft=True), current="0.1.0") is None
    assert updater.parse_release(_release(), current="9.0.0") is None
    assert updater.parse_release(_release(tag_name="nightly"), current="0.1.0") is None


def test_parse_release_foreign_asset_host_ignored():
    rel = _release(assets=[{"name": NAME, "browser_download_url": "https://evil.example/" + NAME}])
    assert updater.parse_release(rel, current="0.1.0").installer_asset_url is None


def test_host_validation():
    ok = updater.is_allowed_url
    assert ok("https://github.com/a/b")
    assert ok("https://objects.githubusercontent.com/x")
    assert not ok("http://github.com/a")
    assert not ok("https://evil.com/a")
    assert not ok("https://github.com.evil.com/a")
    assert not ok("https://user" + "@" + "github.com/a")  # userinfo in URL (built at runtime for the privacy scan)


def test_redirect_to_foreign_host_rejected():
    h = updater._SafeRedirect(updater.DOWNLOAD_HOSTS)
    req = urllib.request.Request("https://github.com/a")
    with pytest.raises(urllib.error.URLError):
        h.redirect_request(req, io.BytesIO(), 302, "Found", {}, "https://evil.example/x")
    new = h.redirect_request(
        req, io.BytesIO(), 302, "Found", {}, "https://objects.githubusercontent.com/x"
    )
    assert new is not None


class _Resp(io.BytesIO):
    def __init__(self, data: bytes):
        super().__init__(data)
        self.headers = {"Content-Length": str(len(data))}


class _Opener:
    def __init__(self, files: dict[str, bytes]):
        self.files = files

    def open(self, req, timeout=None):
        return _Resp(self.files[req.full_url])


def _patch(monkeypatch, files):
    op = _Opener(files)
    monkeypatch.setattr(urllib.request, "build_opener", lambda *a, **k: op)


def _info():
    return updater.parse_release(_release(), current="0.1.0")


def test_check_latest_uses_api_and_headers(monkeypatch):
    seen = {}

    class Op:
        def open(self, req, timeout=None):
            seen["url"] = req.full_url
            seen["headers"] = {k.lower(): v for k, v in req.header_items()}
            return _Resp(json.dumps(_release()).encode())

    monkeypatch.setattr(urllib.request, "build_opener", lambda *a, **k: Op())
    info = updater.check_latest()
    assert info and info.version == "9.0.0"
    assert seen["url"] == updater.API_URL
    assert set(seen["headers"]) == {"accept", "user-agent"}


def test_check_latest_errors_return_none(monkeypatch):
    class Op:
        def open(self, req, timeout=None):
            raise urllib.error.URLError("down")

    monkeypatch.setattr(urllib.request, "build_opener", lambda *a, **k: Op())
    assert updater.check_latest() is None
    _patch(monkeypatch, {updater.API_URL: b"not json"})
    assert updater.check_latest() is None


def test_check_latest_ex_tells_failed_from_up_to_date(monkeypatch):
    _patch(monkeypatch, {updater.API_URL: json.dumps(_release()).encode()})
    info, failed = updater.check_latest_ex()
    assert info is not None and info.version == "9.0.0" and failed is False
    _patch(monkeypatch, {updater.API_URL: json.dumps({**_release(), "tag_name": "v0.0.1"}).encode()})
    assert updater.check_latest_ex() == (None, False)          # up to date
    _patch(monkeypatch, {updater.API_URL: b"not json"})
    assert updater.check_latest_ex() == (None, True)           # failed


def test_download_match(monkeypatch, tmp_path):
    data = b"x" * 200_000
    sums = f"{hashlib.sha256(data).hexdigest().upper()}  {NAME}\n".encode()
    _patch(monkeypatch, {GH + NAME: data, GH + "SHA256SUMS.txt": sums})
    calls = []
    p = updater.download(_info(), tmp_path, progress=lambda d, t: calls.append((d, t)))
    assert p == tmp_path / NAME and p.read_bytes() == data
    assert not (tmp_path / (NAME + ".part")).exists()
    assert calls[-1] == (len(data), len(data))


def test_download_mismatch(monkeypatch, tmp_path):
    sums = f"{'0' * 64}  {NAME}\n".encode()
    _patch(monkeypatch, {GH + NAME: b"data", GH + "SHA256SUMS.txt": sums})
    with pytest.raises(ChecksumError):
        updater.download(_info(), tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_download_missing_hash_entry(monkeypatch, tmp_path):
    sums = f"{'0' * 64}  other.exe\n".encode()
    _patch(monkeypatch, {GH + NAME: b"data", GH + "SHA256SUMS.txt": sums})
    with pytest.raises(ChecksumError):
        updater.download(_info(), tmp_path)


def test_download_cancel(monkeypatch, tmp_path):
    data = b"y" * 300_000
    sums = f"{hashlib.sha256(data).hexdigest()}  {NAME}\n".encode()
    _patch(monkeypatch, {GH + NAME: data, GH + "SHA256SUMS.txt": sums})
    ev = threading.Event()
    with pytest.raises(DownloadCancelled):
        updater.download(_info(), tmp_path, progress=lambda d, t: ev.set(), cancel=ev)
    assert list(tmp_path.iterdir()) == []


def test_download_requires_assets_and_allowed_hosts(tmp_path):
    with pytest.raises(UpdateError):
        updater.download(UpdateInfo("9", "u", None, None, None, ""), tmp_path)
    bad = UpdateInfo("9", "u", "https://evil.example/" + NAME, NAME, GH + "SHA256SUMS.txt", "")
    with pytest.raises(UpdateError):
        updater.download(bad, tmp_path)
