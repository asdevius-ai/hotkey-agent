"""Dev tool: measure answer latency of the Claude session (cold start, warm answer, warm-up effect).

Runs a headless SessionManager: no GUI, no hotkeys, no input hooks. With the real CLI it starts the same
plumbing as the app (claude -p -> hk MCP proxy -> windows-mcp) behind a local IPC server whose gate denies
every desktop action (no task is ever bound), so nothing on the desktop is touched. Each real run sends a few
short prompts and COSTS SUBSCRIPTION USAGE.

    uv run python scripts/bench_latency.py --dry-run          # fake_claude, free, checks the script works
    uv run python scripts/bench_latency.py                    # real claude, default model haiku
    uv run python scripts/bench_latency.py --model sonnet --runs 3

All files (mcp.json, system prompt, proxy logs) go to a temporary HOTKEY_AGENT_HOME, so a running app is not
disturbed. Printed per scenario: seconds until the answer (median of --runs).
"""

from __future__ import annotations

import argparse
import os
import queue
import statistics
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FAKE_CLAUDE = ROOT / "tests" / "fake_claude" / "fake_claude.py"
DEFAULT_PROMPT = "скажи ок"
TIMEOUT_S = 300.0


def _setup_home() -> tempfile.TemporaryDirectory:
    tmp = tempfile.TemporaryDirectory(prefix="hk-bench-")
    os.environ["HOTKEY_AGENT_HOME"] = tmp.name  # before importing hotkey_agent.paths users
    return tmp


class _Bench:
    def __init__(self, claude_command: list[str], model: str) -> None:
        from hotkey_agent.config import Config
        from hotkey_agent.control import AgentControl
        from hotkey_agent.ipc import IpcServer
        from hotkey_agent.pause import PauseController

        self.claude_command = claude_command
        self.model = model
        self.Config = Config
        pause = PauseController(4.0)
        # Never bound to a task: gate/confirm deny, ask is answered with "no answer" at once.
        self.control = AgentControl(Config(), pause, lambda q: self.control.answer_question(q.call_id, None),
                                    lambda c: self.control.answer_confirm(c.call_id, False), lambda d: None)
        self.ipc = IpcServer(self.control.handle)
        self.ipc.start()

    def close(self) -> None:
        self.ipc.stop()

    def manager(self, warmup: bool):
        from hotkey_agent.claude_session import SessionManager

        cfg = self.Config()
        cfg.general.claude_command = list(self.claude_command)
        cfg.general.default_model = self.model
        cfg.session.warmup = warmup
        events: queue.Queue = queue.Queue()
        mgr = SessionManager(cfg, events.put, self.ipc.address, self.ipc.authkey_hex)
        return mgr, events


def _wait(pred: Callable[[], bool], timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return False


def _ask(mgr, events: queue.Queue, model: str, prompt: str, task_id: str) -> tuple[float, str]:
    from hotkey_agent.events import TaskFinished

    started = time.monotonic()
    mgr.submit(task_id, prompt, model)
    deadline = started + TIMEOUT_S
    while time.monotonic() < deadline:
        try:
            ev = events.get(timeout=0.5)
        except queue.Empty:
            continue
        if isinstance(ev, TaskFinished) and ev.task_id == task_id:
            return time.monotonic() - started, ev.status
    return float("nan"), "timeout"


def run(claude_command: list[str], model: str, prompt: str, runs: int) -> list[tuple[str, list[float], str]]:
    bench = _Bench(claude_command, model)
    rows: dict[str, list[float]] = {"cold first answer (no warm-up)": [], "warm answer": [],
                                    "warm-up turn (hidden)": [], "first answer after warm-up": [],
                                    "first answer submitted during warm-up": []}
    notes: dict[str, str] = {}
    try:
        for n in range(runs):
            # 1) cold: process started, prompt sent right away, no warm-up (the old behaviour)
            mgr, events = bench.manager(warmup=False)
            mgr.start()
            secs, status = _ask(mgr, events, model, prompt, f"cold{n}")
            rows["cold first answer (no warm-up)"].append(secs)
            notes["cold first answer (no warm-up)"] = status
            secs, status = _ask(mgr, events, model, prompt, f"warm{n}")
            rows["warm answer"].append(secs)
            notes["warm answer"] = status
            mgr.shutdown()

            # 2) warm-up, user types after it finished
            mgr, events = bench.manager(warmup=True)
            t0 = time.monotonic()
            mgr.start()
            ok = _wait(lambda m=mgr: m.is_warm(model), TIMEOUT_S)
            rows["warm-up turn (hidden)"].append(time.monotonic() - t0 if ok else float("nan"))
            notes["warm-up turn (hidden)"] = "ok" if ok else "timeout"
            secs, status = _ask(mgr, events, model, prompt, f"afterwarm{n}")
            rows["first answer after warm-up"].append(secs)
            notes["first answer after warm-up"] = status
            mgr.shutdown()

            # 3) warm-up, user types immediately (queued behind the warm-up)
            mgr, events = bench.manager(warmup=True)
            mgr.start()
            secs, status = _ask(mgr, events, model, prompt, f"queued{n}")
            rows["first answer submitted during warm-up"].append(secs)
            notes["first answer submitted during warm-up"] = status
            mgr.shutdown()
    finally:
        bench.close()
    return [(name, vals, notes.get(name, "")) for name, vals in rows.items()]


def print_table(rows: list[tuple[str, list[float], str]], title: str) -> None:
    print(title)
    width = max(len(r[0]) for r in rows)
    print(f"{'scenario'.ljust(width)}  median s   all runs            last status")
    for name, vals, note in rows:
        med = statistics.median(vals) if vals else float("nan")
        runs = ", ".join(f"{v:.2f}" for v in vals)
        print(f"{name.ljust(width)}  {med:8.2f}   {runs:<18}  {note}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="use tests/fake_claude instead of the real CLI")
    ap.add_argument("--model", default="haiku")
    ap.add_argument("--prompt", default=DEFAULT_PROMPT)
    ap.add_argument("--runs", type=int, default=1)
    ap.add_argument("--claude", default="claude", help="claude command (real mode)")
    args = ap.parse_args(argv)
    if args.runs < 1:
        ap.error("--runs must be >= 1")
    tmp = _setup_home()
    try:
        if args.dry_run:
            cmd = [sys.executable, str(FAKE_CLAUDE)]
            title = "DRY RUN (fake_claude, no MCP, numbers are meaningless)"
        else:
            cmd = [args.claude]
            title = f"real claude, model {args.model}, prompt {args.prompt!r}"
        rows = run(cmd, args.model, args.prompt, args.runs)
        print_table(rows, title)
        failed = [r for r in rows if r[2] not in ("success", "ok")]
        return 1 if failed else 0
    finally:
        tmp.cleanup()


if __name__ == "__main__":
    sys.exit(main())
