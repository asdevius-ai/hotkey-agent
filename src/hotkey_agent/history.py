"""SQLite history store (ARCHITECTURE §13). Stdlib only; the path is passed in by the caller."""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from dataclasses import dataclass, field, fields
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

VALID_STATUSES = ("success", "error", "stopped")
SCHEMA_VERSION = 1

_COLUMNS = (
    "id", "ts", "prompt", "short", "full", "status", "model",
    "duration_ms", "input_tokens", "output_tokens", "cost_usd",
)  # fmt: skip


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _validate_status(status: str) -> None:
    if status not in VALID_STATUSES:
        raise ValueError(f"invalid status {status!r}, expected one of {VALID_STATUSES}")


def _ts_epoch(ts: str) -> float:
    dt = datetime.fromisoformat(ts)
    if dt.tzinfo is None:
        dt = dt.astimezone()  # naive -> assume local time
    return dt.timestamp()


def _search_text(prompt: str, short: str, full: str) -> str:
    return "\n".join((prompt, short, full)).casefold()


@dataclass
class HistoryRecord:
    id: int | None = None
    ts: str = field(default_factory=_now_iso)
    prompt: str = ""
    short: str = ""
    full: str = ""
    status: str = "success"
    model: str = ""
    duration_ms: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float | None = None

    def __post_init__(self) -> None:
        _validate_status(self.status)


_UPDATABLE = tuple(f.name for f in fields(HistoryRecord) if f.name != "id")


