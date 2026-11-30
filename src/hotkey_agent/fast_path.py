"""Fast path: local rules that run a command without the LLM (ARCHITECTURE.md section 11).

User rules (fast_path.toml) are checked first, then the built-in Ukrainian rules. Text is stripped,
casefolded and whitespace-collapsed; the whole text must match. A command that contains several
action intents ("відкрий блокнот і напиши привіт") never matches: it goes to the LLM.
"""

from __future__ import annotations

import logging
import re
import tomllib
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote

from hotkey_agent import actions, paths
from hotkey_agent.actions import ACTION_KINDS, Action
from hotkey_agent.i18n import t

log = logging.getLogger(__name__)

DEFAULT_RULES_RESOURCE = "fast_path.default.toml"


@dataclass
class FastMatch:
    rule_name: str
    actions: list[Action]
    reply: str


def can_launch(name: str) -> bool:
    """True when `name` is a known alias, an App Paths entry or a Start-menu shortcut."""
    try:
        return actions.resolve_launch_target(name, allow_raw=False) is not None
    except Exception:
        log.exception("can_launch failed")
        return False


# ----------------------------------------------------------------------------------------------
# text normalisation
# ----------------------------------------------------------------------------------------------

_PLEASE_RE = re.compile(r"(?:,\s*)?\bбудь\s+ласка\b\s*,?", re.IGNORECASE)
_TRAILING_PUNCT = " .!?"
_MULTI_INTENT_RE = re.compile(r"[,;]|\s(?:і|й|та|потім|тоді|and|then)\s", re.IGNORECASE)


def _collapse(text: str) -> str:
    return " ".join(str(text).split())


def _prepare(text: str) -> tuple[str, str]:
    """Return (original-case text, casefolded text) without 'будь ласка' and trailing punctuation."""
    s = _collapse(text)
    s = _collapse(_PLEASE_RE.sub(" ", s)).strip(_TRAILING_PUNCT)
    return s, s.casefold()


def _multi_intent(text: str) -> bool:
    return bool(_MULTI_INTENT_RE.search(f" {text} "))


# ----------------------------------------------------------------------------------------------
# built-in rules
# ----------------------------------------------------------------------------------------------

Builder = Callable[["re.Match[str]", str], "tuple[list[Action], str] | None"]


@dataclass
class _Builtin:
    name: str
    regex: re.Pattern[str]
    build: Builder  # (match, original-case text) -> (actions, reply) | None


def _static(actions_: list[tuple[str, Any]], reply_key: str) -> Builder:
    def build(_m: re.Match[str], _orig: str) -> tuple[list[Action], str]:
        return [Action(kind, value) for kind, value in actions_], t(reply_key)  # type: ignore[arg-type]

    return build


def _build_volume_set(m: re.Match[str], _orig: str) -> tuple[list[Action], str]:
    percent = min(100, int(m.group("p")))
    return [Action("volume", {"op": "set", "percent": percent})], t("fast.volume_set", percent=percent)


def _build_url(m: re.Match[str], orig: str) -> tuple[list[Action], str] | None:
    raw = orig[m.start("url") : m.end("url")]
    url = _as_url(raw)
    if url is None:
        return None
    return [Action("url", url)], t("fast.opened_url")


def _build_launch(m: re.Match[str], orig: str) -> tuple[list[Action], str] | None:
    app = orig[m.start("app") : m.end("app")].strip()
    if not app or _multi_intent(app):
        return None
    if _as_url(app) is not None:  # the URL rule handles those; never launch a "domain"
        return None
    if not can_launch(app):
        return None
    return [Action("launch", app)], t("fast.opened_app", name=app)


# A bare "name.tld" is a URL only when the last label is a well-known TLD (so "readme.md",
# "report.pptx", "index.html", "data.json" are files, not sites). "www." or an http(s) scheme is explicit.
_COMMON_TLDS = frozenset(
    {"com", "org", "net", "ua", "io", "dev", "app", "ai", "gov", "edu", "info", "me", "tv", "co", "eu", "de", "uk", "pl", "us"}
)
_FILE_EXTENSIONS = frozenset(
    {"exe", "msi", "bat", "cmd", "lnk", "txt", "py", "dll", "ps1", "js", "sys", "pdf", "doc", "docx", "xls", "xlsx", "png", "jpg", "zip", "rar", "log", "ini"}
)
_BARE_DOMAIN_RE = re.compile(r"^(www\.)?(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+([a-z]{2,24})(?::\d+)?(?:[/?#]\S*)?$", re.I)


