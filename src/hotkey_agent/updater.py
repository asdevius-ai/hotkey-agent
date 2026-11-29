"""Update check against the public GitHub releases API, plus verified download.

Nothing here executes a downloaded file: the caller may only reveal it in Explorer
after an explicit user click.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from hotkey_agent import __version__

log = logging.getLogger(__name__)

REPO = "asdevius-ai/hotkey-agent"
API_URL = f"https://api.github.com/repos/{REPO}/releases/latest"
SUMS_NAME = "SHA256SUMS.txt"

DOWNLOAD_HOSTS = frozenset(
    {"github.com", "objects.githubusercontent.com", "github-releases.githubusercontent.com",
     "release-assets.githubusercontent.com"}  # GitHub serves release assets from here since 2025
)
API_HOSTS = DOWNLOAD_HOSTS | {"api.github.com"}

_CHUNK = 64 * 1024
_MAX_JSON = 2 * 1024 * 1024
_MAX_SUMS = 1024 * 1024
_INSTALLER_RE = re.compile(r"^hotkey-agent-setup-[0-9A-Za-z.+_-]+\.exe$", re.IGNORECASE)
_VERSION_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$")


class UpdateError(Exception):
    """Base error of the updater."""


class ChecksumError(UpdateError):
    """Downloaded file does not match the published SHA256."""


class DownloadCancelled(UpdateError):
    """Download was cancelled by the user."""


@dataclass(frozen=True)
class UpdateInfo:
    version: str
    html_url: str
    installer_asset_url: str | None
    installer_name: str | None
    sha256_asset_url: str | None
    notes: str


def parse_version(text: str) -> tuple | None:
    """Parse 'vX.Y.Z[-pre]' into a sortable key; None when not a valid version."""
    m = _VERSION_RE.match(text.strip())
    if not m:
        return None
    major, minor, patch, pre = m.groups()
    # A release sorts above any of its pre-releases.
    return (int(major), int(minor), int(patch), 1 if pre is None else 0, pre or "")


def is_newer(candidate: str, current: str) -> bool:
    a, b = parse_version(candidate), parse_version(current)
    if a is None or b is None:
        return False
    return a > b


def is_allowed_url(url: str, hosts: frozenset[str] | set[str] = DOWNLOAD_HOSTS) -> bool:
    try:
        p = urlparse(url)
        host = (p.hostname or "").lower()
    except ValueError:
        return False
    return p.scheme == "https" and host in hosts and not p.username


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    def __init__(self, hosts: frozenset[str] | set[str]) -> None:
        self._hosts = hosts

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        if not is_allowed_url(newurl, self._hosts):
            raise urllib.error.URLError("redirect to a disallowed host")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open(url: str, hosts, timeout: float, accept: str | None = None):  # noqa: ANN001
    if not is_allowed_url(url, hosts):
        raise UpdateError("url not allowed")
    headers = {"User-Agent": f"hotkey-agent/{__version__}"}
    if accept:
        headers["Accept"] = accept
    req = urllib.request.Request(url, headers=headers)
    opener = urllib.request.build_opener(_SafeRedirect(hosts))
    return opener.open(req, timeout=timeout)


def parse_release(data: object, current: str = __version__) -> UpdateInfo | None:
    """Turn a releases/latest JSON document into UpdateInfo (None if not newer/usable)."""
    if not isinstance(data, dict):
        return None
    if data.get("draft") or data.get("prerelease"):
        return None
    tag = data.get("tag_name")
    if not isinstance(tag, str) or parse_version(tag) is None:
        return None
    if not is_newer(tag, current):
        return None
    installer_url = installer_name = sums_url = None
    assets = data.get("assets")
    for asset in assets if isinstance(assets, list) else []:
        if not isinstance(asset, dict):
            continue
        name, url = asset.get("name"), asset.get("browser_download_url")
        if not isinstance(name, str) or not isinstance(url, str):
            continue
        if not is_allowed_url(url):
            continue
        if installer_url is None and _INSTALLER_RE.match(name):
            installer_url, installer_name = url, name
        elif name == SUMS_NAME and sums_url is None:
            sums_url = url
    html_url = data.get("html_url")
    if not isinstance(html_url, str) or not is_allowed_url(html_url):
        html_url = f"https://github.com/{REPO}/releases"
    notes = data.get("body")
    return UpdateInfo(
        version=tag.strip().lstrip("v"),
        html_url=html_url,
        installer_asset_url=installer_url,
        installer_name=installer_name,
        sha256_asset_url=sums_url,
        notes=notes if isinstance(notes, str) else "",
    )


def check_latest_ex(timeout: float = 10) -> tuple[UpdateInfo | None, bool]:
    """(info, failed): info is None both when up to date (failed=False) and when the check failed."""
    try:
        with _open(API_URL, API_HOSTS, timeout, "application/vnd.github+json") as resp:
            raw = resp.read(_MAX_JSON)
        return parse_release(json.loads(raw.decode("utf-8"))), False
    except Exception as exc:  # network, HTTP, JSON: never fatal
        log.warning("update check failed: %s", type(exc).__name__)
        return None, True


def check_latest(timeout: float = 10) -> UpdateInfo | None:
    return check_latest_ex(timeout)[0]


def parse_sums(text: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for line in text.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) != 2 or not re.fullmatch(r"[0-9a-fA-F]{64}", parts[0]):
            continue
        result[parts[1].lstrip("*").strip()] = parts[0].lower()
    return result


def download(
    info: UpdateInfo,
    dest_dir: Path,
    progress: Callable[[int, int], None] | None = None,
    cancel: threading.Event | None = None,
    timeout: float = 30,
) -> Path:
    if not info.installer_asset_url or not info.installer_name or not info.sha256_asset_url:
        raise UpdateError("release has no installer or checksum asset")
    name = Path(info.installer_name).name
    if name != info.installer_name or not _INSTALLER_RE.match(name):
        raise UpdateError("invalid installer name")
    if not is_allowed_url(info.installer_asset_url) or not is_allowed_url(info.sha256_asset_url):
        raise UpdateError("url not allowed")

    with _open(info.sha256_asset_url, DOWNLOAD_HOSTS, timeout) as resp:
        sums = parse_sums(resp.read(_MAX_SUMS).decode("utf-8", errors="replace"))
    expected = sums.get(name)
    if expected is None:
        raise ChecksumError("no checksum published for installer")

    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    final = dest_dir / name
    part = dest_dir / (name + ".part")
    digest = hashlib.sha256()
    done = 0
    try:
        with _open(info.installer_asset_url, DOWNLOAD_HOSTS, timeout) as resp:
            try:
                total = int(resp.headers.get("Content-Length") or 0)
            except (TypeError, ValueError):
                total = 0
            with part.open("wb") as fh:
                while True:
                    if cancel is not None and cancel.is_set():
                        raise DownloadCancelled("cancelled")
                    chunk = resp.read(_CHUNK)
                    if not chunk:
                        break
                    fh.write(chunk)
                    digest.update(chunk)
                    done += len(chunk)
                    if progress is not None:
                        progress(done, total)
        if digest.hexdigest().lower() != expected.lower():
            raise ChecksumError("sha256 mismatch")
        part.replace(final)
    except BaseException:
        part.unlink(missing_ok=True)
        raise
    return final
