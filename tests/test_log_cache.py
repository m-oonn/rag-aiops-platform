import json
import time

import pytest

from src.utils.log_cache import read_log_cache, write_log_cache


@pytest.fixture
def log_result():
    return {"topic_id": "orders-live", "start_time": 100, "end_time": 200,
            "query": "level:ERROR", "limit": 10, "total": 12,
            "logs": [{"timestamp": "2026-11-18 10:00:00", "message": "original"}],
            "data_source": "elasticsearch", "took_ms": 3}


def test_real_log_snapshot_preserves_query_total_and_provenance(tmp_path, log_result):
    from mcp_servers import cls_server
    original = cls_server.LOG_CACHE_DIR
    try:
        cls_server.LOG_CACHE_DIR = str(tmp_path)
        cls_server._cache_logs(log_result)
    finally:
        cls_server.LOG_CACHE_DIR = original
    cached = read_log_cache(tmp_path, log_result)
    assert cached["logs"] == log_result["logs"] and cached["total"] == 12
    assert cached["data_source"] == "local_cache"
    assert 0 <= cached["cache_age_seconds"] < 10
    assert "不代表当前实时日志" in cached["data_source_note"]


@pytest.mark.parametrize("change", [
    {"topic_id": "payments"}, {"start_time": 101}, {"end_time": 201},
    {"query": "request_id:another"}, {"limit": 1},
])
def test_snapshot_never_answers_a_different_query(tmp_path, log_result, change):
    write_log_cache(tmp_path, log_result)
    assert read_log_cache(tmp_path, {**log_result, **change}) is None


@pytest.mark.parametrize("age", [901, -60, float("nan")])
def test_expired_future_or_invalid_snapshot_is_not_current_evidence(tmp_path, log_result, age):
    write_log_cache(tmp_path, log_result)
    path, = tmp_path.glob("*.json")
    snapshot = json.loads(path.read_text(encoding="utf-8"))
    snapshot["cached_at"] = time.time() - age
    path.write_text(json.dumps(snapshot), encoding="utf-8")
    assert read_log_cache(tmp_path, log_result) is None


def test_successful_empty_query_replaces_old_failure_logs(tmp_path, log_result):
    write_log_cache(tmp_path, log_result)
    empty = {**log_result, "logs": [], "total": 0}
    write_log_cache(tmp_path, empty)
    assert read_log_cache(tmp_path, empty)["logs"] == []
    assert list(tmp_path.glob("*.tmp")) == []


def test_topic_is_not_a_filesystem_path(tmp_path, log_result):
    cache = tmp_path / "cache"
    result = {**log_result, "topic_id": "../outside"}
    write_log_cache(cache, result)
    assert not (tmp_path / "outside.json").exists()
    assert len(list(cache.glob("*.json"))) == 1
    assert read_log_cache(cache, result)["logs"] == result["logs"]


def test_failed_query_does_not_destroy_valid_snapshot(tmp_path, log_result):
    write_log_cache(tmp_path, log_result)
    write_log_cache(tmp_path, {**log_result, "data_source": "unavailable", "logs": []})
    assert read_log_cache(tmp_path, log_result)["logs"] == log_result["logs"]
