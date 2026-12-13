"""告警风暴（OB05）：Alertmanager v2 / Prometheus 告警计数。"""

from datetime import datetime, timedelta, timezone

from src.agent.aiops.collectors import alerts
from src.agent.aiops.fault_rules import build_snapshot, diagnose, load_packs


def _iso(minutes_ago: float) -> str:
    moment = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
    return moment.isoformat().replace("+00:00", "Z")


def _enable(monkeypatch, **overrides):
    monkeypatch.setattr(alerts.settings, "ALERT_EVIDENCE_ENABLED", True)
    monkeypatch.setattr(alerts.settings, "ALERTMANAGER_URL", "http://am:9093")
    monkeypatch.setattr(alerts.settings, "PROMETHEUS_URL", "")
    monkeypatch.setattr(alerts.settings, "ALERT_WINDOW_MINUTES", 5)
    for key, value in overrides.items():
        monkeypatch.setattr(alerts.settings, key, value)


def _ids(values):
    snapshot = build_snapshot(metrics=values)
    return {finding.fault_type_id for finding in diagnose(snapshot, load_packs()).findings}


def test_alert_storm_hits_ob05(monkeypatch):
    _enable(monkeypatch)
    payload = [{"startsAt": _iso(1), "labels": {"alertname": f"A{i}"}} for i in range(60)]
    payload += [{"startsAt": _iso(30), "labels": {"alertname": "old"}}]
    monkeypatch.setattr(alerts, "_get_json", lambda *a, **k: payload)
    values, notes = alerts.collect_alerts()

    assert notes == []
    assert values["x.alert.count_5m"] == 60.0
    assert values["x.alert.active_count"] == 61.0
    assert "OB05" in _ids(values)


def test_few_recent_alerts_do_not_hit(monkeypatch):
    _enable(monkeypatch)
    payload = [{"startsAt": _iso(2)} for _ in range(10)]
    monkeypatch.setattr(alerts, "_get_json", lambda *a, **k: payload)
    values, _ = alerts.collect_alerts()
    assert values["x.alert.count_5m"] == 10.0
    assert "OB05" not in _ids(values)


def test_alertmanager_unavailable_degrades(monkeypatch):
    _enable(monkeypatch)

    def boom(*args, **kwargs):
        raise OSError("connection refused")

    monkeypatch.setattr(alerts, "_get_json", boom)
    values, notes = alerts.collect_alerts()
    assert values == {}
    assert notes and "Alertmanager" in notes[0]


def test_prometheus_fallback_counts_active_at(monkeypatch):
    _enable(monkeypatch, ALERTMANAGER_URL="", PROMETHEUS_URL="http://prom:9090")
    payload = {"data": {"alerts": [{"activeAt": _iso(1)} for _ in range(55)]}}
    monkeypatch.setattr(alerts, "_get_json", lambda *a, **k: payload)
    values, _ = alerts.collect_alerts()
    assert values["x.alert.count_5m"] == 55.0
    assert "OB05" in _ids(values)


def test_alert_fields_attributed_to_alerts_source(monkeypatch):
    _enable(monkeypatch)
    monkeypatch.setattr(alerts, "_get_json",
                        lambda *a, **k: [{"startsAt": _iso(1)}])
    values, _ = alerts.collect_alerts()
    snapshot = build_snapshot(metrics=values)
    assert snapshot.get("x.alert.count_5m").source == "alerts"
