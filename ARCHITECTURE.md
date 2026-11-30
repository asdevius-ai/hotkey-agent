# hotkey-agent: architecture and contracts

This document is binding for all contributors (human or agent). A module may only rely on other modules
through the contracts below. Changing a contract requires the orchestrator to update this file first.

## 1. Process model

```
hotkey-agent.exe (GUI, PySide6, single instance)
 ├─ IPC server (named pipe, multiprocessing.connection, per-run authkey)
 ├─ SessionManager ── claude -p (haiku, persistent)            ── stdin/stdout stream-json
 │                 ├─ claude -p (sonnet, lazy)                     │
 │                 └─ claude -p (opus, lazy)                       │ spawns (stdio MCP)
 │                                                                 ▼
 │                                          hk-mcp-proxy.exe ──► uvx windows-mcp==0.9.0 serve
 │                                          (whitelist, pause gate,  (UI Automation, input, apps)
 │                                           AskUser, recording)
 │                                                ▲ one short IPC connection per gate/ask/report
 └────────────────────────────────────────────────┘
```

* `claude` sees ONE MCP server named `hk` (the proxy). Tool names in claude: `mcp__hk__<Tool>`.
* The proxy spawns upstream Windows-MCP with a pinned version and `ANONYMIZED_TELEMETRY=false`.
* Pause / cancel / kill-switch are enforced in the proxy (gate before every input tool), so the agent
  physically cannot click/type while paused, independent of what the model decides.
* Real user input is detected by low-level hooks in the GUI process (injected flag filtering).
* Destructive calls (see `tool_policy.is_destructive_call`) need an explicit "Так" in the island
  (IPC `confirm`) before the proxy forwards them; this does not depend on the model asking first.
* Frozen build ships TWO exes in one PyInstaller one-folder dist: `hotkey-agent.exe` (windowed GUI) and
  `hk-mcp-proxy.exe` (console subsystem, reliable stdio). From source the proxy is
  `[sys.executable, "-m", "hotkey_agent.mcp_proxy"]`.
* NO kill-on-close Job Object and NO whole-tree kills: programs the agent opens for the user (Notepad,
  a browser...) are descendants of windows-mcp and must survive kill-switch / cancel / exit. Use
  `procutil.kill_infra_tree(pid)` (kills only claude/proxy/uv/python/windows-mcp/powershell/conhost and
  never descends into other programs). A GUI crash closes the pipes: claude gets stdin EOF and exits,
  the proxy gets stdin EOF and kills its upstream with `kill_infra_tree`.

## 2. Package layout and ownership

`src/hotkey_agent/` (owner = who may edit; others read only)

| File / package | Purpose | Owner (stage) |
|---|---|---|
| `__init__.py`, `__main__.py` | version, entry point (`main()`), `--mcp-proxy` passthrough | orchestrator |
| `paths.py` | all filesystem locations | implementer (2a) |
| `config.py` | dataclass config, TOML load/save, defaults, validation | implementer (2a) |
| `i18n/__init__.py`, `i18n/uk.py` | `t(key, **fmt)`, Ukrainian strings | implementer (2a); later keys added by orchestrator |
| `logging_setup.py` | rotating logs, command/tool-call log toggle | implementer (2a) |
| `procutil.py` | infrastructure-only process-tree kill (§1) | orchestrator |
| `tool_policy.py` | whitelist defaults, PAUSE_TOOLS, destructive-call check (single source of truth) | orchestrator |
| `events.py` | TaskEvent dataclasses (§7) shared by session, app, UI | hard-problems (2a) |
| `history.py` | SQLite history | implementer (2a) |
| `stream_protocol.py` | stream-json parse/encode, typed events | hard-problems (2a) |
| `claude_session.py` | claude processes, restart, model routing, task lifecycle | hard-problems (2b) |
| `system_prompt.py` | the appended system prompt text (Ukrainian rules) | hard-problems (2b) |
| `fast_path.py`, `resources/fast_path.default.toml` | local commands without LLM | implementer (2b) |
| `actions.py` | local executors: hotkeys, launch app, open URL, PowerShell, volume/media | implementer (2b) |
| `macros.py` | record / classify / store / replay / fallback | implementer (2b) |
| `ipc.py` | IPC server/client and message schema | hard-problems (2c) |
| `mcp_proxy/` | MCP stdio proxy (`__main__.py`, `proxy.py`, `upstream.py`) | hard-problems (2c) |
| `pause.py` | pause state machine (pure logic) | hard-problems (2c) |
| `control.py` | app-side IPC handler: gate/confirm/ask/tool_done/config, task binding, kill-switch (§10a) | hard-problems (2c) |
| `context.py` | active window, selection (UIA / safe copy), clipboard (exclusion flags) | implementer (2c) |
| `usage_meter.py` | limit meter: real rate-limit data if present, else own stats | implementer (2c) |
| `win32/` (`api.py`, `hotkeys.py`, `input_hooks.py`, `monitors.py`, `window_style.py`) | ctypes Win32 | hard-problems (3) |
| `autostart.py`, `admin_task.py` | HKCU Run key, Task Scheduler highest privileges | hard-problems (3) |
| `cdp.py` | optional Chromium CDP (127.0.0.1 only, off by default) | implementer (4) |
| `updater.py` | GitHub latest release check + SHA256 | implementer (5) |
| `ui/island.py`, `ui/anim.py` | input box + Dynamic-Island window | hard-problems (4) |
| `ui/theme.py` | shared visual tokens: Claude palette, radii, fonts, motion timings | orchestrator |
| `ui/style.py` | per-window Qt stylesheet built from theme tokens (never set globally) | implementer (4) |
| `ui/edge_frame.py`, `ui/tray_icon.py` | screen-edge frame, dynamic tray icon | implementer (4) |
| `ui/settings_window.py`, `ui/history_window.py`, `ui/onboarding.py`, `ui/macro_confirm.py` | windows | implementer (4) |
| `app.py` | orchestration, Qt signal bridge, single instance | orchestrator (4) |

