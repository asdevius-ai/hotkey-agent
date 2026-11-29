"""Headless integration test of app.App wiring with fake_claude (no real hotkeys, hooks, clipboard or desktop)."""

import os
import sys
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication

FAKE = Path(__file__).resolve().parent / "fake_claude" / "fake_claude.py"


class FakeHotkeys:
    def __init__(self, on_trigger):
        self.on_trigger = on_trigger

    def reregister_all(self, mapping):
        return {k: (True, "") for k in mapping}

    def stop(self, timeout=0):
        pass


class FakeHooks:
    def __init__(self, on_real_input, *a, **k):
        self.on_real_input = on_real_input
        self.started = 0

    def start(self):
        self.started += 1
        return True

    def stop(self, timeout=0):
        pass


@pytest.fixture()
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("HOTKEY_AGENT_HOME", str(tmp_path))
    from hotkey_agent import config, context
    from hotkey_agent.win32 import hotkeys, input_hooks

    cfg = config.Config()
    cfg.general.claude_command = [sys.executable, str(FAKE)]
    cfg.general.first_run_done = True
    cfg.general.check_updates = False
    config.save_config(cfg)
    monkeypatch.setattr(hotkeys, "HotkeyManager", FakeHotkeys)
    monkeypatch.setattr(input_hooks, "InputHookThread", FakeHooks)
    monkeypatch.setattr(context, "gather", lambda c, h=None: context.ContextBundle(
        window_title=None, process_name=None, selected_text=None, clipboard=None, truncated=[], excluded=[]))
    from hotkey_agent.app import App

    qapp = QApplication.instance() or QApplication([])
    a = App(qapp, [])
    yield a
    a.quit()


def pump(pred, timeout=20.0):
    qapp = QApplication.instance()
    end = time.time() + timeout
    while time.time() < end:
        qapp.processEvents()
        if pred():
            return True
        time.sleep(0.02)
    return False


def test_llm_task_end_to_end(app):
    app.on_submit("скажи привіт")
    assert pump(lambda: app.running is not None)
    assert pump(lambda: app.running is None)
    recs = app.history.list()
    assert recs and recs[0].prompt == "скажи привіт" and recs[0].status == "success"
    assert app.last_success is not None
    assert app.island.state.name in ("DONE", "HIDDEN", "HIDING")


def test_kill_switch_stops_task(app, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", "hang")
    app.session.shutdown()
    app.session = app._new_session()
    app.session.start()
    app.on_submit("довга задача")
    assert pump(lambda: app.running is not None)
    time.sleep(0.5)
    app.kill_switch()
    assert pump(lambda: app.running is None)
    assert app.history.list()[0].status == "stopped"


def test_kill_switch_during_context_gathering_cancels_start(app, monkeypatch):
    from hotkey_agent import context

    def slow_gather(c, h=None):
        time.sleep(0.5)
        return context.ContextBundle(None, None, None, None, [], [])

    monkeypatch.setattr(context, "gather", slow_gather)
    app.on_submit("щось зроби")
    assert app.submitting
    app.kill_switch()
    pump(lambda: False, timeout=1.5)
    assert app.running is None and not app.submitting
    assert app.history.list() == []


def test_pause_is_ignored_while_question_pending(app, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", "hang")
    app.session.shutdown()
    app.session = app._new_session()
    app.session.start()
    app.on_submit("довга задача")
    assert pump(lambda: app.running is not None)
    calls = []
    monkeypatch.setattr(app.pause, "on_real_input", lambda: calls.append(1))
    app.running.question_id = "q1"
    app.hooks.on_real_input("mouse")       # user moves the mouse towards the question
    assert calls == []
    app.running.question_id = None
    app.hooks.on_real_input("mouse")
    assert calls == [1]
    app.kill_switch()
    assert pump(lambda: app.running is None)


def test_fast_path_runs_locally(app, monkeypatch):
    from hotkey_agent import actions

    done = []
    monkeypatch.setattr(actions, "execute", lambda a: (done.append(a.kind) or (True, "ok")))
    app.on_submit("гучніше")
    assert pump(lambda: bool(done))
    assert pump(lambda: bool(app.history.list()))
    assert app.history.list()[0].model == "local"
    assert app.running is None
