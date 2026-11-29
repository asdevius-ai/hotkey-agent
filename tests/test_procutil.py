import subprocess
import sys
import time

import psutil

from hotkey_agent import procutil


def _spawn_tree(user_app_name_ok: bool):
    """python root -> python child (infra) -> sleeping grandchild."""
    code = (
        "import subprocess,sys,time;"
        "subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']);"
        "time.sleep(60)"
    )
    return subprocess.Popen([sys.executable, "-c", code])


def test_kills_infra_descendants() -> None:
    root = _spawn_tree(True)
    try:
        deadline = time.time() + 5
        while time.time() < deadline and not psutil.Process(root.pid).children():
            time.sleep(0.05)
        kids = psutil.Process(root.pid).children()
        assert kids
        procutil.kill_infra_tree(root.pid)
        assert root.wait(timeout=5) is not None
        for k in kids:
            assert not k.is_running() or k.status() == psutil.STATUS_ZOMBIE
    finally:
        if root.poll() is None:
            root.kill()


def test_user_apps_are_not_traversed(monkeypatch) -> None:
    class P:
        def __init__(self, pid, name, children=()):
            self.pid, self._name, self._children = pid, name, list(children)

        def name(self):
            return self._name

        def children(self, recursive=False):
            return self._children

    grandchild = P(4, "python.exe")
    notepad = P(3, "notepad.exe", [grandchild])
    shell = P(2, "powershell.exe")
    root = P(1, "claude.exe", [notepad, shell])
    monkeypatch.setattr(procutil.psutil, "Process", lambda pid: root)
    names = [p.name() for p in procutil.infra_tree(1)]
    assert names == ["claude.exe", "powershell.exe"]
