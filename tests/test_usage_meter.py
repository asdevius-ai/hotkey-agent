import json
from datetime import datetime, timedelta

import pytest

from hotkey_agent.config import UsageCfg
from hotkey_agent.stream_protocol import Usage
from hotkey_agent.usage_meter import UsageMeter, color_for_percent, tooltip_text

NOW = datetime(2026, 6, 10, 12, 0).astimezone()


def meter(tmp_path, b5=5.0, bw=50.0):
    return UsageMeter(tmp_path / "usage.json", UsageCfg(budget_usd_5h=b5, budget_usd_week=bw))


def epoch(dt):
    return int(dt.timestamp())


def test_subscription_fraction(tmp_path):
    m = meter(tmp_path)
    m.on_rate_limit(
        {"status": "allowed", "utilization": 0.426, "rateLimitType": "five_hour",
         "resetsAt": epoch(NOW + timedelta(hours=2))},
        ts=NOW,
    )
    s = m.snapshot(NOW)
    assert s.source == "subscription" and s.percent == 43
    assert s.period == "5 год" and s.resets_at is not None
    assert s.windows[0]["name"] == "five_hour"


def test_unified_windows_max(tmp_path):
    m = meter(tmp_path)
    m.on_rate_limit(
        {"status": "allowed", "unifiedWindows": {
            "five_hour": {"utilization": 0.2, "resetsAt": epoch(NOW + timedelta(hours=1))},
            "seven_day": {"utilization": 0.8, "resetsAt": epoch(NOW + timedelta(days=2))}}},
        ts=NOW,
    )
    s = m.snapshot(NOW)
    assert s.percent == 80 and s.period == "7 днів" and len(s.windows) == 2


def test_stale_by_resets_at_falls_back(tmp_path):
    m = meter(tmp_path)
    m.on_rate_limit(
        {"status": "allowed", "utilization": 0.9, "resetsAt": epoch(NOW + timedelta(hours=1))}, ts=NOW
    )
    assert m.snapshot(NOW + timedelta(hours=2)).source == "own"


def test_stale_without_resets_at(tmp_path):
    m = meter(tmp_path)
    m.on_rate_limit({"status": "allowed", "utilization": 0.5}, ts=NOW)
    assert m.snapshot(NOW + timedelta(hours=5)).source == "subscription"
    assert m.snapshot(NOW + timedelta(hours=7)).source == "own"


def test_status_only_warning(tmp_path):
    m = meter(tmp_path)
    m.record_result(1.0, Usage(), ts=NOW)
    m.on_rate_limit({"status": "allowed_warning"}, ts=NOW)
    s = m.snapshot(NOW)
    assert s.source == "own" and s.status == "allowed_warning"
    assert "близько до ліміту" in s.detail and "не реальний ліміт" in s.detail


def test_rejected(tmp_path):
    m = meter(tmp_path)
    m.on_rate_limit({"status": "rejected", "resetsAt": epoch(NOW + timedelta(hours=1))}, ts=NOW)
    s = m.snapshot(NOW)
    assert s.source == "subscription" and s.percent == 100
    assert "вичерпано" in s.detail and s.status == "rejected"


def test_own_both_budgets(tmp_path):
    m = meter(tmp_path, 5.0, 50.0)
    m.record_result(1.0, Usage(input_tokens=10, output_tokens=5), ts=NOW - timedelta(hours=6))
    m.record_result(1.25, None, ts=NOW - timedelta(hours=1))
    m.record_result(None, Usage(input_tokens=3), ts=NOW)
    s = m.snapshot(NOW)
    # 5h: 1.25/5 = 25%; week: 2.25/50 = 4.5%
    assert s.source == "own" and s.percent == 25.0
    assert s.used_text == "$1.25 з $5.00 (5 год)"
    m2 = meter(tmp_path / "x", 100.0, 5.0)
    m2.record_result(2.5, Usage(), ts=NOW)
    s2 = m2.snapshot(NOW)
    assert s2.percent == 50.0 and "7 днів" in s2.used_text


def test_budget_zero(tmp_path):
    m = meter(tmp_path, 0, 10.0)
    m.record_result(1.0, Usage(), ts=NOW)
    assert m.snapshot(NOW).percent == 10.0
    m0 = meter(tmp_path / "z", 0, 0)
    m0.record_result(1.0, Usage(), ts=NOW)
    assert m0.snapshot(NOW).percent is None


def test_persistence_roundtrip(tmp_path):
    m = meter(tmp_path)
    m.record_result(2.0, Usage(input_tokens=1, output_tokens=2), ts=NOW)
    m.on_rate_limit(
        {"status": "allowed", "utilization": 0.3, "resetsAt": epoch(NOW + timedelta(hours=1))}, ts=NOW
    )
    assert meter(tmp_path).snapshot(NOW).percent == 30
    data = json.loads((tmp_path / "usage.json").read_text(encoding="utf-8"))
    assert data["stats"][0]["output_tokens"] == 2
    assert not (tmp_path / "usage.json.tmp").exists()


