"""阶段 3 端到端：ES 批次记录 → search_batch_changes → 发布顺序判定 → 报告小节。

需要本机 Elasticsearch；用 `pytest -m integration` 运行。
"""

import json
import time
import urllib.error
import urllib.request

import pytest

from src.agent.aiops.fault_rules import build_snapshot, diagnose, load_packs
from src.agent.aiops.reporting import _fault_localization_lines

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
def test_batch_order_violation_reaches_report_section():
    try:
        _es("GET", "/")
    except (urllib.error.URLError, OSError) as exc:
        pytest.skip(f"Elasticsearch 不可达: {exc}")

    _es("DELETE", f"/{INDEX}", ignore_status=(404,))
    _es("PUT", f"/{INDEX}", {"mappings": {"properties": {
        "@timestamp": {"type": "date"},
        "service": {"type": "keyword"},
        "change_type": {"type": "keyword"},
        "release_batch_id": {"type": "keyword"},
    }}})
    now = time.time()
    docs = [
        {"change_id": "chg-order", "service": "order-service", "change_type": "deploy",
         "@timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 1800)),
         "status": "succeeded", "release_batch_id": "batch-z", "release_step": 1,
         "depends_on": ["user-service"], "rollout_strategy": "full"},
        {"change_id": "chg-user", "service": "user-service", "change_type": "deploy",
         "@timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 600)),
         "status": "succeeded", "release_batch_id": "batch-z", "release_step": 3,
         "rollout_strategy": "full"},
    ]
    for doc in docs:
        _es("POST", f"/{INDEX}/_doc", doc)
    _es("POST", f"/{INDEX}/_refresh")

    try:
        from mcp_servers.change_server import search_batch_changes

        result = search_batch_changes.fn("batch-z")
        assert result["data_source"] == "elasticsearch"
        assert [item["service"] for item in result["changes"]] == ["order-service", "user-service"]

        log = "Application failed to start: dependency user-service not ready"
        snapshot = build_snapshot(texts=[
            ("ev-batch", json.dumps(result, ensure_ascii=False)),
            ("ev-log", log),
        ])
        assert snapshot.value("c.deploy.order_checked") is True
        assert snapshot.value("c.deploy.order_violated") is True
        assert "order-service" in snapshot.value("c.deploy.order_detail")

        payload = diagnose(snapshot, load_packs()).as_dict()
        assert "CH11" in [finding["fault_type_id"] for finding in payload["findings"]]
        lines = _fault_localization_lines(payload)
        assert any("CH11" in line and "发布顺序错误" in line for line in lines)
    finally:
        _es("DELETE", f"/{INDEX}", ignore_status=(404,))
