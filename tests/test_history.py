from __future__ import annotations

import sqlite3
import threading
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from hotkey_agent.history import HistoryDB, HistoryRecord


@pytest.fixture
def db(tmp_path: Path):
    with HistoryDB(tmp_path / "sub" / "history.db") as d:
        yield d


def _ts(days_ago: float = 0, seconds: int = 0) -> str:
    dt = datetime.now().astimezone() - timedelta(days=days_ago, seconds=seconds)
    return dt.isoformat(timespec="seconds")


def test_default_ts_is_iso_with_offset():
    r = HistoryRecord(prompt="x")
    dt = datetime.fromisoformat(r.ts)
    assert dt.tzinfo is not None
    assert r.id is None


def test_crud(db: HistoryDB):
    rid = db.add(HistoryRecord(prompt="open notepad", status="success", model="haiku", cost_usd=0.01))
    assert rid > 0
    got = db.get(rid)
    assert got is not None
    assert (got.id, got.prompt, got.model, got.cost_usd) == (rid, "open notepad", "haiku", 0.01)
    assert db.get(rid + 100) is None
    db.update(rid, short="done", full="all done", status="error", duration_ms=1200, input_tokens=5)
    got = db.get(rid)
    assert got is not None
    assert (got.short, got.full, got.status, got.duration_ms, got.input_tokens) == (
        "done", "all done", "error", 1200, 5,
    )  # fmt: skip
    assert db.count() == 1
    assert db.delete(rid) is True
    assert db.delete(rid) is False
    assert db.get(rid) is None
    assert db.count() == 0


def test_update_missing_and_unknown_field(db: HistoryDB):
    db.update(999, short="x")  # no-op
    rid = db.add(HistoryRecord(prompt="p"))
    with pytest.raises(ValueError):
        db.update(rid, bogus=1)


def test_status_validation(db: HistoryDB):
    with pytest.raises(ValueError):
        HistoryRecord(status="weird")
    rec = HistoryRecord()
    rec.status = "nope"
    with pytest.raises(ValueError):
        db.add(rec)
    rid = db.add(HistoryRecord())
    with pytest.raises(ValueError):
        db.update(rid, status="nope")
    for s in ("success", "error", "stopped"):
        db.add(HistoryRecord(status=s))


def test_search_cyrillic_case_insensitive(db: HistoryDB):
    a = db.add(HistoryRecord(prompt="Відкрий Блокнот"))
    b = db.add(HistoryRecord(prompt="x", short="запустив БЛОКНОТ"))
    c = db.add(HistoryRecord(prompt="y", full="Текст у блокноті"))
    db.add(HistoryRecord(prompt="Калькулятор"))
    assert {r.id for r in db.list("блокнот")} == {a, b, c}
    assert {r.id for r in db.list("БЛОКНОТ")} == {a, b, c}
    assert {r.id for r in db.list("Блокнот")} == {a, b, c}
    assert {r.id for r in db.list("блокнот ")} == {a, b, c}
    assert {r.id for r in db.list("ТЕКСТ")} == {c}
    assert db.list("нема такого") == []


def test_search_ascii_and_wildcards_literal(db: HistoryDB):
    a = db.add(HistoryRecord(prompt="Open NOTEPAD"))
    b = db.add(HistoryRecord(prompt="100% done_ok"))
    assert {r.id for r in db.list("notepad")} == {a}
    assert {r.id for r in db.list("%")} == {b}
    assert {r.id for r in db.list("_ok")} == {b}
    assert len(db.list("")) == 2


def test_search_follows_update(db: HistoryDB):
    rid = db.add(HistoryRecord(prompt="start"))
    assert db.list("результат") == []
    db.update(rid, full="Результат готовий")
    assert [r.id for r in db.list("РЕЗУЛЬТАТ")] == [rid]
    db.update(rid, prompt="інше")
    assert [r.id for r in db.list("інше")] == [rid]
    assert [r.id for r in db.list("start")] == []


def test_ordering_newest_first(db: HistoryDB):
    old = db.add(HistoryRecord(prompt="old", ts=_ts(days_ago=2)))
    new = db.add(HistoryRecord(prompt="new", ts=_ts()))
    mid = db.add(HistoryRecord(prompt="mid", ts=_ts(days_ago=1)))
    assert [r.id for r in db.list()] == [new, mid, old]


def test_ordering_across_timezone_offsets(db: HistoryDB):
    # 12:00+05:00 (= 07:00Z) is earlier than 09:00+00:00
    early = db.add(HistoryRecord(prompt="e", ts="2030-01-01T12:00:00+05:00"))
    late = db.add(HistoryRecord(prompt="l", ts="2030-01-01T09:00:00+00:00"))
    assert [r.id for r in db.list()] == [late, early]


def test_limit_offset(db: HistoryDB):
    ids = [db.add(HistoryRecord(prompt=f"p{i}", ts=_ts(seconds=100 - i))) for i in range(10)]
    newest_first = list(reversed(ids))
    assert [r.id for r in db.list(limit=3)] == newest_first[:3]
    assert [r.id for r in db.list(limit=3, offset=3)] == newest_first[3:6]
    assert [r.id for r in db.list(limit=100, offset=8)] == newest_first[8:]
    assert db.list(offset=50) == []
    assert [r.id for r in db.list("p", limit=2, offset=1)] == newest_first[1:3]


