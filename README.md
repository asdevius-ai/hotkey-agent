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

Прості команди виконуються миттєво й локально, без звернення до Claude: гучність, медіа-клавіші,
розкладка вікон, "відкрий <програма або сайт>". Власні правила лежать у файлі
`%APPDATA%\hotkey-agent\fast_path.toml` (його створює застосунок при першому запуску з прикладами).
Ваші правила перевіряються першими, потім вбудовані. Після змін перезавантажте правила
в налаштуваннях. Некоректне правило пропускається, а причина видна в налаштуваннях.

```toml
[[rule]]
name = "Скріншот"
pattern = '^(зроби )?скріншот$'        # регулярний вираз Python, регістр не важливий, збіг по всьому тексту
actions = [{ kind = "hotkey", value = "win+shift+s" }]
reply = "Виділіть область екрана"      # необов'язково
```

Типи дій (`kind`): `hotkey` ("ctrl+shift+esc"), `launch` ("блокнот", "calc.exe" або
`{ target = "code", args = ["C:\\proj"] }`), `url` (лише http/https), `powershell` (текст скрипту,
без вікна, таймаут 30 с), `volume` (`{ op = "set", percent = 30 }`; op: up, down, set, mute, unmute,
toggle_mute), `media` (play_pause, next, prev, stop), `window` (minimize_all, snap_left, snap_right,
maximize, minimize, restore). Іменовані групи регулярного виразу підставляються як `{назва}`:
`pattern = '^знайди (?P<q>.+)$'` і `value = "https://www.google.com/search?q={q}"`.
Команда з кількома діями ("відкрий блокнот і напиши привіт") завжди йде до Claude.
Правила з `powershell` виконуються без підтвердження, тому пишіть їх самі й не копіюйте з неперевірених джерел.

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