def _as_url(text: str) -> str | None:
    """'github.com' -> 'https://github.com'; http(s) URLs pass through; anything else None."""
    s = text.strip()
    if re.match(r"^https?://", s, re.IGNORECASE):
        return actions.validate_url(s)
    m = _BARE_DOMAIN_RE.match(s)
    if not m:
        return None
    tld = m.group(2).casefold()
    if tld in _FILE_EXTENSIONS:
        return None
    if not m.group(1) and tld not in _COMMON_TLDS:
        return None
    return actions.validate_url("https://" + s)


_OPEN = r"(?:відкрий|відкрити|запусти|запустити)"


def _rx(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern, re.IGNORECASE)


_BUILTIN_RULES: list[_Builtin] = [
    _Builtin(
        "volume_up",
        _rx(r"(?:зроби )?(?:гучніше|голосніше|(?:додай|збільш(?:и)?|підніми|прибав(?:и)?) (?:гучність|звук))"),
        _static([("volume", {"op": "up"})], "fast.volume_up"),
    ),
    _Builtin(
        "volume_down",
        _rx(r"(?:зроби )?(?:тихіше|тише|(?:зменш(?:и)?|зніж(?:и)?|убав(?:и)?) (?:гучність|звук))"),
        _static([("volume", {"op": "down"})], "fast.volume_down"),
    ),
    _Builtin(
        "volume_set",
        _rx(r"(?:встанови |постав |зроби )?(?:гучність|звук)(?: на)? (?P<p>\d{1,3}) ?(?:%|відсотків|відсотки|відсоток)?"),
        _build_volume_set,
    ),
    _Builtin(
        "mute",
        _rx(r"(?:(?:вимкни|відключи|вимкнути) (?:звук|гучність)|без звуку|заглуши(?: звук)?|mute)"),
        _static([("volume", {"op": "mute"})], "fast.mute"),
    ),
    _Builtin(
        "unmute",
        _rx(r"(?:(?:увімкни|включи|верни|ввімкни|увімкнути) (?:звук|гучність)|unmute)"),
        _static([("volume", {"op": "unmute"})], "fast.unmute"),
    ),
    _Builtin(
        "play_pause",
        # No bare "продовжи": that is a natural follow-up meant for Claude, not a media key.
        _rx(r"(?:пауза|постав на паузу|pause|play|play ?/ ?pause|play pause|відтвори|відновити відтворення)"),
        _static([("media", "play_pause")], "fast.media_play_pause"),
    ),
    _Builtin(
        "media_stop",
        _rx(r"(?:зупини відтворення)"),  # no bare "стоп"/"stop": a follow-up meant for Claude
        _static([("media", "stop")], "fast.media_stop"),
    ),
    _Builtin(
        "media_next",
        _rx(r"(?:наступний трек|наступна (?:пісня|композиція)|next(?: track)?|перемкни трек)"),
        _static([("media", "next")], "fast.media_next"),
    ),
    _Builtin(
        "media_prev",
        _rx(r"(?:попередній трек|попередня (?:пісня|композиція)|prev(?:ious)?(?: track)?)"),
        _static([("media", "prev")], "fast.media_prev"),
    ),
    _Builtin(
        "minimize_all",
        _rx(r"(?:згорни (?:все|всі вікна|усі вікна)|покажи робочий стіл|робочий стіл)"),
        _static([("window", "minimize_all")], "fast.minimize_all"),
    ),
    _Builtin(
        "snap_left",
        _rx(r"(?:(?:прикріпи |перемісти )?вікно (?:ліворуч|вліво|ліворуч екрана))"),
        _static([("window", "snap_left")], "fast.snap_left"),
    ),
    _Builtin(
        "snap_right",
        _rx(r"(?:(?:прикріпи |перемісти )?вікно (?:праворуч|вправо|праворуч екрана))"),
        _static([("window", "snap_right")], "fast.snap_right"),
    ),
    _Builtin(
        "maximize",
        _rx(r"(?:розгорни|максимізуй)(?: це| поточне)?(?: вікно)?"),
        _static([("window", "maximize")], "fast.window_maximize"),
    ),
    _Builtin(
        "minimize",  # after minimize_all: "згорни все" is handled there
        _rx(r"згорни(?: це| поточне| активне)?(?: вікно)?"),
        _static([("window", "minimize")], "fast.window_minimize"),
    ),
    _Builtin(
        # Alt+F4 goes to the foreground window, i.e. the window that was active before the input box (the
        # island hands the focus back on submit; the short wait covers that hand-over). Risk: with the
        # desktop in front Alt+F4 opens the "shut down Windows" dialog (it still needs a confirmation).
        "close_window",
        _rx(r"закрий(?: це| поточне| активне)? вікно"),
        _static([("wait", 0.15), ("hotkey", "alt+f4")], "fast.window_close"),
    ),
    _Builtin(
        "screenshot",
        _rx(r"(?:зроби )?(?:скріншот|скрін|знімок екрана)(?: екрана)?"),
        _static([("hotkey", "win+shift+s")], "fast.screenshot"),
    ),
    _Builtin(
        # A synthesized Win+L is ignored by Windows (the lock hotkey is handled before injected input), so
        # LockWorkStation is called through rundll32; the argument is quoted so PowerShell keeps the comma.
        "lock",
        _rx(r"(?:заблокуй|заблокувати|блокуй) (?:комп[ʼ'’`]?ютер|пк|екран|windows)"),
        _static([("powershell", "rundll32.exe 'user32.dll,LockWorkStation'")], "fast.lock"),
    ),
    _Builtin(
        "task_manager",
        _rx(rf"(?:{_OPEN} )?диспетчер завдань"),
        _static([("hotkey", "ctrl+shift+esc")], "fast.task_manager"),
    ),
    _Builtin(
        "settings",
        _rx(rf"(?:{_OPEN} )?(?:параметри(?: windows| системи)?|налаштування (?:windows|системи))"),
        _static([("hotkey", "win+i")], "fast.settings"),
    ),
    _Builtin(
        "explorer",
        _rx(rf"(?:{_OPEN} )?(?:файловий )?провідник"),
        _static([("hotkey", "win+e")], "fast.explorer"),
    ),
    _Builtin(
        "new_desktop",
        _rx(r"(?:створи |відкрий |додай )?новий (?:віртуальний )?робочий стіл"),
        _static([("hotkey", "ctrl+win+d")], "fast.new_desktop"),
    ),
    _Builtin(
        "clipboard_history",
        _rx(rf"(?:{_OPEN}|покажи) (?:історію |журнал )?буфер(?:а)? обміну|(?:історія|журнал) буфера обміну"),
        _static([("hotkey", "win+v")], "fast.clipboard_history"),
    ),
    _Builtin(
        "emoji",
        _rx(rf"(?:(?:{_OPEN}|покажи) )?(?:панель )?(?:емодзі|емоджі|смайлики)"),
        _static([("hotkey", "win+period")], "fast.emoji"),
    ),
    _Builtin(
        "open_url",
        _rx(rf"{_OPEN}(?: (?:сайт|сторінку|посилання))? (?P<url>\S+)"),
        _build_url,
    ),
    _Builtin(
        "launch",
        _rx(rf"{_OPEN}(?: програму| додаток)? (?P<app>.+)"),
        _build_launch,
    ),
]