def test_purge_older_than(db: HistoryDB):
    old = db.add(HistoryRecord(prompt="old", ts=_ts(days_ago=40)))
    mid = db.add(HistoryRecord(prompt="mid", ts=_ts(days_ago=10)))
    new = db.add(HistoryRecord(prompt="new"))
    assert db.purge_older_than(30) == 1
    assert db.get(old) is None
    assert db.purge_older_than(30) == 0
    assert db.purge_older_than(5) == 1
    assert db.get(mid) is None
    assert db.get(new) is not None


def test_clear(db: HistoryDB):
    for i in range(5):
        db.add(HistoryRecord(prompt=str(i)))
    assert db.clear() == 5
    assert db.count() == 0
    assert db.clear() == 0


def test_persistence_wal_and_user_version(tmp_path: Path):
    p = tmp_path / "h.db"
    with HistoryDB(p) as d:
        d.add(HistoryRecord(prompt="keep"))
    with HistoryDB(p) as d:
        assert [r.prompt for r in d.list()] == ["keep"]
    conn = sqlite3.connect(p)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        names = {r[1] for r in conn.execute("PRAGMA index_list(history)")}
        assert "idx_history_ts" in names
    finally:
        conn.close()


def test_newer_schema_is_not_destroyed(tmp_path: Path):
    p = tmp_path / "h.db"
    conn = sqlite3.connect(p)
    conn.execute("PRAGMA user_version = 99")
    conn.execute("CREATE TABLE t (a)")
    conn.commit()
    conn.close()
    with pytest.raises(RuntimeError):
        HistoryDB(p)
    assert p.exists()


def test_concurrent_adds(db: HistoryDB):
    n_threads, per_thread = 8, 25
    errors: list[BaseException] = []

    def work(k: int) -> None:
        try:
            for i in range(per_thread):
                rid = db.add(HistoryRecord(prompt=f"t{k}-{i}"))
                db.update(rid, short="ok")
                db.list(limit=5)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(k,)) for k in range(n_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert db.count() == n_threads * per_thread
    assert len({r.id for r in db.list(limit=1000)}) == n_threads * per_thread


def test_corrupt_file_recovery(tmp_path: Path, caplog: pytest.LogCaptureFixture):
    p = tmp_path / "history.db"
    p.write_bytes(b"this is definitely not a sqlite database" * 50)
    with caplog.at_level("WARNING"), HistoryDB(p) as d:
        assert d.count() == 0
        rid = d.add(HistoryRecord(prompt="fresh"))
        assert d.get(rid) is not None
    backups = list(tmp_path.glob("history.db.bad-*"))
    assert len(backups) == 1
    assert backups[0].read_bytes().startswith(b"this is definitely")
    assert any(r.levelname == "WARNING" for r in caplog.records)


def test_corrupt_twice_keeps_both_backups(tmp_path: Path):
    p = tmp_path / "history.db"
    for _ in range(2):
        p.write_bytes(b"garbage" * 100)
        HistoryDB(p).close()
        p.unlink()
        for suffix in ("-wal", "-shm"):
            Path(str(p) + suffix).unlink(missing_ok=True)
    assert len(list(tmp_path.glob("history.db.bad-*"))) == 2


def test_locked_db_is_not_renamed(tmp_path: Path):
    p = tmp_path / "history.db"
    plain = sqlite3.connect(p, isolation_level=None)  # rollback-journal DB, valid but not WAL yet
    plain.execute("CREATE TABLE t (x)")
    plain.execute("BEGIN EXCLUSIVE")
    try:
        with pytest.raises(sqlite3.OperationalError):
            HistoryDB(p, timeout=0.1)
    finally:
        plain.execute("ROLLBACK")
        plain.close()
    assert p.exists()
    assert not list(tmp_path.glob("history.db.bad-*"))


def test_malformed_db_is_renamed(tmp_path: Path, caplog: pytest.LogCaptureFixture):
    p = tmp_path / "history.db"
    with HistoryDB(p) as d:
        for i in range(50):
            d.add(HistoryRecord(prompt=f"row {i}" * 20))
    for suffix in ("-wal", "-shm"):
        Path(str(p) + suffix).unlink(missing_ok=True)
    data = bytearray(p.read_bytes())
    data[4096:8192] = b"\xff" * 4096  # destroy page 2 but keep a valid header
    p.write_bytes(bytes(data))
    with caplog.at_level("WARNING"), HistoryDB(p) as d:
        assert d.count() == 0
    assert len(list(tmp_path.glob("history.db.bad-*"))) == 1
    assert str(tmp_path) not in caplog.text


def test_rename_failure_does_not_delete(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    p = tmp_path / "history.db"
    content = b"this is definitely not a sqlite database" * 50
    p.write_bytes(content)

    def boom(self: Path, target: object) -> None:
        raise PermissionError("locked by another process")

    monkeypatch.setattr(Path, "replace", boom)
    with pytest.raises(OSError):
        HistoryDB(p)
    assert p.read_bytes() == content
