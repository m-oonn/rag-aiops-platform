"""日志类规则验证。

两层：
- 离线：把一段日志文本当证据，断言对应故障类型被定位（不依赖外部服务）；
- 集成：向本机 Elasticsearch 灌合成日志，走真实的 search_log → 规则求值链路，
  用 `pytest -m integration` 单独运行。
"""

import json
import time
import urllib.error
import urllib.request

import pytest

from src.agent.aiops.fault_rules.integration import fault_localization


def localize(text: str):
    state = {"raw_evidence": [("search_log", text)]}
    return fault_localization(state, {}, collect=False)


@pytest.mark.parametrize("text, expected", [
    ("java.lang.OutOfMemoryError: Java heap space", "O02"),
    ("Unhandled exception: NullPointerException at OrderService.java:42", "A02"),
    ("com.fasterxml.jackson.core.JsonParseException: Unexpected character", "A13"),
    ("java.lang.NoSuchMethodError: com.foo.Bar.baz()V", "A26"),
    ("java.net.SocketException: Connection reset by peer", "N09"),
    ("Deadlock found when trying to get lock; try restarting transaction", "M03"),
    ("License expired: the product will stop serving requests", "A27"),
    ("Found one Java-level deadlock:", "A05"),
    ("2026-12-11 10:00:01 INFO request completed status=200 in 12ms", None),
    # 已脱敏的占位值不是泄露，不能误报 SEC12
    ("proxySettings{username=null, password=[REDACTED]}", None),
    ("db config: password=abc12345xyz", "SEC12"),
])
def test_log_rules_offline(text, expected):
    result = localize(text)
    ids = [finding["fault_type_id"] for finding in result["findings"]]
    if expected is None:
        assert ids == []
        assert result["unknown_count"] > 0
    else:
        assert expected in ids
        finding = next(item for item in result["findings"] if item["fault_type_id"] == expected)
        assert finding["level"] == "D"


def test_change_facts_drive_rollback_incompatibility_rule():
    import datetime

    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    change = json.dumps({"changes": [{"change_type": "rollback", "created_at": now}]})
    log = "Application failed: incompatible schema version"
    result = localize("\n".join([change, log]))
    ids = [finding["fault_type_id"] for finding in result["findings"]]
    assert "CH06" in ids


ES_URL = "http://127.0.0.1:9200"
INDEX = "faultlab-app-logs-2026.12.11"
MESSAGES = [
    "java.lang.OutOfMemoryError: Java heap space",
    "Unhandled exception: NullPointerException at OrderService.java:42",
    "com.fasterxml.jackson.core.JsonParseException: Unexpected character",
    "java.lang.NoSuchMethodError: com.foo.Bar.baz()V",
    "java.net.SocketException: Connection reset by peer",
    "Deadlock found when trying to get lock; try restarting transaction",
]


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
def test_log_rules_end_to_end_through_elasticsearch():
    try:
        _es("GET", "/")
    except (urllib.error.URLError, OSError) as exc:
        pytest.skip(f"Elasticsearch 不可达: {exc}")

    _es("DELETE", f"/{INDEX}", ignore_status=(404,))
    _es("PUT", f"/{INDEX}", {"mappings": {"properties": {
        "@timestamp": {"type": "date"},
        "level": {"type": "keyword"},
        "message": {"type": "text"},
    }}})
    now = time.time()
    for offset, message in enumerate(MESSAGES):
        _es("POST", f"/{INDEX}/_doc", {
            "@timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - offset)),
            "level": "ERROR",
            "message": message,
        })
    _es("POST", f"/{INDEX}/_refresh")

    try:
        from mcp_servers.cls_server import search_log, search_topic_by_service_name

        # 与 Agent 真实链路一致：先列主题拿到索引名，再按索引名查日志
        topics = search_topic_by_service_name.fn("faultlab-app")
        assert topics["total"] >= 1
        topic_id = topics["topics"][0]["topic_id"]
        end = int(now * 1000)
        result = search_log.fn(topic_id, end - 15 * 60 * 1000, end, limit=50)
        assert result["data_source"] == "elasticsearch"
        assert result["total"] >= len(MESSAGES)

        state = {"raw_evidence": [("search_log", json.dumps(result, ensure_ascii=False))]}
        localization = fault_localization(state, {}, collect=False)
        ids = {finding["fault_type_id"] for finding in localization["findings"]}
        assert {"O02", "A02", "A13", "A26", "N09", "M03"} <= ids
        # 命中要能回溯到真实日志证据来源，而不是凭空判定
        assert all(finding["sources"] == ["logs"] for finding in localization["findings"])
    finally:
        _es("DELETE", f"/{INDEX}", ignore_status=(404,))