# ----------------------------------------------------------------------------------------------
# user rules
# ----------------------------------------------------------------------------------------------


MAX_USER_INPUT = 500  # longer commands skip user regexes (ReDoS guard); they go to Claude

_PLACEHOLDER_RE = re.compile(r"\{(\w+)\}")
# PowerShell treats these four as single quotes, so each one must be doubled inside a '...' literal.
_PS_QUOTES = "'‘’‚‛"


def ps_quote(value: str) -> str:
    """A PowerShell single-quoted string literal for `value` (never interpreted as code)."""
    out = "".join(ch * 2 if ch in _PS_QUOTES else ch for ch in value)
    return "'" + out.replace("\r", " ").replace("\n", " ") + "'"


@dataclass
class _UserRule:
    name: str
    regex: re.Pattern[str]
    actions: list[tuple[str, Any]]
    reply: str = ""
    allow_multi: bool = False
    meta: dict[str, Any] = field(default_factory=dict)


def _subst(value: Any, groups: dict[str, str], mode: str = "raw") -> Any:
    """Single-pass `{group}` substitution. mode: raw | url (percent-encoded) | ps (PowerShell literal)."""
    if isinstance(value, str):

        def repl(m: re.Match[str]) -> str:
            val = groups.get(m.group(1))
            if val is None:
                return m.group(0)
            if mode == "url":
                return quote(val, safe="")
            if mode == "ps":
                return ps_quote(val)
            return val

        return _PLACEHOLDER_RE.sub(repl, value)
    if isinstance(value, dict):
        return {k: _subst(v, groups, mode) for k, v in value.items()}
    if isinstance(value, list):
        return [_subst(v, groups, mode) for v in value]
    return value


def _group_values(m: re.Match[str], collapsed: str, folded: str) -> dict[str, str]:
    """Named group values, sliced from the original-case text when casefolding kept the length."""
    source = collapsed if len(collapsed) == len(folded) else folded
    return {
        name: source[m.start(name) : m.end(name)]
        for name in m.re.groupindex
        if m.start(name) != -1
    }


