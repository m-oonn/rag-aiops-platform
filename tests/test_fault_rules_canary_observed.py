"""阶段 4（条件项）：实测流量比例优先于平台自报值；无数据源保持 unknown。"""

import json
from datetime import datetime, timedelta, timezone

import pytest

from src.agent.aiops.fault_rules import build_snapshot


def _iso(minutes_ago: float) -> str:
    moment = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
    return moment.isoformat().replace("+00:00", "Z")


def _change(plan=0.1, actual=0.5) -> dict:
    return {
        "change_id": "chg-canary", "service": "order-service", "change_type": "deploy",
        "created_at": _iso(30), "rollout_strategy": "canary",
        "canary": {"plan_ratio": plan, "actual_ratio": actual},
    }


def _snapshot(metrics=None):
    payload = json.dumps({"changes": [_change()]}, ensure_ascii=False)
    return build_snapshot(texts=[("ev-change", payload)], metrics=metrics or {})


def test_observed_ratio_overrides_platform_value():
    snapshot = _snapshot({"x.canary.observed_ratio": 0.2,
                          "x.canary.observed_source": "prometheus"})
    assert snapshot.value("x.canary.actual_ratio") == 0.2
    assert snapshot.value("x.canary.platform_ratio") == 0.5
    assert snapshot.value("x.canary.ratio_delta") == pytest.approx(0.1)
    assert snapshot.value("x.canary.ratio_match") is True


def test_without_observation_platform_value_is_kept():
    snapshot = _snapshot()
    assert snapshot.value("x.canary.actual_ratio") == 0.5
    assert snapshot.get("x.canary.platform_ratio") is None
    assert snapshot.value("x.canary.ratio_match") is False


def test_collector_is_disabled_without_config():
    from src.agent.aiops.collectors import canary

    values, notes = canary.collect_canary_traffic("order-service")
    assert values == {}
    assert notes == []


def test_collector_substitutes_service_and_normalizes_percent(monkeypatch):
    from src.agent.aiops.collectors import canary

    monkeypatch.setattr(canary.settings, "CANARY_TRAFFIC_ENABLED", True)
    monkeypatch.setattr(canary.settings, "CANARY_TRAFFIC_METRIC",
                        'sum(rate(requests_total{{service="{service}",version="new"}}[5m]))')
    seen = {}

    def fake_query(base_url, expression, *, timeout=5.0):
        seen["expression"] = expression
        return 35.0

    monkeypatch.setattr(canary, "query_scalar", fake_query)
    values, notes = canary.collect_canary_traffic("order-service")
    assert values["x.canary.observed_ratio"] == 0.35
    assert 'service="order-service"' in seen["expression"]
    assert notes == []
