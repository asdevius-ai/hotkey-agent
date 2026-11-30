"""Dev tool: show the island and cycle through all its states with fake data (for eyeballing).

Shows real windows on the desktop; it does not click or type anything. Not shipped behaviour.

    uv run python scripts/island_demo.py                 # full cycle, repeats until closed (Ctrl+C)
    uv run python scripts/island_demo.py --reduce-motion # pretend "Show animations" is off
    uv run python scripts/island_demo.py --once          # one cycle, then exit

The input box appears first: type something and press Enter (or wait 6 s), Esc hides it.
Signals are printed to the console. The cycle also replays the "stale running view" regression:
a result with the "Зберегти як макрос" offer auto-hides, the input box opens again with a long prompt and
the running view must show only the current step (elided at the right), no old button, no prompt.
The mascot shows every mood (thinking, working, paused, done, error); the first result expands to the
full answer and collapses again by itself. Click a result to expand it yourself, double-click it to
get the ``open_history`` signal. Your own mascot files in %APPDATA%/hotkey-agent/mascot are used too.
"""

from __future__ import annotations

import argparse
import signal
import sys
import time

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

from hotkey_agent.config import IslandCfg
from hotkey_agent.i18n import t
from hotkey_agent.ui import anim
from hotkey_agent.ui.island import Island, IslandState

FULL_ANSWER = ("Відкрив Блокнот, надрукував текст листа і зберіг файл на робочому столі як "
               "чернетка.txt.\n\nЩо зроблено:\n1. Запустив Блокнот.\n2. Надрукував текст (12 рядків).\n"
               "3. Зберіг файл і закрив зайві вікна.\n\nМожна відкрити файл і перевірити текст.\n\n") * 2
LONG_PS = ("PowerShell: Get-ChildItem -Path $env:TEMP -Recurse -Filter *.log | Where-Object "
           "{ $_.LastWriteTime -lt (Get-Date).AddDays(-30) } | Remove-Item -Force -Verbose")


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--reduce-motion", action="store_true")
    ap.add_argument("--once", action="store_true")
    args = ap.parse_args(argv)
    if args.reduce_motion:
        anim.reduce_motion = lambda: True

    app = QApplication(sys.argv[:1])
    island = Island(IslandCfg())
    for name in ("submitted", "dismissed", "answered", "confirm_answered", "resume_clicked",
                 "cancel_clicked", "open_history", "save_macro"):
        getattr(island, name).connect(lambda *a, n=name: print(f"signal {n}{a}", flush=True))

    started = time.monotonic()
    steps: list[tuple[float, object]] = []

    def at(delay: float, fn) -> None:  # noqa: ANN001
        steps.append((delay, fn))

    def running(step: str) -> None:
        island.set_running(step, "haiku", started)

    def reopen_with_long_prompt() -> None:
        island.show_input(["відкрий калькулятор"])
        island._edit.setText("відкрий калькулятор і порахуй 12345 помножити на 678 і покажи результат")

    def submit_if_input() -> None:
        if island.state is IslandState.INPUT:
            island._submit()

    at(0.0, lambda: island.show_input(["відкрий калькулятор", "яка погода", "відкрий блокнот"]))
    at(6.0, lambda: running("Думаю…") if island.state is IslandState.INPUT else None)
    at(2.0, lambda: island.set_step("Відкриваю Блокнот…"))
    at(2.0, lambda: island.set_step("Друкую текст у дуже довгому вікні з довгою назвою документа"))
    at(2.5, lambda: island.set_question("Зберегти файл перед закриттям?", ["Так", "Ні", "Скасувати"],
                                        False))
    at(4.0, lambda: island.set_question("Як назвати файл?", [], True))
    at(5.0, lambda: running("Зберігаю файл"))
    at(2.0, lambda: island.set_confirm(LONG_PS))
    at(6.0, lambda: running("Виконую команду PowerShell"))
    at(2.0, lambda: island.set_paused(4.0))
    at(5.0, lambda: running("Продовжую"))
    at(2.0, lambda: island.set_done("Блокнот відкрито, текст надруковано і файл збережено на робочому "
                                    "столі як чернетка.txt — можна перевіряти.", 1, True, full=FULL_ANSWER))
    at(1.5, lambda: island.set_expanded(True))      # what a single click does
    at(3.0, lambda: island.set_expanded(False))
    # regression: the done view auto-hides (answer_seconds), then a new task starts
    at(island._cfg.answer_seconds + 1.5, reopen_with_long_prompt)
    at(2.5, submit_if_input)
    at(1.0, lambda: running("Відкриваю Калькулятор і рахую 12345 × 678 у вікні з дуже довгою назвою"))
    at(3.0, lambda: island.set_paused(0.0, title=t("island.tray_paused"), countdown=False))
    at(3.0, lambda: running("Продовжую"))
    at(2.0, lambda: island.set_done("Результат: 8 369 910", 2, False, full="Результат: 8 369 910"))
    at(4.0, lambda: island.set_error("Не вдалося знайти вікно Блокнота"))
    at(6.0, lambda: island.set_error("Зупинено", stopped=True))
    at(6.0, None)   # end of cycle

    idx = {"i": 0}

    def advance() -> None:
        i = idx["i"]
        if i >= len(steps):
            if args.once:
                app.quit()
                return
            idx["i"] = 0
            i = 0
        delay, fn = steps[i]
        idx["i"] = i + 1
        QTimer.singleShot(int(delay * 1000), lambda: (fn() if fn else None, advance()))

    signal.signal(signal.SIGINT, lambda *_: app.quit())
    keepalive = QTimer()          # lets Python see Ctrl+C while Qt runs
    keepalive.start(250)
    keepalive.timeout.connect(lambda: None)
    advance()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
