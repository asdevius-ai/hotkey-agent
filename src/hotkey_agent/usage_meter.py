"""Limit meter: real rate-limit data from claude if present, otherwise own cost statistics.

Persists to ``usage.json`` atomically. Own stats are NOT the real subscription limit and are always
labelled so (ARCHITECTURE section 13).

Rate-limit events are merged per ``rateLimitType`` (the latest event of each type is kept, stale types
are dropped), so the reported percent is the maximum over all live windows. All state changes and the
file write are serialised by a lock (the meter is fed from worker threads and read from the GUI).
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from hotkey_agent import paths
from hotkey_agent.config import UsageCfg
from hotkey_agent.i18n import t

log = logging.getLogger("hotkey_agent.usage_meter")

RETENTION = timedelta(days=8)
WINDOW_5H = timedelta(hours=5)
WINDOW_WEEK = timedelta(days=7)
STALE_NO_RESET = timedelta(hours=6)

# window key -> i18n key
_PERIODS: dict[str, str] = {
    "five_hour": "usage.period.five_hour",
    "seven_day": "usage.period.seven_day",
    "seven_day_opus": "usage.period.seven_day_opus",
    "seven_day_sonnet": "usage.period.seven_day_sonnet",
    "seven_day_overage_included": "usage.period.seven_day",
    "overage": "usage.period.overage",
}

_DEFAULT_TYPE = "_"  # events without a rateLimitType
_STATUS_RANK = {"rejected": 2, "allowed_warning": 1}

_GRAY = (128, 128, 128)
_GREEN = (46, 160, 67)
_YELLOW = (230, 180, 34)
_RED = (218, 54, 51)


@dataclass
class UsageSnapshot:
    percent: float | None
    used_text: str
    period: str
    source: Literal["subscription", "own"]
    updated_at: str | None
    detail: str
    windows: list[dict] = field(default_factory=list)  # {name, percent, resets_at}
    status: str | None = None
    resets_at: str | None = None


def _period_name(name: str) -> str:
    key = _PERIODS.get(name)
    return t(key) if key else name


def _now() -> datetime:
    return datetime.now().astimezone()


def _aware(dt: datetime) -> datetime:
    return dt.astimezone() if dt.tzinfo is None else dt


def _parse(s: Any) -> datetime | None:
    if not isinstance(s, str):
        return None
    try:
        return _aware(datetime.fromisoformat(s))
    except ValueError:
        return None


def _num(v: Any) -> float | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return float(v)


def _epoch_iso(v: Any) -> str | None:
    n = _num(v)
    if n is None:
        return None
    try:
        return datetime.fromtimestamp(n).astimezone().isoformat(timespec="seconds")
    except (OverflowError, OSError, ValueError):
        return None


def color_for_percent(p: float | None) -> tuple[int, int, int]:
    """Gray for unknown; green (0) -> yellow (60) -> red (90 and above)."""
    if p is None:
        return _GRAY
    p = max(0.0, float(p))
    if p <= 60:
        a, b, f = _GREEN, _YELLOW, p / 60
    elif p < 90:
        a, b, f = _YELLOW, _RED, (p - 60) / 30
    else:
        return _RED
    return (
        round(a[0] + (b[0] - a[0]) * f),
        round(a[1] + (b[1] - a[1]) * f),
        round(a[2] + (b[2] - a[2]) * f),
    )


def _money(v: float) -> str:
    return f"${v:.2f}"


class UsageMeter:
    def __init__(self, path: Path | None = None, cfg: UsageCfg | None = None) -> None:
        self._path = Path(path) if path is not None else paths.usage_path()
        self._cfg = cfg if cfg is not None else UsageCfg()
        self._lock = threading.RLock()
        self._stats: list[dict] = []
        # rateLimitType -> {"info": dict, "ts": iso}; the latest event of each type
        self._rates: dict[str, dict] = {}
        self._load()

    # ---- persistence ----
    def _load(self) -> None:
        try:
            raw = self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        except OSError:
            log.warning("usage: cannot read %s", self._path.name)
            return
        try:
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError("not an object")
            stats = []
            for e in data.get("stats", []):
                if isinstance(e, dict) and _parse(e.get("ts")) is not None:
                    stats.append(
                        {
                            "ts": e["ts"],
                            "cost_usd": _num(e.get("cost_usd")),
                            "input_tokens": int(_num(e.get("input_tokens")) or 0),
                            "output_tokens": int(_num(e.get("output_tokens")) or 0),
                        }
                    )
            rates: dict[str, dict] = {}
            legacy = data.get("rate")  # older single-event format
            if isinstance(legacy, dict):
                self._add_rate_entry(rates, legacy)
            stored = data.get("rates")
            if isinstance(stored, dict):
                for entry in stored.values():
                    if isinstance(entry, dict):
                        self._add_rate_entry(rates, entry)
            self._stats = stats
            self._rates = rates
        except (ValueError, TypeError):
            log.warning("usage: corrupt %s, starting fresh", self._path.name)
            self._stats = []
            self._rates = {}

    @staticmethod
    def _type_of(info: dict) -> str:
        rtype = info.get("rateLimitType")
        return rtype if isinstance(rtype, str) and rtype else _DEFAULT_TYPE

    def _add_rate_entry(self, rates: dict[str, dict], entry: dict) -> None:
        info, ts = entry.get("info"), entry.get("ts")
        if not isinstance(info, dict) or _parse(ts) is None:
            return
        key = self._type_of(info)
        old = rates.get(key)
        if old is None or _parse(ts) >= _parse(old["ts"]):  # type: ignore[operator]
            rates[key] = {"info": info, "ts": ts}

    def _save(self) -> None:
        tmp = self._path.with_name(f"{self._path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(
                json.dumps({"stats": self._stats, "rates": self._rates}, ensure_ascii=False),
                encoding="utf-8",
            )
            os.replace(tmp, self._path)
        except OSError:
            log.warning("usage: cannot write %s", self._path.name)
            with contextlib.suppress(OSError):
                tmp.unlink()

    def _prune(self, now: datetime) -> None:
        cutoff = now - RETENTION
        self._stats = [e for e in self._stats if (_parse(e["ts"]) or now) >= cutoff]

    # ---- recording ----
    def record_result(self, cost_usd: float | None, usage: Any, ts: datetime | None = None) -> None:
        when = _aware(ts) if ts else _now()
        with self._lock:
            self._stats.append(
                {
                    "ts": when.isoformat(timespec="seconds"),
                    "cost_usd": _num(cost_usd),
                    "input_tokens": int(getattr(usage, "input_tokens", 0) or 0),
                    "output_tokens": int(getattr(usage, "output_tokens", 0) or 0),
                }
            )
            self._prune(when)
            self._save()

    def on_rate_limit(self, info: dict, ts: datetime | None = None) -> None:
        if not isinstance(info, dict):
            return
        when = _aware(ts) if ts else _now()
        with self._lock:
            self._rates[self._type_of(info)] = {
                "info": info,
                "ts": when.isoformat(timespec="seconds"),
            }
            # drop types whose window has already passed (no reset info: handled by staleness)
            for key in [k for k, e in self._rates.items() if self._expired(e, when)]:
                del self._rates[key]
            self._save()

    @staticmethod
    def _expired(entry: dict, now: datetime) -> bool:
        info = entry["info"]
        got = _parse(entry["ts"]) or now
        resets = [_num(info.get("resetsAt"))]
        uw = info.get("unifiedWindows")
        if isinstance(uw, dict):
            resets += [_num(w.get("resetsAt")) for w in uw.values() if isinstance(w, dict)]
        known = [r for r in resets if r is not None]
        if known:
            return max(known) <= now.timestamp()
        return now - got > STALE_NO_RESET

    # ---- snapshot ----
    @staticmethod
    def _entry_view(entry: dict, now: datetime) -> tuple[list[dict], str | None]:
        """Fresh windows with utilization and the (fresh) status of one stored event."""
        info = entry["info"]
        got = _parse(entry["ts"]) or now
        status = info.get("status") if isinstance(info.get("status"), str) else None
        raw: dict[str, tuple[float, Any]] = {}
        uw = info.get("unifiedWindows")
        if isinstance(uw, dict):
            for name, w in uw.items():
                if isinstance(w, dict) and _num(w.get("utilization")) is not None:
                    raw[str(name)] = (_num(w["utilization"]) or 0.0, w.get("resetsAt"))
        top = _num(info.get("utilization"))
        if top is not None:
            name = str(info.get("rateLimitType") or "five_hour")
            raw.setdefault(name, (top, info.get("resetsAt")))
        windows: list[dict] = []
        for name, (util, resets) in raw.items():
            reset_n = _num(resets)
            if reset_n is not None:
                if reset_n <= now.timestamp():
                    continue  # window already passed
            elif now - got > STALE_NO_RESET:
                continue
            windows.append({"name": name, "percent": round(util * 100), "resets_at": _epoch_iso(resets)})
        top_reset = _num(info.get("resetsAt"))
        status_fresh = top_reset > now.timestamp() if top_reset is not None else now - got <= STALE_NO_RESET
        return windows, (status if status_fresh else None)

    def _rate_windows(self, now: datetime) -> tuple[list[dict], str | None, str | None, dict | None]:
        """Merged fresh windows (max percent per name), worst fresh status, newest ts, rejected info."""
        merged: dict[str, dict] = {}
        worst: str | None = None
        rejected_info: dict | None = None
        newest: str | None = None
        for entry in sorted(self._rates.values(), key=lambda e: _parse(e["ts"]) or now):
            windows, status = self._entry_view(entry, now)
            for w in windows:
                merged[w["name"]] = w  # entries are ordered by time: the latest wins per window
            if status and _STATUS_RANK.get(status, 0) >= _STATUS_RANK.get(worst or "", 0):
                worst = status
                if status == "rejected":
                    rejected_info = entry["info"]
            if windows or status:
                newest = entry["ts"]
        return list(merged.values()), worst, newest, rejected_info

    def _own(self, now: datetime) -> tuple[float | None, str, str]:
        """(percent, used_text, period) from own statistics."""

        def cost_since(delta: timedelta) -> float:
            lo = now - delta
            return sum(
                e["cost_usd"] or 0.0
                for e in self._stats
                if e["cost_usd"] is not None and (_parse(e["ts"]) or now) >= lo
            )

        cands: list[tuple[float, float, float, str]] = []  # percent, cost, budget, period
        for delta, budget, key in (
            (WINDOW_5H, self._cfg.budget_usd_5h, "five_hour"),
            (WINDOW_WEEK, self._cfg.budget_usd_week, "seven_day"),
        ):
            if budget and budget > 0:
                c = cost_since(delta)
                cands.append((c / budget * 100, c, budget, _period_name(key)))
        if not cands:
            period = _period_name("five_hour")
            return None, f"{_money(cost_since(WINDOW_5H))} ({period})", period
        pct, cost, budget, period = max(cands, key=lambda x: x[0])
        text = t("usage.used_own", cost=_money(cost), budget=_money(budget), period=period)
        return round(pct, 1), text, period

    def snapshot(self, now: datetime | None = None) -> UsageSnapshot:
        now = _aware(now) if now else _now()
        with self._lock:
            return self._snapshot(now)

    def _snapshot(self, now: datetime) -> UsageSnapshot:
        windows, status, rate_ts, rejected_info = self._rate_windows(now)

        if windows:
            best = max(windows, key=lambda w: w["percent"])
            return UsageSnapshot(
                percent=float(best["percent"]),
                used_text=f"{best['percent']}%",
                period=_period_name(best["name"]),
                source="subscription",
                updated_at=rate_ts,
                detail=self._status_detail(status) or t("tray.tooltip.source_subscription"),
                windows=windows,
                status=status,
                resets_at=best["resets_at"],
            )
        if status == "rejected":
            info = rejected_info or {}
            return UsageSnapshot(
                percent=100.0,
                used_text="100%",
                period=_period_name(str(info.get("rateLimitType") or "five_hour")),
                source="subscription",
                updated_at=rate_ts,
                detail=self._status_detail(status),
                windows=[],
                status=status,
                resets_at=_epoch_iso(info.get("resetsAt")),
            )

        pct, used_text, period = self._own(now)
        last = max((e["ts"] for e in self._stats), default=None)
        detail = t("tray.tooltip.source_own")
        extra = self._status_detail(status)
        if extra:
            detail = f"{extra}; {detail}"
        return UsageSnapshot(
            percent=pct,
            used_text=used_text,
            period=period,
            source="own",
            updated_at=last,
            detail=detail,
            windows=[],
            status=status,
        )

    @staticmethod
    def _status_detail(status: str | None) -> str:
        if status == "allowed_warning":
            return t("usage.detail.warning")
        if status == "rejected":
            return t("usage.detail.rejected")
        return ""


def _hhmm(iso: str | None) -> str | None:
    dt = _parse(iso)
    return dt.strftime("%H:%M") if dt else None


def tooltip_text(snap: UsageSnapshot) -> str:
    lines = [t("tray.tooltip.title")]
    lines.append(t("tray.tooltip.used", used=snap.used_text))
    if snap.percent is None:
        lines.append(t("tray.tooltip.unknown"))
    else:
        lines.append(t("tray.tooltip.percent", percent=f"{snap.percent:g}"))
    if snap.period:
        lines.append(t("tray.tooltip.period", period=snap.period))
    if snap.source == "own":
        lines.append(snap.detail)
    else:
        lines.append(t("tray.tooltip.source_subscription"))
        if snap.detail and snap.detail != lines[-1]:
            lines.append(snap.detail)
    updated = _hhmm(snap.updated_at)
    if updated:
        lines.append(t("tray.tooltip.updated", time=updated))
    resets = _hhmm(snap.resets_at)
    if resets:
        lines.append(t("tray.tooltip.resets", time=resets))
    return "\n".join(lines)