def _migrate(conn: sqlite3.Connection) -> None:
    """Bring the schema up to SCHEMA_VERSION. Each step runs in a transaction."""
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version > SCHEMA_VERSION:
        raise RuntimeError(f"history DB schema v{version} is newer than supported v{SCHEMA_VERSION}")
    if version < 1:
        with conn:
            conn.execute(
                """CREATE TABLE IF NOT EXISTS history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT NOT NULL,
                    ts_epoch REAL NOT NULL,
                    prompt TEXT NOT NULL DEFAULT '',
                    short TEXT NOT NULL DEFAULT '',
                    full TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL,
                    model TEXT NOT NULL DEFAULT '',
                    duration_ms INTEGER NOT NULL DEFAULT 0,
                    input_tokens INTEGER NOT NULL DEFAULT 0,
                    output_tokens INTEGER NOT NULL DEFAULT 0,
                    cost_usd REAL,
                    search TEXT NOT NULL DEFAULT ''
                )"""
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_history_ts ON history(ts_epoch)")
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def _row_to_record(row: tuple[Any, ...]) -> HistoryRecord:
    return HistoryRecord(**dict(zip(_COLUMNS, row, strict=True)))


class _CorruptDatabase(Exception):
    pass


_CORRUPTION_MARKERS = ("not a database", "malformed", "file is encrypted")


def _is_corruption(exc: sqlite3.DatabaseError) -> bool:
    if isinstance(exc, sqlite3.OperationalError):
        return False
    msg = str(exc).lower()
    return any(m in msg for m in _CORRUPTION_MARKERS)


class HistoryDB:
    """Thread-safe SQLite history. All access is serialised by an internal lock."""

    def __init__(self, path: Path, timeout: float = 5.0) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._timeout = timeout
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = self._open_with_recovery()

    # -- open / recovery -------------------------------------------------
    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=self._timeout, check_same_thread=False)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            result = conn.execute("PRAGMA quick_check").fetchall()
            if result != [("ok",)]:
                raise _CorruptDatabase("quick_check failed")
            _migrate(conn)
        except BaseException:
            conn.close()
            raise
        return conn

    def _open_with_recovery(self) -> sqlite3.Connection:
        try:
            return self._connect()
        except _CorruptDatabase as exc:
            reason: object = exc
        except sqlite3.OperationalError:
            raise  # locked / unable to open: not corruption, never touch the file
        except sqlite3.DatabaseError as exc:
            if not _is_corruption(exc):
                raise
            reason = exc
        log.warning("History DB %s is corrupt (%s); moving it aside", self.path.name, reason)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        bad = self.path.with_name(f"{self.path.name}.bad-{stamp}")
        n = 1
        while bad.exists():
            bad = self.path.with_name(f"{self.path.name}.bad-{stamp}-{n}")
            n += 1
        try:
            self.path.replace(bad)
        except OSError:
            log.warning("Could not move corrupt history DB %s aside", self.path.name)
            raise  # never delete the main DB file
        for suffix in ("-wal", "-shm"):
            Path(str(self.path) + suffix).unlink(missing_ok=True)
        return self._connect()

    # -- CRUD ------------------------------------------------------------
    def add(self, r: HistoryRecord) -> int:
        _validate_status(r.status)
        epoch = _ts_epoch(r.ts)
        with self._lock, self._conn:
            cur = self._conn.execute(
                """INSERT INTO history (ts, ts_epoch, prompt, short, full, status, model,
                       duration_ms, input_tokens, output_tokens, cost_usd, search)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    r.ts, epoch, r.prompt, r.short, r.full, r.status, r.model,
                    r.duration_ms, r.input_tokens, r.output_tokens, r.cost_usd,
                    _search_text(r.prompt, r.short, r.full),
                ),  # fmt: skip
            )
            new_id = int(cur.lastrowid)  # type: ignore[arg-type]
        r.id = new_id
        return new_id

    def update(self, id: int, **changes: Any) -> None:
        if not changes:
            return
        unknown = set(changes) - set(_UPDATABLE)
        if unknown:
            raise ValueError(f"unknown history fields: {sorted(unknown)}")
        if "status" in changes:
            _validate_status(changes["status"])
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT prompt, short, full FROM history WHERE id = ?", (id,)
            ).fetchone()
            if row is None:
                return
            sets = dict(changes)
            if "ts" in sets:
                sets["ts_epoch"] = _ts_epoch(sets["ts"])
            if {"prompt", "short", "full"} & set(changes):
                merged = {"prompt": row[0], "short": row[1], "full": row[2]} | changes
                sets["search"] = _search_text(merged["prompt"], merged["short"], merged["full"])
            assignments = ", ".join(f"{col} = ?" for col in sets)  # column names come from a whitelist
            self._conn.execute(f"UPDATE history SET {assignments} WHERE id = ?", (*sets.values(), id))

    def get(self, id: int) -> HistoryRecord | None:
        with self._lock:
            row = self._conn.execute(
                f"SELECT {', '.join(_COLUMNS)} FROM history WHERE id = ?", (id,)
            ).fetchone()
        return _row_to_record(row) if row else None

    def list(self, query: str = "", limit: int = 200, offset: int = 0) -> list[HistoryRecord]:
        sql = f"SELECT {', '.join(_COLUMNS)} FROM history"
        params: list[Any] = []
        needle = query.strip().casefold()
        if needle:
            sql += " WHERE instr(search, ?) > 0"
            params.append(needle)
        sql += " ORDER BY ts_epoch DESC, id DESC LIMIT ? OFFSET ?"
        params += [max(limit, 0), max(offset, 0)]
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [_row_to_record(row) for row in rows]

    def delete(self, id: int) -> bool:
        with self._lock, self._conn:
            return self._conn.execute("DELETE FROM history WHERE id = ?", (id,)).rowcount > 0

    def clear(self) -> int:
        with self._lock, self._conn:
            return self._conn.execute("DELETE FROM history").rowcount

    def purge_older_than(self, days: int) -> int:
        cutoff = (datetime.now().astimezone() - timedelta(days=days)).timestamp()
        with self._lock, self._conn:
            return self._conn.execute("DELETE FROM history WHERE ts_epoch < ?", (cutoff,)).rowcount

    def count(self) -> int:
        with self._lock:
            return int(self._conn.execute("SELECT COUNT(*) FROM history").fetchone()[0])

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except sqlite3.Error:
                log.debug("error closing history DB", exc_info=True)

    def __enter__(self) -> HistoryDB:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