Tests: `tests/test_<module>.py` owned by the module owner. `tests/fake_claude/` owned by hard-problems (2a).
Build: `build/` (gitignored) output; `packaging/` (spec, Inno script), `scripts/build.ps1`: hard-problems (5).

## 3. Paths (`paths.py`)

```python
def app_dir() -> Path            # %APPDATA%\hotkey-agent (created on demand); env HOTKEY_AGENT_HOME overrides (tests)
def config_path() -> Path        # app_dir()/config.toml
def fast_path_rules_path() -> Path  # app_dir()/fast_path.toml (copied from resources default on first run)
def macros_path() -> Path        # app_dir()/macros.toml
def history_db_path() -> Path    # app_dir()/history.sqlite3
def usage_path() -> Path         # app_dir()/usage.json
def logs_dir() -> Path           # app_dir()/logs
def workspace_dir() -> Path      # app_dir()/workspace  (cwd for claude, empty dir)
def runtime_dir() -> Path        # app_dir()/run  (generated mcp config, per-run files)
def resource_path(name: str) -> Path  # works from source and from PyInstaller (_MEIPASS)
```

## 4. Config (`config.py`)

`config.toml`, sections map 1:1 to frozen-free dataclasses. Unknown keys are ignored, invalid values fall
back to defaults with a logged warning, a corrupt file is renamed to `config.toml.bad-<ts>` and defaults
are used. Saving is atomic (write temp + replace).

```python
@dataclass class GeneralCfg:  default_model="haiku"; autostart=False; admin_mode=False; check_updates=True
                              claude_command: list[str] = ["claude"]   # argv prefix; tests use fake_claude
                              uvx_command: list[str] = ["uvx"]; language="uk"; first_run_done=False
@dataclass class HotkeysCfg:  show_input="Ctrl+Alt+Space"; kill_switch="Ctrl+Alt+Esc"
@dataclass class IslandCfg:   answer_seconds=5.0; max_width=420; max_height=120
@dataclass class PauseCfg:    enabled=True; auto_resume_seconds=4.0   # clamp 1..30
@dataclass class EdgeFrameCfg: enabled=True
@dataclass class ContextCfg:  active_window=True; selected_text=True; clipboard=True; max_chars=4000
                              selection_copy_fallback=True
@dataclass class ToolsCfg:    windows_mcp_version="0.9.0"; vision_fallback=False
                              whitelist: list[str] = list(tool_policy.DEFAULT_WHITELIST)
@dataclass class CdpCfg:      enabled=False; port=9222
@dataclass class SessionCfg:  idle_rotate_minutes=10; max_turns_per_process=30; restart_backoff_max_s=30
@dataclass class UsageCfg:    budget_usd_5h=5.0; budget_usd_week=50.0
@dataclass class HistoryCfg:  enabled=True; retention_days=90
@dataclass class LoggingCfg:  enabled=True; log_tool_calls=True; retention_days=14
@dataclass class Config:      general, hotkeys, island, pause, edge_frame, context, tools, cdp, session,
                              usage, history, logging   (all with defaults)

def load_config(path: Path | None = None) -> Config
def save_config(cfg: Config, path: Path | None = None) -> None
```