def test_prune_old(tmp_path):
    m = meter(tmp_path)
    m.record_result(1.0, Usage(), ts=NOW - timedelta(days=9))
    m.record_result(1.0, Usage(), ts=NOW)
    data = json.loads((tmp_path / "usage.json").read_text(encoding="utf-8"))
    assert len(data["stats"]) == 1


def test_corrupt_json(tmp_path):
    (tmp_path / "usage.json").write_text("{not json", encoding="utf-8")
    assert meter(tmp_path).snapshot(NOW).percent == 0.0


def test_color_boundaries():
    assert color_for_percent(None) == (128, 128, 128)
    assert color_for_percent(0) == (46, 160, 67)
    assert color_for_percent(60) == (230, 180, 34)
    assert color_for_percent(90) == color_for_percent(150) == (218, 54, 51)
    assert color_for_percent(30) == (138, 170, 50)
    assert color_for_percent(-5) == color_for_percent(0)


def test_tooltip_honest_label(tmp_path):
    m = meter(tmp_path)
    m.record_result(1.0, Usage(), ts=NOW)
    txt = tooltip_text(m.snapshot(NOW))
    assert "не реальний ліміт підписки" in txt and "12:00" in txt
    m.on_rate_limit(
        {"status": "allowed", "utilization": 0.5, "resetsAt": epoch(NOW + timedelta(hours=1))}, ts=NOW
    )
    txt2 = tooltip_text(m.snapshot(NOW))
    assert "не реальний" not in txt2 and "50%" in txt2 and "13:00" in txt2


@pytest.mark.parametrize("p", [0, 10, 59.9, 60, 75, 89.9])
def test_color_valid(p):
    assert all(0 <= c <= 255 for c in color_for_percent(p))


def test_merge_per_rate_limit_type(tmp_path):
    m = meter(tmp_path)
    m.on_rate_limit(
        {"status": "allowed", "utilization": 0.7, "rateLimitType": "seven_day",
         "resetsAt": epoch(NOW + timedelta(days=2))},
        ts=NOW,
    )
    m.on_rate_limit(
        {"status": "allowed", "utilization": 0.2, "rateLimitType": "five_hour",
         "resetsAt": epoch(NOW + timedelta(hours=2))},
        ts=NOW + timedelta(minutes=1),
    )
    s = m.snapshot(NOW + timedelta(minutes=2))
    assert s.percent == 70 and s.period == "7 днів"
    assert {w["name"] for w in s.windows} == {"seven_day", "five_hour"}
    # the latest event of a type replaces the older one
    m.on_rate_limit(
        {"status": "allowed", "utilization": 0.9, "rateLimitType": "five_hour",
         "resetsAt": epoch(NOW + timedelta(hours=2))},
        ts=NOW + timedelta(minutes=3),
    )
    assert m.snapshot(NOW + timedelta(minutes=4)).percent == 90
    # a stale type is dropped, the other one survives
    s = m.snapshot(NOW + timedelta(hours=3))
    assert s.percent == 70 and [w["name"] for w in s.windows] == ["seven_day"]
    # persisted per type
    assert meter(tmp_path).snapshot(NOW + timedelta(hours=3)).percent == 70


def test_expired_type_dropped_on_new_event(tmp_path):
    m = meter(tmp_path)
    m.on_rate_limit(
        {"status": "allowed", "utilization": 0.9, "rateLimitType": "five_hour",
         "resetsAt": epoch(NOW + timedelta(hours=1))}, ts=NOW)
    later = NOW + timedelta(hours=3)
    m.on_rate_limit(
        {"status": "allowed", "utilization": 0.1, "rateLimitType": "seven_day",
         "resetsAt": epoch(later + timedelta(days=1))}, ts=later)
    assert list(m._rates) == ["seven_day"]


def test_legacy_single_rate_file_loads(tmp_path):
    (tmp_path / "usage.json").write_text(
        json.dumps({"stats": [], "rate": {"info": {"status": "allowed", "utilization": 0.4,
                    "resetsAt": epoch(NOW + timedelta(hours=1))}, "ts": NOW.isoformat()}}),
        encoding="utf-8")
    assert meter(tmp_path).snapshot(NOW).percent == 40


def test_concurrent_saves_are_safe(tmp_path):
    import threading

    m = meter(tmp_path)
    errors = []

    def work(i):
        try:
            for _ in range(20):
                m.record_result(0.01, Usage(), ts=NOW)
                m.on_rate_limit({"status": "allowed", "utilization": 0.1, "rateLimitType": f"t{i}",
                                 "resetsAt": epoch(NOW + timedelta(hours=1))}, ts=NOW)
                m.snapshot(NOW)
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(i,)) for i in range(4)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert not errors
    assert not list(tmp_path.glob("*.tmp"))
    assert len(json.loads((tmp_path / "usage.json").read_text(encoding="utf-8"))["stats"]) == 80
