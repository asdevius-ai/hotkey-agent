"""Pre-push privacy/secret scan for this public repository.

Usage:
    uv run python scripts/check_secrets.py            # scan tracked+staged files and unpushed commits
    uv run python scripts/check_secrets.py --all      # also scan messages/authors of every commit

Exit code 0 = clean, 1 = findings (do NOT push), 2 = error.
Nothing user-specific is hardcoded here: the current Windows user name and computer name are read at
runtime and searched for.
"""

from __future__ import annotations

import argparse
import getpass
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

TOKEN_PATTERNS = {
    "anthropic key": re.compile(r"sk-ant-[A-Za-z0-9_\-]{10,}"),
    "github token": re.compile(r"\b(gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"),
    "aws key": re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    "slack token": re.compile(r"\bxox[abpr]-[A-Za-z0-9\-]{10,}"),
    "private key": re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    "oauth/bearer": re.compile(r"(?i)\b(bearer\s+[A-Za-z0-9\-._~+/]{20,}|oauth[_-]?token\s*[:=]\s*\S{12,})"),
}
EMAIL = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
ALLOWED_EMAIL = re.compile(r"(@users\.noreply\.github\.com$|@example\.(com|org)$)", re.I)
USER_PATH = re.compile(r"(?i)\b[A-Z]:[\\/]+Users[\\/]+(?!Public\b|Default\b|<|%|\{|\$|\.\.\.|USER\b|you\b)[^\\/\s\"']+")
FORBIDDEN_FILES = re.compile(
    r"(?i)(^|/)(\.env(\..*)?|.*\.log|.*\.sqlite3?|.*\.db|config\.toml|macros\.toml|usage\.json|"
    r"settings\.local\.json|credentials.*\.json|.*\.pem|.*\.key)$"
)
ALLOWED_FILES = re.compile(r"(?i)^(examples/|src/hotkey_agent/resources/|tests/data/)")
ATTRIBUTION = re.compile(r"(?i)(co-authored-by|generated with \[?claude|claude\.ai/code/session|🤖 generated)")
SELF = "scripts/check_secrets.py"


def git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", check=True).stdout


def personal_words() -> list[str]:
    words = set()
    for w in (getpass.getuser(), os.environ.get("COMPUTERNAME", ""), os.environ.get("USERNAME", "")):
        if w and len(w) >= 4 and w.lower() not in {"runner", "user", "admin", "administrator"}:
            words.add(w.lower())
    return sorted(words)


def scan_text(label: str, text: str, words: list[str]) -> list[str]:
    out = []
    for name, rx in TOKEN_PATTERNS.items():
        for m in rx.finditer(text):
            out.append(f"{label}: possible {name}: {m.group(0)[:12]}...")
    for m in EMAIL.finditer(text):
        if not ALLOWED_EMAIL.search(m.group(0)):
            out.append(f"{label}: e-mail address: {m.group(0)}")
    for m in USER_PATH.finditer(text):
        out.append(f"{label}: personal path: {m.group(0)}")
    low = text.lower()
    for w in words:
        if w in low:
            out.append(f"{label}: contains local user/computer name '{w}'")
    return out


def tracked_files() -> list[str]:
    files = set(git("ls-files").splitlines()) | set(git("diff", "--cached", "--name-only").splitlines())
    return sorted(f for f in files if f and (ROOT / f).is_file())


def commits_to_check(all_commits: bool) -> list[str]:
    try:
        git("rev-parse", "HEAD")
    except subprocess.CalledProcessError:
        return []
    if all_commits:
        return git("rev-list", "HEAD").split()
    try:
        upstream = git("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}").strip()
        return git("rev-list", f"{upstream}..HEAD").split()
    except subprocess.CalledProcessError:
        return git("rev-list", "HEAD").split()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--all", action="store_true", help="check every commit, not only unpushed ones")
    args = ap.parse_args()
    words = personal_words()
    findings: list[str] = []

    for f in tracked_files():
        if FORBIDDEN_FILES.search(f) and not ALLOWED_FILES.search(f):
            findings.append(f"{f}: file type must not be committed")
        if f == SELF:
            continue
        try:
            data = (ROOT / f).read_bytes()
        except OSError as e:
            findings.append(f"{f}: unreadable: {e}")
            continue
        if b"\0" in data[:4096]:
            continue  # binary
        findings += scan_text(f, data.decode("utf-8", errors="replace"), words)

    for sha in commits_to_check(args.all):
        msg = git("log", "-1", "--format=%B", sha)
        author = git("log", "-1", "--format=%an <%ae>|%cn <%ce>", sha).strip()
        if ATTRIBUTION.search(msg):
            findings.append(f"commit {sha[:8]}: AI attribution trailer in message")
        findings += scan_text(f"commit {sha[:8]} message", msg, words)
        for part in author.split("|"):
            m = EMAIL.search(part)
            if m and not ALLOWED_EMAIL.search(m.group(0)):
                findings.append(f"commit {sha[:8]}: non-noreply author/committer e-mail {m.group(0)}")

    if findings:
        print("PRIVACY/SECRET SCAN FAILED - do not push:")
        for x in findings:
            print("  -", x)
        return 1
    print("check_secrets: clean")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except subprocess.CalledProcessError as e:
        print("git failed:", e, file=sys.stderr)
        sys.exit(2)