## 5. i18n

`t(key: str, **kwargs) -> str` looks up `uk.STRINGS[key]` and applies `str.format(**kwargs)`;
missing key returns the key itself (and logs once). Keys are dotted: `island.done`, `tray.tooltip`, ...

## 6. Stream protocol (`stream_protocol.py`)

Input line (one JSON object per line, UTF-8, `\n`):
`{"type":"user","message":{"role":"user","content":"<text>"},"parent_tool_use_id":null}`

```python
def encode_user_message(text: str) -> str          # returns the line incl. trailing "\n"
def parse_line(line: str) -> list[Event]           # never raises; garbage -> [UnknownEvent(raw)]

@dataclass class Usage: input_tokens=0; output_tokens=0; cache_read_input_tokens=0; cache_creation_input_tokens=0
@dataclass class SystemInit: session_id: str; model: str; tools: list[str]; mcp_servers: list[dict]
@dataclass class AssistantText: text: str
@dataclass class ToolUse: id: str; name: str; input: dict
@dataclass class ToolResult: tool_use_id: str; content: str; is_error: bool
@dataclass class RateLimit: info: dict               # raw rate_limit_info, fields vary
@dataclass class ResultEvent: subtype: str; is_error: bool; result: str; duration_ms: int;
                              num_turns: int; total_cost_usd: float | None; usage: Usage; model_usage: dict
@dataclass class SystemOther: subtype: str; raw: dict  # api_retry, permission_denied, ...
@dataclass class UnknownEvent: raw: str
Event = SystemInit | AssistantText | ToolUse | ToolResult | RateLimit | ResultEvent | SystemOther | UnknownEvent
```
Only `parent_tool_use_id == null` messages are top level; nested ones are still parsed.
Additions (implemented, binding): `AssistantText/ToolUse/ToolResult.parent: str | None`,
`ResultEvent.session_id: str`, `ResultEvent.errors: list[str]` (error subtypes have no `result` text),
`SystemInit.api_key_source: str | None` (used to warn when `ANTHROPIC_API_KEY` overrides the subscription),
`tool_result_text(content) -> str`, and
```python
class StreamDecoder:  feed(data: bytes) -> list[Event]; flush() -> list[Event]   # partial lines, CRLF, bad UTF-8
```
`UnknownEvent.raw` is truncated to 2000 chars; consumers must never log raw events.

### fake_claude (`tests/fake_claude/fake_claude.py`)
Accepts the same argv as real claude (ignores unknown flags), reads stream-json from stdin, writes
stream-json to stdout. Scenario chosen by env `FAKE_CLAUDE_SCENARIO` or by a prefix in the user text
`[scenario:<name>]`: `answer` (default), `tools` (ToolUse + ToolResult events then result), `question`
(calls `mcp__hk__AskUser`), `error` (result is_error), `crash` (exits code 3 mid-turn), `slow` (sleeps),
`rate_limit` (emits a rate_limit_event). Extra scenarios: `error_exec` (error subtype without result text), `hang` (never answers), `denied`
(calls a non-allowed tool -> permission_denied + `permission_denials`). Env: `FAKE_CLAUDE_INIT=startup|
first_turn|per_turn` (default startup), `FAKE_CLAUDE_TOOL_CALLS` (JSON list of calls),
`FAKE_CLAUDE_RATE_LIMIT_STATUS`, `FAKE_CLAUDE_SLOW_S`, `FAKE_CLAUDE_USE_MCP=1` (real MCP stdio client
against the `hk` server from --mcp-config; a crashed server yields an is_error tool_result, like the real
CLI). After each turn a `result`. Records argv/options/cwd/MCP env to `FAKE_CLAUDE_ARGV_FILE` if set.

## 7. Claude session (`claude_session.py`)

