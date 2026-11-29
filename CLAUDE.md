# CLAUDE.md: hotkey-agent

Windows 10/11 tray utility: a global hotkey opens a small command box; the command is executed by the
Claude Code CLI (`claude -p`, the user's subscription login) through an MCP proxy in front of
CursorTouch Windows-MCP. Progress is shown in a "Dynamic Island" style window. UI language: Ukrainian.

Read **ARCHITECTURE.md** before changing code: it holds module contracts and file ownership.

## Layout
- `src/hotkey_agent/`: application package (see ARCHITECTURE.md §2 for every module)
- `src/hotkey_agent/mcp_proxy/`: MCP stdio proxy (pause gate, whitelist, AskUser, recording)
- `src/hotkey_agent/ui/`: PySide6 windows (island, tray, settings, history, onboarding)
- `src/hotkey_agent/win32/`: ctypes Win32 (hotkeys, low-level hooks, monitors)
- `src/hotkey_agent/i18n/uk.py`: ALL user-facing strings
- `tests/`: headless unit tests; `tests/fake_claude/`: fake `claude -p` stream-json CLI
- `packaging/`, `scripts/build.ps1`: PyInstaller + Inno Setup; `.github/workflows/`: CI and release

## Commands
- Setup: `uv sync --group dev`
- Tests: `uv run pytest` (desktop tests excluded; run them only on request: `uv run pytest -m desktop`)
- Lint: `uv run ruff check .` (auto-fix: `uv run ruff check . --fix`)
- Run from source: `uv run python -m hotkey_agent`
- Privacy scan (before every push): `uv run python scripts/check_secrets.py`
- Build installer: `powershell -ExecutionPolicy Bypass -File scripts/build.ps1`

## Rules
- Run tests + ruff before every commit; the privacy scan before every push.
- Never commit secrets, tokens, `.env`, logs, user configs, history DB, personal paths, names or e-mails.
- Commits and PRs: NO `Co-Authored-By`, NO "Generated with Claude Code", no session links or other AI
  attribution. Do not change git config. Never force-push to main.
- The product calls Claude ONLY through the installed `claude` CLI. No API keys, no OAuth token handling,
  no direct Anthropic API calls, no claude.ai scraping, no undocumented endpoints,
  no `--dangerously-skip-permissions`, no `--bare` (it disables subscription login).
- Windows-MCP is pinned (`tools.windows_mcp_version`); upgrade only manually.
- All user-visible strings via `hotkey_agent.i18n.t()`.
- Desktop-touching checks (real mouse/keyboard/windows) run strictly one at a time, never in parallel.
- Do not add features that were not requested.
