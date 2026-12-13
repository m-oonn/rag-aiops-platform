"""变更字段阶段 1 的端到端验证：ES → change MCP → 规则字段。

需要本机 Elasticsearch；用 `pytest -m integration` 运行。
"""

import json
import time
import urllib.error
import urllib.request

import pytest

from src.agent.aiops.fault_rules import build_snapshot

ES_URL = "http://127.0.0.1:9200"
INDEX = "change-events-2026.12.11"


def _es(method: str, path: str, body=None, ignore_status: tuple = ()):
    request = urllib.request.Request(
        f"{ES_URL}{path}", method=method,
        data=None if body is None else json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code in ignore_status:
            return {}
        raise


@pytest.mark.integration
def test_canary_and_batch_fields_flow_through_change_service():
    try:
        _es("GET", "/")
    except (urllib.error.URLError, OSError) as exc:
        pytest.skip(f"Elasticsearch 不可达: {exc}")

    _es("DELETE", f"/{INDEX}", ignore_status=(404,))
    _es("PUT", f"/{INDEX}", {"mappings": {"properties": {
        "@timestamp": {"type": "date"},
        "service": {"type": "keyword"},
        "change_type": {"type": "keyword"},
    }}})
    now = time.time()
    docs = [
        {"change_id": "chg-canary", "service": "order-service", "change_type": "deploy",
         "@timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 1800)),
         "status": "succeeded", "version": "v2.3.1",
         "release_batch_id": "batch-a", "release_step": 2,
         "depends_on": ["user-service"], "rollout_strategy": "canary",
         "canary": {"plan_ratio": 0.1, "actual_ratio": 0.5, "stage": "50%"}},
        {"change_id": "chg-full", "service": "order-service", "change_type": "deploy",
         "@timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 3600)),
         "status": "succeeded", "version": "v2.3.0", "rollout_strategy": "full"},
        # 刚发布的灰度：未到沉淀窗口，不应给出比例结论
        {"change_id": "chg-fresh", "service": "payment-service", "change_type": "deploy",
         "@timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 30)),
         "status": "succeeded", "version": "v1.1.0",
         "release_batch_id": "batch-b", "release_step": 1,
         "rollout_strategy": "canary",
         "canary": {"plan_ratio": 0.1, "actual_ratio": 0.9, "stage": "10%"}},
    ]
    for doc in docs:
        _es("POST", f"/{INDEX}/_doc", doc)
    _es("POST", f"/{INDEX}/_refresh")

    try:
        from mcp_servers.change_server import search_changes

        end = int(now * 1000)
        result = search_changes.fn("order-service", end - 6 * 3600 * 1000, end, limit=20)
        assert result["data_source"] == "elasticsearch"
        assert result["total"] >= 1

        snapshot = build_snapshot(texts=[("ev-change", json.dumps(result, ensure_ascii=False))])
        assert snapshot.value("c.change.canary") is True
        assert snapshot.value("x.canary.plan_ratio") == 0.1
        assert snapshot.value("x.canary.actual_ratio") == 0.5
        assert snapshot.value("x.canary.settled") is True
        assert snapshot.value("x.canary.ratio_delta") == pytest.approx(0.4)
        assert snapshot.value("x.canary.ratio_match") is False
        assert snapshot.value("c.change.batch_id") == "batch-a"
        assert snapshot.value("c.change.release_step") == 2.0
        assert snapshot.value("c.deploy.depends_on") == ["user-service"]

        fresh = search_changes.fn("payment-service", end - 6 * 3600 * 1000, end, limit=20)
        fresh_snapshot = build_snapshot(
            texts=[("ev-fresh", json.dumps(fresh, ensure_ascii=False))])
        assert fresh_snapshot.value("x.canary.settled") is False
        assert fresh_snapshot.get("x.canary.ratio_match") is None
    finally:
        _es("DELETE", f"/{INDEX}", ignore_status=(404,))