```python
def build_argv(cfg: Config, model: str, mcp_config_path: Path, system_prompt_path: Path) -> list[str]
    # flags only; SessionManager prepends resolve_claude_command(cfg)
def write_mcp_config(cfg: Config, ipc_address: str, ipc_authkey_hex: str) -> Path  # runtime_dir()/mcp.json
def route_model(text: str, default_model: str) -> tuple[str, str]   # "!!x"->("opus","x"), "!x"->("sonnet","x")

class Busy(RuntimeError): ...                       # defined in claude_session.py
def resolve_claude_command(cfg: Config) -> list[str]  # shutil.which on argv[0], prefers .exe; raises FileNotFoundError

class SessionManager:
    def __init__(self, cfg: Config, sink: Callable[[TaskEvent], None],
                 ipc_address: str, ipc_authkey_hex: str) -> None   # sink called from worker threads
    def start(self) -> None                          # pre-starts the default model process
    def submit(self, task_id: str, prompt: str, model: str) -> None   # one task at a time; raises Busy
    def cancel(self, task_id: str, reason: str = "killed") -> None    # kills the process tree, emits TaskFinished(stopped)
    def shutdown(self) -> None                       # graceful: close stdin, wait 3 s, kill tree
```
TaskEvent dataclasses live in `events.py` (also used by app/UI):
```python
TaskStarted(task_id, model)
TaskStep(task_id, text)                 # human-readable step, e.g. t("step.app_launch", name="Блокнот")
TaskToolCall(task_id, tool, args, ok: bool | None)   # ok=None when started
TaskFinished(task_id, status: Literal["success","error","stopped"], short: str, full: str,
             model: str, duration_ms: int, usage: Usage, cost_usd: float | None, tool_calls: list[dict])
SessionStatus(model, state: Literal["starting","ready","crashed","restarting"], detail: str)
RateLimitInfo(info: dict)
TaskQuestion(task_id, call_id, question, options, allow_text)   # from IPC ask
TaskConfirm(task_id, call_id, tool, summary)                    # from IPC confirm
TaskPaused(task_id, seconds_left); TaskResumed(task_id)
```
`TaskEvent` is the union of all of the above (isinstance-friendly).
Behaviour: argv contains `-p --input-format stream-json --output-format stream-json --verbose --model <m>
--tools "" --strict-mcp-config --mcp-config <file> --allowedTools <mcp__hk__X ...> --permission-mode dontAsk
--append-system-prompt-file <runtime_dir()/system_prompt.txt> --setting-sources project
--no-session-persistence --disable-slash-commands` (flags verified against claude 2.1.330; the
`-file` variant avoids passing multi-line Ukrainian text through argv; `--setting-sources project` with
an empty cwd keeps the user's own hooks/settings out of agent sessions). Never
`--dangerously-skip-permissions`, never `--bare` (it disables subscription OAuth).
Env for the child: inherited + `MCP_TIMEOUT=180000` (first uvx run downloads Python 3.14 + deps) and
`MCP_TOOL_TIMEOUT=900000` (a gated call may wait for pause/confirm). cwd = `workspace_dir()`. Child
created with `CREATE_NO_WINDOW` (no Job Object, see §1). Crash -> `SessionStatus(crashed)`, running
task finishes with `error`, restart with exponential backoff (1,2,4..max). Process is rotated (fresh one
started, old closed) after `idle_rotate_minutes` idle or after `max_turns_per_process` TASKS.
`short` = first sentence of the result, <= 200 chars.
Implemented behaviour (binding): a transient crash -> `SessionStatus("restarting", error.claude_crashed)`;
`"crashed"` only when giving up (>5 exits in 60 s -> error.claude_restart_failed, or claude not found ->
error.claude_not_found): the app then shows the onboarding hint. Idle rotation only for processes that ran
a task (default model is replaced, idle sonnet/opus are just closed). If claude cannot start, `submit`
emits TaskStarted + TaskFinished(error) instead of raising; `start()` never raises. The session does NOT
write tool calls to the audit log: the app does it from `AgentControl.on_tool_done`. Events reach the sink
from one dispatcher thread, in order.
Verified facts (claude 2.1.330, see stream_protocol docstring): in a streaming-input process `usage` in
`result` is per turn, but `total_cost_usd` and `modelUsage` are CUMULATIVE for the process: the session
must report per-task deltas (and reset the baseline when a process is replaced). `system/init` may come
once or per turn; do not block on it. A `success` result can still have `is_error: true`
(e.g. "Not logged in"), and that must map to status `error`.

### 7a. Speed (implemented 2026-11-30, binding)
* No idle rotation by default (`session.idle_rotate_minutes = 0`); a process rotates after
  `max_turns_per_process` tasks or when its context estimate (sum of per-turn input + cache-creation tokens)
  reaches `session.max_context_tokens` (150k). Rotation starts a warmed standby and swaps when it is ready.
* Warm-up (`session.warmup = True`): one hidden turn right after a process starts (app start, restarts,
  standby) so MCP is connected and the prompt cache primed; never reaches the sink/history; a submit during
  warm-up is queued behind it. `SessionManager.is_warm(model)`.
* `mcp_proxy/upstream.py` launches an installed `windows-mcp` tool exe (uv tool dir) when its version equals
  the pin, else falls back to `uvx --python 3.14 --from windows-mcp==<ver>`. Onboarding offers
  `uv tool install --python 3.14 windows-mcp==<ver>` (explicit click only).
* Default whitelist trimmed (Move, WaitFor, MultiSelect, MultiEdit, DisplayInventory off by default).
* App launch rules live in the system prompt (Start-menu names are LOCALISED; Notepad/Calculator via
  System32 exe, Explorer/Settings/Task Manager via hotkeys). `tool_policy.normalize_app_name`,
  `system_app_executable`, `system_app_shortcut` exist but are not wired into the proxy.
* Proxy pause handling: in-flight gated calls are watched (IPC probe); on pause `notifications/cancelled`
  is sent upstream; long key-by-key Type is chunked within the first line with a gate per chunk; MultiEdit
  is forwarded per field. Known gap: multi-line key-by-key Type cannot be interrupted mid-call.

## 8. IPC (`ipc.py`)

Transport: `multiprocessing.connection` `AF_PIPE`, address `\\.\pipe\hotkey-agent-<pid>-<rand>`, authkey 32
random bytes (hex passed to the proxy via env `HK_IPC_ADDRESS`, `HK_IPC_KEY` in mcp.json). One connection
per request: client sends one dict, server replies one dict, connection closes.

```python
class IpcServer:
    def __init__(self, handler: Callable[[dict], dict]) -> None   # handler runs on a server worker thread
    address: str; authkey_hex: str
    def start(self) -> None; def stop(self) -> None
def ipc_request(address: str, authkey_hex: str, msg: dict, timeout: float,
                cancel: threading.Event | None = None) -> dict
# raises IpcError; subclasses IpcTimeout (budget/timeout) and IpcCancelled (claude cancelled the call)
# Messages are JSON over send_bytes/recv_bytes (never pickle).
```
Messages proxy -> app:
* `{"op":"gate","call_id":str,"tool":str,"args":dict}` -> `{"allow":bool,"reason":str}`; the app blocks the
  reply while paused (up to the pause cancel), replies `allow:false` when cancelled/killed/no task.
* `{"op":"confirm","call_id":str,"tool":str,"args":dict,"summary":str}` -> `{"allow":bool}` (destructive call;
  island shows the action, buttons "Так"/"Ні")
* `{"op":"ask","call_id":str,"question":str,"options":list[str],"allow_text":bool}` -> `{"answer":str|None}`
* `{"op":"tool_done","call_id":str,"tool":str,"args":dict,"ok":bool,"duration_ms":int,"summary":str}` -> `{}`
* `{"op":"config"}` -> `{"whitelist":[...],"vision":bool,"windows_mcp_version":str,"uvx":[...]}`

Timeouts (client side): connect 2 s; `gate` 600 s, `confirm`/`ask` 300 s, others 5 s. Expiry or any
IPC error = deny / `answer:null` (fail closed). The app side never blocks longer than these: `gate`
returns as soon as the pause ends (auto-resume, "Продовжити") or is cancelled; unanswered
`confirm` = deny, unanswered `ask` = null and the tool result tells the model the user did not answer.
These are below `MCP_TOOL_TIMEOUT` so claude never times out first.

## 9. MCP proxy (`mcp_proxy/`)

stdio JSON-RPC 2.0, newline-delimited (MCP stdio transport). `main(argv: list[str]) -> int`.
Started by claude as `[hk-mcp-proxy.exe]` (frozen) or `[python, -m, hotkey_agent.mcp_proxy]` (source);
env `HK_IPC_ADDRESS`, `HK_IPC_KEY` come from mcp.json.
* Gets its config via IPC `config`, then spawns upstream
  `uvx --python 3.14 --from windows-mcp==<ver> windows-mcp serve --tools <tool_policy.allowed_tools(...)>`,
  `--no-control` (0.9.0 has its own "desktop control" layer: a Tk consent countdown dialog, its own input
  protection and idle-wait; it would compete with our pause and show foreign UI, so it is disabled and our
  proxy gate + hooks do that job), env `ANONYMIZED_TELEMETRY=false`; forwards initialize/notifications.
* Verified windows-mcp 0.9.0 tool args (src/windows_mcp/tools/*.py): `App(mode=launch|launch_executable|
  resize|switch, name, window_loc, window_size, executable, args, cwd)`, `Click(loc|label, button, clicks)`,
  `Type(text, loc|label, clear, caret_position, press_enter)`, `Scroll(loc|label, type, direction, ...)`,
  `Move(loc|label, drag, from_loc, duration)`, `Shortcut(shortcut: str)`, `Wait(duration: int)`,
  `WaitFor(condition, text, window_name, timeout, interval, use_dom)`, `PowerShell(command, timeout,
  max_output)`, `Process(mode=list|kill, name, pid, sort_by, limit, force)`, `Clipboard(mode=get|set, text)`,
  `FileSystem(mode=read|write|copy|move|delete|list|search|info, path, ...)`, `Registry(mode=get|set|delete|
  list, path, name, value)`, `Snapshot(use_vision, use_dom, use_annotation, use_ui_tree, display, region,
  save_path)`, `Screenshot(use_annotation, display, region, save_path)`, `MultiSelect(locs|labels,
  press_ctrl)`, `MultiEdit(locs|labels)`, `DisplayInventory()`. CLI `serve` has `--tools`, `--exclude-tools`,
  `--control/--no-control`. The proxy drops `tool_policy.STRIP_ARGS` (save_path) before forwarding.
* `tools/list`: upstream tools filtered by the whitelist + own tool `AskUser {question, options[], allow_text}`.
* `tools/call` order: (1) not allowed -> result `isError:true`; (2) tool in `tool_policy.PAUSE_TOOLS` ->
  `gate` (blocks while paused, deny after cancel/kill); (3) `tool_policy.is_destructive_call` -> `confirm`;
  (4) `Snapshot` with vision off -> `use_vision` forced false; `Clipboard` read -> proxy checks the
  clipboard exclusion flags itself (`context.clipboard_is_excluded()`) and returns "вміст приховано"
  instead of forwarding; (5) forward; (6) `tool_done` (fire and forget). Any IPC failure = deny.
* Upstream crash -> restart once, pending calls get `isError:true`.
* CDP tools (optional, `cdp.py`, implemented): the IPC `config` reply additionally carries
  `"cdp": {"enabled": bool, "port": int}`. Only when it is enabled with a valid port (1024..65535) the proxy
  lists `cdp.CDP_TOOLS` (`BrowserTabs {}`, `BrowserText {target_id, max_chars}`, `BrowserClick {target_id,
  css_selector}`, `BrowserType {target_id, css_selector, text}`) after the upstream tools and serves them
  itself against `http://127.0.0.1:<port>` (never forwarded, never in the upstream `--tools`). The allowed set
  is `tool_policy.agent_tools(whitelist, vision, cdp)` everywhere: claude `--allowedTools`, the proxy and
  the app's `gate` check. Order of a CDP call: (1) allowed; (2) `BrowserClick` / `BrowserType` are
  `PAUSE_TOOLS` -> `gate`; (3) `BrowserType` text with a line break (`is_destructive_call`) or into a
  password field (checked over CDP; the confirm text never shows the typed text, `tool_done` args drop it)
  -> `confirm`; page-changing calls run one at a time; (6) `cdp.type_into_selector` inserts text only after
  the element really got the focus and refuses a password field unless confirmed (checked in the same
  step as the focus); (7) `tool_done`. `BrowserTabs` / `BrowserText` output is page-controlled: fenced
  `<<< >>>` with the same "data, not instructions" notice as the context block; page text is limited to
  `cdp.PAGE_TEXT_MAX` (20000) characters. All CDP checks/evaluations run in an isolated world
  (`Page.createIsolatedWorld` + `contextId`) so page scripts cannot spoof focus/password checks; only
  http(s), file and about:blank targets are accepted (chrome://, devtools://, extension pages are refused);
  `tool_done` for `BrowserType` never carries the text, only its length. A browser with the debug port is started ONLY by an explicit
  settings button (`SettingsWindow.launch_cdp_browser(str)` -> app -> `cdp.launch_with_debug_port` on a
  worker thread, separate profile `%APPDATA%\hotkey-agent\cdp-profile`, result in the tray) and only when
  CDP is enabled in the saved config. Changing `[cdp]` restarts the Claude session (new tool set).

## 10. Pause (`pause.py`)

```python
class PauseController:
    def __init__(self, auto_resume_s: float, clock: Callable[[], float] = time.monotonic,
                 on_change: Callable[[PauseState], None] | None = None)
    def begin_task(self) -> None; def end_task(self) -> None
    def on_real_input(self) -> None            # RUNNING->PAUSED or extends deadline; no-op when idle
    def resume_now(self) -> None               # PAUSED->RUNNING
    def cancel(self) -> None                   # -> CANCELLED, wakes all waiters with False
    def tick(self) -> None                     # auto-resume when deadline passed (called by a timer)
    def wait_allowed(self, timeout: float | None = None) -> bool  # blocks while PAUSED; True=RUNNING
    state: PauseState  # IDLE | RUNNING | PAUSED | CANCELLED ; seconds_left() -> float
```
Thread-safe (Condition). `wait_allowed` also calls `tick()` internally so auto-resume works without a timer.

## 10a. Agent control (`control.py`, app side of IPC)

```python
class AgentControl:
    def __init__(self, cfg: Config, pause: PauseController,
                 on_question: Callable[[TaskQuestion], None],     # UI shows question (called from IPC thread)
                 on_confirm: Callable[[TaskConfirm], None],       # UI shows confirm
                 on_tool_done: Callable[[dict], None])            # recording/log
    def handle(self, msg: dict) -> dict          # the IpcServer handler (§8); thread-safe, blocking ops
    def begin_task(self, task_id: str) -> None; def end_task(self) -> None
    def kill(self) -> None                      # kill-switch: deny everything until next begin_task, wake waiters
    def answer_question(self, call_id: str, answer: str | None) -> None
    def answer_confirm(self, call_id: str, allow: bool) -> None
```
No task -> gate/confirm deny, ask -> null. gate blocks on `pause.wait_allowed()` (max 600 s). confirm/ask block
on a per-call Event (max 300 s). kill/cancel wakes all waiters with deny/null.

## 11. Fast path, actions, macros

```python
# actions.py
@dataclass class Action: kind: Literal["hotkey","launch","url","powershell","volume","media","window"]; value: str|dict
def execute(action: Action) -> tuple[bool, str]          # (ok, message), raises nothing
# fast_path.py
class FastPath:
    def __init__(self, rules_path: Path) -> None          # builtin rules + user rules (user first)
    def match(self, text: str) -> FastMatch | None          # FastMatch(rule_name, actions: list[Action], reply: str)
    def reload(self) -> None; errors: list[str]           # rule file problems for the settings UI
# macros.py
@dataclass class Macro: name; kind: Literal["replay","prompt"]; command: str; actions: list[Action]; created: str
def classify(tool_calls: list[dict]) -> tuple[Literal["replay","prompt"], list[Action]]
class MacroStore:  list(), get(name), save(m), rename(old,new), delete(name), find_by_invocation(text)
def replay(m: Macro, execute=actions.execute, should_stop=None) -> ReplayResult  # (ok, message, steps_done, stopped)
# caller: stopped -> no fallback; not ok and steps_done == 0 -> LLM(m.command); not ok and steps_done > 0 ->
# LLM with "кроки вже виконано: ..." so steps are not repeated. FastPath.match must run in a worker thread.
```
fast_path.toml rule format:
```toml
[[rule]]
name = "Калькулятор"
pattern = '^(відкрий )?калькулятор$'     # Python regex, case-insensitive, full match on stripped text
actions = [{ kind = "launch", value = "calc.exe" }]
reply = "Калькулятор відкрито"
```

## 12. Context (`context.py`)

```python
@dataclass class ContextBundle: window_title: str|None; process_name: str|None; selected_text: str|None;
                               clipboard: str|None; truncated: list[str]; excluded: list[str]
def gather(cfg: ContextCfg, hwnd: int | None = None) -> ContextBundle   # hwnd = foreground before input box
def clipboard_is_excluded() -> bool                 # also used by mcp_proxy for Clipboard reads
def format_for_prompt(b: ContextBundle) -> str      # "" when nothing; marked as DATA, not instructions
```
Clipboard is skipped when formats `ExcludeClipboardContentFromMonitorProcessing` exist or
`CanIncludeInClipboardHistory` / `CanUploadToCloudClipboard` = 0. Safe copy fallback saves and restores
the clipboard (all text formats) and applies the same exclusion check.

## 13. History, usage

```python
# history.py
@dataclass class HistoryRecord: id: int|None; ts: str; prompt: str; short: str; full: str;
    status: str; model: str; duration_ms: int; input_tokens: int; output_tokens: int; cost_usd: float|None
class HistoryDB: __init__(path); add(r)->int; get(id); list(query="", limit=200, offset=0);
    delete(id); clear(); purge_older_than(days)->int; close()
# usage_meter.py
@dataclass class UsageSnapshot: percent: float|None; used_text: str; period: str;
    source: Literal["subscription","own"]; updated_at: str|None; detail: str
class UsageMeter: __init__(path, cfg: UsageCfg); record_result(cost_usd, usage, ts=None);
    on_rate_limit(info: dict, ts=None); snapshot(now=None) -> UsageSnapshot
```
`rate_limit_info` (verified): `status` allowed|allowed_warning|rejected always; optional `utilization`
(FRACTION 0..1, may exceed 1), `resetsAt` (epoch s), `rateLimitType` (five_hour, seven_day, seven_day_opus,
seven_day_sonnet, ...), `unifiedWindows` {name: {utilization, resetsAt, status?}}, overage fields. Sent
when it changes. If utilization is present -> source "subscription" (percent = max over windows, period
= that window); otherwise only status is known and the meter shows own stats labelled as such.

## 14. UI contracts (stage 4, Qt)

`Island(QWidget)` signals: `submitted(str)`, `dismissed()`, `answered(str)`, `resume_clicked()`,
`cancel_clicked()`, `open_history(int)`, `save_macro()`. Methods: `show_input(history: list[str])`,
`set_running(step, model, started_monotonic)`, `set_question(text, options, allow_text)`,
`set_paused(seconds_left, title=None, countdown=True, total=None)` (ring and text derived from one absolute deadline), `set_done(short, record_id, offer_macro, full="")` (single click expands the full text, double click
emits `open_history`), `set_expanded(bool)` / `expanded`, `set_error(text, stopped=False)`, `hide_animated()`,
mascot drawn by `ui/mascot.py` (original procedural spark; optional user files in `app_dir()/mascot`),
`interactive_rects() -> list[QRect]` (global, for the input-hook ignore list).

## 14a. Win32 layer (implemented, binding)

```python
# win32/hotkeys.py   (own thread + message loop; on_trigger(name) is called on the hotkey thread)
parse_hotkey(spec) -> (mods | MOD_NOREPEAT, vk); format_hotkey(mods, vk) -> str
HotkeyManager(on_trigger).register(name, spec) -> (ok, msg); unregister(name);
    reregister_all({name: spec}) -> {name: (ok, msg)}; bindings(); stop()
# win32/input_hooks.py   (own hook thread + dispatcher thread; callbacks run on the dispatcher thread)
InputHookThread(on_real_input(kind), ignore_point(x, y) -> bool, ignore_keyboard() -> bool, throttle_s=0.15)
    .start() -> bool; .stop(); .active; .rearm(); .start_watchdog()  # re-armed at task start + watchdog every 20 s or when hooks miss input
# win32/monitors.py   (physical pixels)
MonitorInfo(handle, rect, work_rect, dpi, scale, primary); foreground_window(); monitor_for_window(hwnd);
monitor_for_point(x, y); all_monitors(); top_center_position(mon, w_px, h_px, margin_px=12)
# win32/window_style.py
set_noactivate(hwnd, on); set_click_through(hwnd, on); set_topmost(hwnd) -> bool; reduce_motion_enabled();
is_own_process_window(hwnd); force_foreground(hwnd) -> bool
```
The app gives the hook thread a thread-safe snapshot of the island's interactive rects (physical px) and
an "island has focus" flag. Low-level hooks may not see input going to elevated windows when the app is
not elevated (admin mode solves it).

## 15. Conventions

* Python 3.12, `uv`, ruff, pytest; type hints everywhere; no GUI or real claude in unit tests.
* Desktop-touching tests are marked `@pytest.mark.desktop` and excluded by default/CI.
* Logs never contain gathered context (clipboard/selection); tool-call logging (on by default, can be
  turned off) stores tool names and args truncated to 300 chars; never secrets.
* `app.run(argv: list[str]) -> int` is the GUI entry point.
* Logging per process: `setup_logging(cfg, console=False, name="hotkey-agent")`; the GUI uses the default,
  the MCP proxy uses `name=f"mcp-proxy-{pid}"` (no shared rotating file between processes).
  `log_command` receives the raw typed command only, never the composed prompt with context.
* Log messages never contain full user paths (use file names).
* Low-level hooks run on their own thread with its own message loop (a busy GUI thread must not get them
  removed by LowLevelHooksTimeout). Input while the island itself has focus or the pointer is inside
  `Island.interactive_rects()` is not "real input" for pause purposes.
* Data location: `%APPDATA%\hotkey-agent` for config, macros, history, logs (as the product spec says).
