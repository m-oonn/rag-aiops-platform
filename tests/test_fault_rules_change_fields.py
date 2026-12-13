"""变更字段阶段 1：透传与解析。

覆盖：change_client 字段映射、灰度比例归一化、批次/步骤/依赖解析、
以及规则侧 c.change.* / x.canary.* 字段的生成。
"""

import json
from datetime import datetime, timedelta, timezone

from src.agent.aiops.fault_rules import build_snapshot


def _iso(minutes_ago: float = 30) -> str:
    moment = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
    return moment.isoformat().replace("+00:00", "Z")


def _change(**overrides):
    change = {
        "change_id": "chg-1",
        "service": "order-service",
        "change_type": "deploy",
        "created_at": _iso(30),
        "version": "v2.3.1",
        "release_batch_id": "rel-20261211-a",
        "release_step": 2,
        "depends_on": ["user-service", "inventory-service"],
        "rollout_strategy": "canary",
        "canary": {"plan_ratio": 0.1, "actual_ratio": 0.5, "stage": "50%"},
    }
    change.update(overrides)
    return change


def _snapshot(change):
    payload = json.dumps({"changes": [change]}, ensure_ascii=False)
    return build_snapshot(texts=[("ev-change", payload)])


def test_canary_fields_are_parsed_into_facts():
    snapshot = _snapshot(_change())
    assert snapshot.value("c.change.canary") is True
    assert snapshot.value("c.change.strategy") == "canary"
    assert snapshot.value("x.canary.plan_ratio") == 0.1
    assert snapshot.value("x.canary.actual_ratio") == 0.5
    assert snapshot.value("x.canary.ratio_match") is False
    assert snapshot.value("c.change.batch_id") == "rel-20261211-a"
    assert snapshot.value("c.change.release_step") == 2.0
    assert snapshot.value("c.deploy.depends_on") == ["user-service", "inventory-service"]


def test_ratio_tolerance_and_percent_strings():
    within = _snapshot(_change(canary={"plan_ratio": "10%", "actual_ratio": 12}))
    assert within.value("x.canary.plan_ratio") == 0.1
    assert within.value("x.canary.actual_ratio") == 0.12
    assert within.value("x.canary.ratio_match") is True

    beyond = _snapshot(_change(canary={"plan_ratio": 10, "actual_ratio": 50}))
    assert beyond.value("x.canary.plan_ratio") == 0.1
    assert beyond.value("x.canary.actual_ratio") == 0.5
    assert beyond.value("x.canary.ratio_match") is False


def test_non_canary_change_has_no_canary_facts():
    snapshot = _snapshot(_change(rollout_strategy="full", canary=None))
    assert snapshot.get("c.change.canary") is None
    assert snapshot.get("x.canary.plan_ratio") is None
    assert snapshot.value("c.change.strategy") == "full"


def test_change_client_maps_new_fields():
    from mcp_servers.change_client import ChangeClient

    client = object.__new__(ChangeClient)
    client.id_field = "change_id"
    client.ts_field = "@timestamp"
    client.service_field = "service"
    client.type_field = "change_type"
    client.operator_field = "operator"
    client.version_field = "version"
    client.desc_field = "description"
    client.status_field = "status"
    client.batch_field = "release_batch_id"
    client.step_field = "release_step"
    client.depends_on_field = "depends_on"
    client.canary_field = "canary"
    client.strategy_field = "rollout_strategy"

    result = client._to_change({
        "change_id": "chg-9", "service": "order-service", "change_type": "deploy",
        "@timestamp": "2026-12-11T10:00:00Z", "status": "succeeded",
        "release_batch_id": "batch-1", "release_step": "3",
        "depends_on": "user-service, inventory-service",
        "rollout_strategy": "canary",
        "canary": {"plan_ratio": "10%", "actual_ratio": 0.5, "stage": "50%"},
    })
    assert result["release_batch_id"] == "batch-1"
    assert result["release_step"] == 3
    assert result["depends_on"] == ["user-service", "inventory-service"]
    assert result["rollout_strategy"] == "canary"
    assert result["canary"]["plan_ratio"] == 0.1
    assert result["canary"]["actual_ratio"] == 0.5


def test_change_client_search_batch_changes_orders_by_step(monkeypatch):
    import mcp_servers.change_client as module

    client = object.__new__(module.ChangeClient)
    client.base_url = "http://es.local"
    client.timeout = 5
    client.index_pattern = "change-events-*"
    client.ts_field = "@timestamp"
    client.service_field = "service"
    client.id_field = "change_id"
    client.type_field = "change_type"
    client.operator_field = "operator"
    client.version_field = "version"
    client.desc_field = "description"
    client.status_field = "status"
    client.batch_field = "release_batch_id"
    client.step_field = "release_step"
    client.depends_on_field = "depends_on"
    client.canary_field = "canary"
    client.strategy_field = "rollout_strategy"

    class FakeResponse:
        status_code = 200

        @staticmethod
        def raise_for_status():
            return None

        @staticmethod
        def json():
            return {"took": 2, "hits": {"total": {"value": 2, "relation": "eq"}, "hits": [
                {"_id": "b2", "_source": {
                    "change_id": "chg-user", "service": "user-service",
                    "change_type": "deploy", "@timestamp": "2026-12-11T10:00:00Z",
                    "release_batch_id": "batch-1", "release_step": 3}},
                {"_id": "b1", "_source": {
                    "change_id": "chg-order", "service": "order-service",
                    "change_type": "deploy", "@timestamp": "2026-12-11T09:00:00Z",
                    "release_batch_id": "batch-1", "release_step": 1,
                    "depends_on": ["user-service"]}},
            ]}}

    monkeypatch.setattr(module.requests, "post", lambda *args, **kwargs: FakeResponse())
    result = client.search_batch_changes("batch-1")
    assert result["data_source"] == "elasticsearch"
    assert [item["service"] for item in result["changes"]] == ["order-service", "user-service"]
    assert [item["release_step"] for item in result["changes"]] == [1, 3]
    assert result["changes"][0]["depends_on"] == ["user-service"]


def test_batch_query_rejects_mismatched_records(monkeypatch):
    import mcp_servers.change_client as module

    client = object.__new__(module.ChangeClient)
    client.base_url = "http://es.local"
    client.timeout = 5
    client.index_pattern = "change-events-*"
    client.ts_field = "@timestamp"
    client.batch_field = "release_batch_id"

    class FakeResponse:
        status_code = 200

        @staticmethod
        def raise_for_status():
            return None

        @staticmethod
        def json():
            return {"hits": {"total": {"value": 1, "relation": "eq"}, "hits": [
                {"_id": "x", "_source": {"release_batch_id": "other-batch"}},
            ]}}

    monkeypatch.setattr(module.requests, "post", lambda *args, **kwargs: FakeResponse())
    result = client.search_batch_changes("batch-1")
    assert result["data_source"] == "unavailable"
    assert "batch" in result["error"].lower()

