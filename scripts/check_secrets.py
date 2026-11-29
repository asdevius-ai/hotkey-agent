"""Pre-push privacy/secret scan for this public repository.

Usage:
    uv run python scripts/check_secrets.py            # tracked+staged files and unpushed commits
    uv run python scripts/check_secrets.py --all      # every commit reachable from any ref
    uv run python scripts/check_secrets.py --hook     # Claude Code PreToolUse hook (reads event JSON on stdin)

Exit code 0 = clean, 1 = findings (do NOT push), 2 = error or (in --hook mode) block the tool call.
Nothing user-specific is hardcoded here: the current Windows user name and computer name are read at
runtime and searched for.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SELF = "scripts/check_secrets.py"

TOKEN_PATTERNS = {
    "anthropic key": re.compile(r"sk-ant-[A-Za-z0-9_\-]{10,}"),
    "openai key": re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_\-]{20,}"),
    "github token": re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"),
    "aws key": re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    "google key": re.compile(r"\bAIza[0-9A-Za-z_\-]{30,}"),
    "slack token": re.compile(r"\bxox[abpr]-[A-Za-z0-9\-]{10,}"),
    "jwt": re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}"),
    "private key": re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    "bearer/oauth": re.compile(r"(?i)\b(?:bearer\s+[A-Za-z0-9\-._~+/]{20,}|oauth[_-]?token\s*[:=]\s*\S{12,})"),
    "credential assignment": re.compile(
        r"(?i)\b(?:api[_-]?key|secret|password|passwd|access[_-]?token)\s*[:=]\s*[\"'][^\"'\s]{8,}[\"']"
    ),
}
EMAIL = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
ALLOWED_EMAIL = re.compile(
    r"(@users\.noreply\.github\.com$|^noreply@github\.com$|^git@github\.com$|@example\.(com|org)$"
    r"|@\d+x\.(png|jpg|svg)$)",
    re.I,
)
_NOT_A_NAME = r"(?!Public\b|Default\b|<|%|\{|\$|\.\.\.|USER\b|username\b|you\b|runner(?:admin)?\b)"
USER_PATH = re.compile(
    r"(?i)(?:\b[A-Z]:[\\/]+Users[\\/]+|(?<![\w.])/[a-z]/Users/|(?<![\w.])/home/)" + _NOT_A_NAME
    + r"[^\\/\s\"'`)]+"
)
FORBIDDEN_FILES = re.compile(
    r"(?i)(^|/)(\.env(\..*)?|.*\.log|.*\.sqlite3?|.*\.db|config\.toml|macros\.toml|usage\.json|"
    r"settings\.local\.json|\.credentials\.json|credentials.*\.json|.*\.pem|.*\.key|.*\.pfx|.*\.p12)$"
)
ALLOWED_FILES = re.compile(r"(?i)^(examples/|src/hotkey_agent/resources/|tests/data/)")
ATTRIBUTION = re.compile(
    r"(?i)(co-authored-by|generated with \[?claude|claude\.ai/code/session|\U0001F916 generated)"
)
PUSH_CMD = re.compile(r"\bgit\b[^\n;|&]*\bpush\b")


def git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", check=True).stdout


def personal_words() -> list[str]:
    words = set()
    for w in (getpass.getuser(), os.environ.get("COMPUTERNAME", ""), os.environ.get("USERNAME", "")):
        if w and len(w) >= 4 and w.lower() not in {"runner", "runneradmin", "user", "admin", "administrator"}:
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


def decode(data: bytes) -> str | None:
    """Text content of a blob, or None for binary. Handles UTF-16 files (PS 5.1 `>` output)."""
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data.decode("utf-16", errors="replace")
    if b"\x00" in data[:4096]:
        return None
    return data.decode("utf-8", errors="replace")


def staged_blob(path: str) -> bytes | None:
    r = subprocess.run(["git", "show", f":{path}"], cwd=ROOT, capture_output=True)
    return r.stdout if r.returncode == 0 else None


def tracked_files() -> list[str]:
    files = set(git("ls-files").splitlines()) | set(git("diff", "--cached", "--name-only").splitlines())
    return sorted(f for f in files if f)


def commits_to_check(all_commits: bool) -> list[str]:
    try:
        git("rev-parse", "HEAD")
    except subprocess.CalledProcessError:
        return []
    if all_commits:
        return git("rev-list", "--all").split()
    try:
        upstream = git("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}").strip()
        return git("rev-list", f"{upstream}..HEAD").split()
    except subprocess.CalledProcessError:
        return git("rev-list", "HEAD").split()


def is_push_hook_event() -> bool:
    """Read the PreToolUse JSON from stdin; True when the shell command runs `git push`."""
    try:
        event = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        return False
    cmd = str((event.get("tool_input") or {}).get("command") or "")
    return bool(PUSH_CMD.search(cmd))


def scan_files(words: list[str]) -> list[str]:
    findings: list[str] = []
    for f in tracked_files():
        if FORBIDDEN_FILES.search(f) and not ALLOWED_FILES.search(f):
            findings.append(f"{f}: file type must not be committed")
        if f == SELF:
            continue
        blobs: list[tuple[str, bytes]] = []
        path = ROOT / f
        if path.is_file():
            blobs.append(("", path.read_bytes()))
        staged = staged_blob(f)
        if staged is not None and (not blobs or staged != blobs[0][1]):
            blobs.append((" (staged)", staged))
        for suffix, data in blobs:
            text = decode(data)
            if text is not None:
                findings += scan_text(f + suffix, text, words)
    return findings


def scan_commits(shas: list[str], words: list[str]) -> list[str]:
    findings: list[str] = []
    for sha in shas:
        short = sha[:8]
        msg = git("log", "-1", "--format=%B", sha)
        if ATTRIBUTION.search(msg):
            findings.append(f"commit {short}: AI attribution trailer in message")
        findings += scan_text(f"commit {short} message", msg, words)
        for part in git("log", "-1", "--format=%an <%ae>|%cn <%ce>", sha).strip().split("|"):
            m = EMAIL.search(part)
            if m and not ALLOWED_EMAIL.search(m.group(0)):
                findings.append(f"commit {short}: non-noreply author/committer e-mail {m.group(0)}")
            if part.split("<")[0].strip().lower() in words:
                findings.append(f"commit {short}: author/committer name is the local user name")
        # Content added by the commit: a secret added and later deleted would still be pushed.
        diff = git("show", "--format=", "--unified=0", "--no-color", "--text", sha, "--", ".",
                   f":(exclude){SELF}")
        added = "\n".join(ln[1:] for ln in diff.splitlines() if ln.startswith("+") and not ln.startswith("+++"))
        findings += scan_text(f"commit {short} diff", added, words)
    return findings


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--all", action="store_true", help="check every commit, not only unpushed ones")
    ap.add_argument("--hook", action="store_true", help="PreToolUse hook mode: act only on git push, exit 2 blocks")
    args = ap.parse_args()
    if args.hook and not is_push_hook_event():
        return 0

    words = personal_words()
    findings = scan_files(words) + scan_commits(commits_to_check(args.all), words)
    if findings:
        out = sys.stderr if args.hook else sys.stdout
        print("PRIVACY/SECRET SCAN FAILED - do not push:", file=out)
        for x in dict.fromkeys(findings):
            print("  -", x, file=out)
        return 2 if args.hook else 1
    print("check_secrets: clean")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except subprocess.CalledProcessError as e:
        print("git failed:", e, file=sys.stderr)
        sys.exit(2)
