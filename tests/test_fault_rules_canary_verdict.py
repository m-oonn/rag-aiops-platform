"""阶段 2：灰度比例判定的容差、沉淀窗口与 CH04 升级链路。"""

import json
from datetime import datetime, timedelta, timezone

import pytest

from src.agent.aiops.fault_rules import build_snapshot, diagnose, load_packs
from src.agent.aiops.fault_rules import thresholds
from src.agent.aiops.fault_rules.causes import confirm


def _iso(minutes_ago: float) -> str:
    moment = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
    return moment.isoformat().replace("+00:00", "Z")


def _change(minutes_ago: float = 30, plan=None, actual=None, **overrides) -> dict:
    change = {
        "change_id": "chg-canary",
        "service": "order-service",
        "change_type": "deploy",
        "created_at": _iso(minutes_ago),
        "release_batch_id": "batch-1",
        "release_step": 1,
        "rollout_strategy": "canary",
        "canary": {"plan_ratio": plan, "actual_ratio": actual, "stage": "canary"},
    }
    change.update(overrides)
    return change


def _snapshot(*texts: str):
    pairs = [(f"ev-{index}", text) for index, text in enumerate(texts)]
    return build_snapshot(texts=pairs)


def _payload(*changes) -> str:
    return json.dumps({"changes": list(changes)}, ensure_ascii=False)


def _patch_thresholds(monkeypatch, **updates):
    values = dict(thresholds.load_thresholds())
    values.update(updates)
    monkeypatch.setattr(thresholds, "load_thresholds", lambda: values)


def _ids(snapshot) -> list[str]:
    return [finding.fault_type_id for finding in diagnose(snapshot, load_packs()).findings]


def test_ratio_match_uses_configured_tolerance(monkeypatch):
    below = _snapshot(_payload(_change(plan=0.1, actual=0.25)))
    assert below.value("x.canary.settled") is True
    assert below.value("x.canary.ratio_delta") == pytest.approx(0.15)
    assert below.value("x.canary.ratio_match") is False

    _patch_thresholds(monkeypatch, canary_ratio_tolerance=0.2)
    relaxed = _snapshot(_payload(_change(plan=0.1, actual=0.25)))
    assert relaxed.value("x.canary.ratio_match") is True


def test_fresh_canary_is_not_settled_and_does_not_hit_ch04(monkeypatch):
    _patch_thresholds(monkeypatch, canary_settle_minutes=10)
    snapshot = _snapshot(_payload(_change(minutes_ago=1, plan=0.1, actual=0.9)))
    assert snapshot.value("x.canary.settled") is False
    assert snapshot.get("x.canary.ratio_match") is None
    assert "CH04" not in _ids(snapshot)


def test_settled_canary_beyond_tolerance_hits_ch04():
    snapshot = _snapshot(_payload(_change(minutes_ago=30, plan=0.1, actual=0.5)))
    assert snapshot.value("x.canary.settled") is True
    assert snapshot.value("x.canary.ratio_match") is False
    assert "CH04" in _ids(snapshot)


def test_settled_canary_within_tolerance_does_not_hit_ch04():
    snapshot = _snapshot(_payload(_change(minutes_ago=30, plan=0.1, actual=0.12)))
    assert snapshot.value("x.canary.ratio_match") is True
    assert "CH04" not in _ids(snapshot)


def test_latest_canary_change_wins_across_tool_returns():
    old = _change(minutes_ago=90, change_id="chg-old", plan=0.1, actual=0.1)
    new = _change(minutes_ago=20, change_id="chg-new", plan=0.1, actual=0.5)
    snapshot = _snapshot(_payload(old), _payload(new))
    assert snapshot.value("x.canary.actual_ratio") == 0.5
    assert snapshot.value("x.canary.ratio_match") is False
    assert "CH04" in _ids(snapshot)


def test_canary_mismatch_cause_is_confirmed_from_change_evidence():
    payload = _payload(_change(minutes_ago=30, plan=0.1, actual=0.5))
    snapshot = build_snapshot(texts=[("ev-change", payload)])
    localization = diagnose(snapshot, load_packs()).as_dict()
    confirmed = confirm(localization, {"ev-change": {"payload": payload}})
    assert [item.code for item in confirmed] == ["canary_ratio_mismatch"]
    assert "actual_ratio" in confirmed[0].witness_token
    assert confirmed[0].citations[0]["evidence_id"] == "ev-change"