def _parse_user_rules(raw: dict[str, Any], errors: list[str]) -> list[_UserRule]:
    rules_raw = raw.get("rule", [])
    if not isinstance(rules_raw, list):
        errors.append(t("fast.rule_error_structure"))
        return []
    out: list[_UserRule] = []
    for index, item in enumerate(rules_raw, start=1):
        if not isinstance(item, dict):
            errors.append(t("fast.rule_error_structure"))
            continue
        name = str(item.get("name") or f"#{index}")
        pattern = item.get("pattern")
        if not isinstance(pattern, str) or not pattern:
            errors.append(t("fast.rule_error_missing", name=name, field="pattern"))
            continue
        try:
            regex = re.compile(pattern, re.IGNORECASE)
        except re.error as exc:
            errors.append(t("fast.rule_error_regex", name=name, detail=str(exc)))
            continue
        acts = item.get("actions")
        if not isinstance(acts, list) or not acts:
            errors.append(t("fast.rule_error_missing", name=name, field="actions"))
            continue
        parsed: list[tuple[str, Any]] = []
        bad = False
        for act in acts:
            kind = act.get("kind") if isinstance(act, dict) else None
            if kind not in ACTION_KINDS:
                errors.append(t("fast.rule_error_kind", name=name, kind=str(kind)))
                bad = True
                break
            if act.get("value") in (None, "", {}):
                errors.append(t("fast.rule_error_missing", name=name, field="value"))
                bad = True
                break
            parsed.append((kind, act["value"]))
        if bad:
            continue
        reply = item.get("reply")
        out.append(
            _UserRule(
                name, regex, parsed, str(reply) if reply is not None else "",
                allow_multi=item.get("allow_multi") is True,
            )
        )
    return out


# ----------------------------------------------------------------------------------------------
# FastPath
# ----------------------------------------------------------------------------------------------


_MODES = {"url": "url", "powershell": "ps"}


class FastPath:
    """Rule matcher. `match()` is CPU-bound regex work and must be called from a worker thread,
    never the GUI thread (user regexes are precompiled and input is capped at MAX_USER_INPUT)."""

    def __init__(self, rules_path: Path) -> None:
        self.rules_path = Path(rules_path)
        self.errors: list[str] = []
        self._user_rules: list[_UserRule] = []
        self.reload()

    def reload(self) -> None:
        errors: list[str] = []
        rules: list[_UserRule] = []
        try:
            if self.rules_path.is_file():
                data = tomllib.loads(self.rules_path.read_text(encoding="utf-8"))
                rules = _parse_user_rules(data, errors)
        except (tomllib.TOMLDecodeError, UnicodeDecodeError, OSError) as exc:
            errors.append(t("fast.rule_error_toml", detail=str(exc)))
            rules = []
        self._user_rules = rules
        self.errors = errors

    def match(self, text: str) -> FastMatch | None:
        try:
            return self._match(text)
        except Exception:
            log.exception("fast path match failed")
            return None

    def _match(self, text: str) -> FastMatch | None:
        if not isinstance(text, str) or not text.strip():
            return None
        collapsed = _collapse(text)
        if len(collapsed) <= MAX_USER_INPUT:
            folded = collapsed.casefold()
            for rule in self._user_rules:
                m = rule.regex.fullmatch(folded)
                if m is None:
                    continue
                if not rule.allow_multi and _multi_intent(folded):
                    continue
                groups = _group_values(m, collapsed, folded)
                acts = [
                    Action(kind, _subst(value, groups, _MODES.get(kind, "raw")))  # type: ignore[arg-type]
                    for kind, value in rule.actions
                ]
                return FastMatch(rule.name, acts, _subst(rule.reply, groups) if rule.reply else rule.name)

        orig, folded = _prepare(text)
        if not folded or len(orig) != len(folded):
            return None
        for builtin in _BUILTIN_RULES:
            m = builtin.regex.fullmatch(folded)
            if m is None:
                continue
            built = builtin.build(m, orig)
            if built is None:
                continue
            acts, reply = built
            return FastMatch(builtin.name, acts, reply)
        return None


def ensure_user_rules_file() -> Path:
    """Copy the default rules file to the app dir when the user has none yet."""
    dest = paths.fast_path_rules_path()
    if dest.exists():
        return dest
    try:
        data = paths.resource_path(DEFAULT_RULES_RESOURCE).read_bytes()
    except OSError:
        log.warning("default fast path rules resource is missing")
        data = b""
    dest.write_bytes(data)
    return dest
