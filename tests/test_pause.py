import threading
import time

from hotkey_agent.pause import PauseController, PauseState


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def make(auto: float = 4.0):
    clock = FakeClock()
    changes: list[PauseState] = []
    pc = PauseController(auto, clock=clock, on_change=changes.append)
    return pc, clock, changes


def waiter(pc: PauseController, timeout: float = 5.0):
    box: dict = {}

    def run() -> None:
        box["result"] = pc.wait_allowed(timeout)

    th = threading.Thread(target=run, daemon=True)
    th.start()
    return th, box


def test_idle_input_is_noop() -> None:
    pc, _, changes = make()
    pc.on_real_input()
    assert pc.state == PauseState.IDLE
    assert changes == []
    assert pc.wait_allowed(0.1) is False


def test_running_allows_immediately() -> None:
    pc, _, changes = make()
    pc.begin_task()
    assert pc.state == PauseState.RUNNING
    assert pc.wait_allowed(0) is True
    assert changes == [PauseState.RUNNING]


def test_auto_resume_with_tick() -> None:
    pc, clock, changes = make(4.0)
    pc.begin_task()
    pc.on_real_input()
    assert pc.state == PauseState.PAUSED
    assert pc.seconds_left() == 4.0
    clock.now += 3.9
    pc.tick()
    assert pc.state == PauseState.PAUSED
    clock.now += 0.2
    pc.tick()
    assert pc.state == PauseState.RUNNING
    assert pc.seconds_left() == 0.0
    assert changes == [PauseState.RUNNING, PauseState.PAUSED, PauseState.RUNNING]


def test_new_input_extends_deadline() -> None:
    pc, clock, changes = make(4.0)
    pc.begin_task()
    pc.on_real_input()
    clock.now += 3.0
    pc.on_real_input()  # extend: deadline is now +4 from here
    assert abs(pc.seconds_left() - 4.0) < 1e-9
    clock.now += 3.0
    pc.tick()
    assert pc.state == PauseState.PAUSED
    clock.now += 1.5
    pc.tick()
    assert pc.state == PauseState.RUNNING
    assert changes.count(PauseState.PAUSED) == 1  # extension is not a state change


def test_waiter_wakes_on_auto_resume_without_timer() -> None:
    pc, clock, _ = make(4.0)
    pc.begin_task()
    pc.on_real_input()
    th, box = waiter(pc)
    time.sleep(0.2)
    assert th.is_alive()
    clock.now += 5.0  # wait_allowed ticks itself
    th.join(2)
    assert box["result"] is True
    assert pc.state == PauseState.RUNNING


def test_resume_now_wakes_waiter() -> None:
    pc, _, _ = make(30.0)
    pc.begin_task()
    pc.on_real_input()
    th, box = waiter(pc)
    time.sleep(0.15)
    started = time.monotonic()
    pc.resume_now()
    th.join(2)
    assert box["result"] is True
    assert time.monotonic() - started < 1.0


def test_cancel_wakes_waiters_with_false() -> None:
    pc, _, changes = make(30.0)
    pc.begin_task()
    pc.on_real_input()
    threads = [waiter(pc) for _ in range(3)]
    time.sleep(0.15)
    pc.cancel()
    for th, box in threads:
        th.join(2)
        assert box["result"] is False
    assert pc.state == PauseState.CANCELLED
    assert pc.wait_allowed(0) is False
    pc.on_real_input()  # no-op while cancelled
    assert pc.state == PauseState.CANCELLED
    assert changes[-1] == PauseState.CANCELLED
    pc.begin_task()
    assert pc.state == PauseState.RUNNING


def test_wait_timeout_while_paused() -> None:
    pc, _, _ = make(30.0)
    pc.begin_task()
    pc.on_real_input()
    started = time.monotonic()
    assert pc.wait_allowed(0.3) is False
    assert 0.25 < time.monotonic() - started < 2.0
    assert pc.state == PauseState.PAUSED


def test_end_task_wakes_waiter_and_goes_idle() -> None:
    pc, _, _ = make(30.0)
    pc.begin_task()
    pc.on_real_input()
    th, box = waiter(pc)
    time.sleep(0.1)
    pc.end_task()
    th.join(2)
    assert box["result"] is False
    assert pc.state == PauseState.IDLE
    pc.cancel()  # idle: no-op
    assert pc.state == PauseState.IDLE


def test_callback_outside_lock_and_errors_swallowed() -> None:
    seen: list[PauseState] = []
    holder: dict = {}

    def cb(state: PauseState) -> None:
        seen.append(state)
        # another thread must be able to take the lock while the callback runs
        th = threading.Thread(target=holder["pc"].seconds_left, daemon=True)
        th.start()
        th.join(1)
        assert not th.is_alive()
        raise RuntimeError("boom")

    pc = PauseController(4.0, clock=FakeClock(), on_change=cb)
    holder["pc"] = pc
    pc.begin_task()
    pc.on_real_input()
    pc.resume_now()
    assert seen == [PauseState.RUNNING, PauseState.PAUSED, PauseState.RUNNING]
