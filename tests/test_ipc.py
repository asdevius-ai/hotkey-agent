import threading
import time
from multiprocessing.connection import Client, Listener

import pytest

from hotkey_agent import ipc
from hotkey_agent.ipc import IpcError, IpcServer, ipc_request


@pytest.fixture
def server():
    started: list[IpcServer] = []

    def make(handler):
        srv = IpcServer(handler)
        srv.start()
        started.append(srv)
        return srv

    yield make
    for srv in started:
        srv.stop()


def test_roundtrip_and_address_shape(server) -> None:
    srv = server(lambda msg: {"echo": msg, "ok": "так"})
    assert srv.address.startswith(r"\\.\pipe\hotkey-agent-")
    assert len(bytes.fromhex(srv.authkey_hex)) == 32
    reply = ipc_request(srv.address, srv.authkey_hex, {"op": "x", "text": "привіт"}, 5)
    assert reply == {"echo": {"op": "x", "text": "привіт"}, "ok": "так"}


def test_handler_exception_does_not_kill_server(server) -> None:
    def handler(msg):
        if msg.get("op") == "boom":
            raise RuntimeError("bad")
        return {"fine": True}

    srv = server(handler)
    with pytest.raises(IpcError):
        ipc_request(srv.address, srv.authkey_hex, {"op": "boom"}, 5)
    assert ipc_request(srv.address, srv.authkey_hex, {"op": "ok"}, 5) == {"fine": True}


def test_handler_error_reply_shape(server) -> None:
    srv = server(lambda msg: 1 / 0)
    conn = Client(srv.address, family="AF_PIPE", authkey=bytes.fromhex(srv.authkey_hex))
    conn.send_bytes(b'{"op": "x"}')
    assert conn.poll(5)
    assert b'"error"' in conn.recv_bytes()
    conn.close()


def test_blocking_handler_does_not_block_others(server) -> None:
    release = threading.Event()

    def handler(msg):
        if msg["op"] == "gate":
            release.wait(5)
            return {"allow": True}
        return {"quick": True}

    srv = server(handler)
    box: dict = {}
    th = threading.Thread(target=lambda: box.update(
        r=ipc_request(srv.address, srv.authkey_hex, {"op": "gate"}, 10)), daemon=True)
    th.start()
    time.sleep(0.2)
    t0 = time.monotonic()
    assert ipc_request(srv.address, srv.authkey_hex, {"op": "other"}, 5) == {"quick": True}
    assert time.monotonic() - t0 < 2
    release.set()
    th.join(5)
    assert box["r"] == {"allow": True}


def test_wrong_key_rejected(server) -> None:
    srv = server(lambda msg: {"ok": True})
    with pytest.raises(IpcError):
        ipc_request(srv.address, "00" * 32, {"op": "x"}, 3)
    with pytest.raises(IpcError):
        ipc_request(srv.address, "not-hex", {"op": "x"}, 3)
    assert ipc_request(srv.address, srv.authkey_hex, {"op": "x"}, 3) == {"ok": True}


def test_unreachable_address_fails_fast() -> None:
    t0 = time.monotonic()
    with pytest.raises(IpcError):
        ipc_request(r"\\.\pipe\hotkey-agent-nonexistent-0000", "00" * 32, {"op": "x"}, 5)
    with pytest.raises(IpcError):
        ipc_request("", "", {"op": "x"}, 5)
    assert time.monotonic() - t0 < 3


def test_reply_timeout(server) -> None:
    srv = server(lambda msg: (time.sleep(3), {"late": True})[1])
    t0 = time.monotonic()
    with pytest.raises(IpcError):
        ipc_request(srv.address, srv.authkey_hex, {"op": "x"}, 0.5)
    assert time.monotonic() - t0 < 2


def test_connect_timeout_on_stalled_server(monkeypatch) -> None:
    # A listener that accepts but never answers the auth challenge: Client() would block forever.
    address = r"\\.\pipe\hotkey-agent-test-stall-" + str(time.monotonic_ns())
    listener = Listener(address, family="AF_PIPE")
    held = []
    th = threading.Thread(target=lambda: held.append(listener.accept()), daemon=True)
    th.start()
    monkeypatch.setattr(ipc, "CONNECT_TIMEOUT", 0.5)
    t0 = time.monotonic()
    with pytest.raises(IpcError):
        ipc_request(address, "00" * 32, {"op": "x"}, 5)
    assert time.monotonic() - t0 < 2
    for c in held:
        c.close()
    listener.close()


def test_garbage_request_and_server_survives(server) -> None:
    srv = server(lambda msg: {"ok": True})
    conn = Client(srv.address, family="AF_PIPE", authkey=bytes.fromhex(srv.authkey_hex))
    conn.send_bytes(b"\xff not json")
    assert conn.poll(5)
    assert b"bad request" in conn.recv_bytes()
    conn.close()
    assert ipc_request(srv.address, srv.authkey_hex, {"op": "x"}, 3) == {"ok": True}


def test_stop_unblocks_and_refuses_new_connections() -> None:
    srv = IpcServer(lambda msg: {"ok": True})
    srv.start()
    assert ipc_request(srv.address, srv.authkey_hex, {"op": "x"}, 3) == {"ok": True}
    t0 = time.monotonic()
    srv.stop()
    assert time.monotonic() - t0 < 3
    assert srv._thread is None
    with pytest.raises(IpcError):
        ipc_request(srv.address, srv.authkey_hex, {"op": "x"}, 2)
    srv.stop()  # idempotent


def test_reply_timeout_is_typed(server) -> None:
    srv = server(lambda msg: (time.sleep(2), {"late": True})[1])
    with pytest.raises(ipc.IpcTimeout):
        ipc_request(srv.address, srv.authkey_hex, {"op": "x"}, 0.3)
    with pytest.raises(ipc.IpcTimeout):
        ipc_request(srv.address, srv.authkey_hex, {"op": "x"}, 0)  # no time left: nothing is sent


def test_cancel_event_wakes_wait_early(server) -> None:
    release = threading.Event()
    srv = server(lambda msg: (release.wait(5), {"allow": True})[1])
    cancel = threading.Event()
    threading.Timer(0.3, cancel.set).start()
    t0 = time.monotonic()
    with pytest.raises(ipc.IpcCancelled):
        ipc_request(srv.address, srv.authkey_hex, {"op": "gate"}, 10, cancel=cancel)
    assert time.monotonic() - t0 < 1.5
    with pytest.raises(ipc.IpcCancelled):  # already cancelled: no request at all
        ipc_request(srv.address, srv.authkey_hex, {"op": "gate"}, 10, cancel=cancel)
    release.set()
    assert ipc_request(srv.address, srv.authkey_hex, {"op": "x"}, 3, cancel=threading.Event()) == {"allow": True}


def test_op_timeouts() -> None:
    assert ipc.op_timeout("gate") == ipc.GATE_TIMEOUT + ipc.REPLY_GRACE
    assert ipc.op_timeout("confirm") == ipc.CONFIRM_TIMEOUT + ipc.REPLY_GRACE
    assert ipc.op_timeout("ask") == ipc.ASK_TIMEOUT + ipc.REPLY_GRACE
    assert ipc.op_timeout("config") == ipc.DEFAULT_TIMEOUT + ipc.REPLY_GRACE
    assert ipc.CONNECT_TIMEOUT == 2.0
