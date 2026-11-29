# hotkey-agent

Утиліта для Windows 10/11: глобальний хоткей (за замовчуванням `Ctrl+Alt+Space`) відкриває маленьке поле
вводу поверх будь-якого вікна. Ви пишете команду, а Claude через **Claude Code CLI під вашою підпискою**
виконує її на ПК: клацає, вводить текст, керує вікнами, запускає програми. Працює переважно через
UI Automation ([Windows-MCP](https://github.com/CursorTouch/Windows-MCP)), без скріншотів. Прогрес і
результат показує компактний "острівець" у стилі Dynamic Island.

> Статус: у розробці. Розділи нижче заповнюються поетапно.

## Вимоги
- Windows 10/11 x64
- [Claude Code CLI](https://code.claude.com/docs), встановлений і залогінений під підпискою:
  `irm https://claude.ai/install.ps1 | iex`, потім `claude auth login`
- [uv](https://docs.astral.sh/uv/) (`winget install astral-sh.uv`): Windows-MCP запускається через `uvx`

## Встановлення
_Буде на етапі 5._

## Використання
_Буде._

## Швидкі правила (fast_path.toml)
_Буде на етапі 2._

## Макроси
_Буде._

## Налаштування і значення за замовчуванням
_Буде._

## Безпека і ризики
_Буде: prompt injection, повний доступ агента до ПК, whitelist інструментів, підтвердження, пауза, kill-switch._

## Як працює лічильник ліміту
_Буде._

## Розробка
Див. [CLAUDE.md](CLAUDE.md) і [ARCHITECTURE.md](ARCHITECTURE.md).
