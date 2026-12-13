"""搜索慢查询（M35）与监控自身存储（OB07）：ES 查询耗时增量、Prometheus TSDB 自监控。"""

from unittest.mock import patch

from src.agent.aiops.collectors import metrics as metrics_module
from src.agent.aiops.collectors import observability
from src.agent.aiops.fault_rules import build_snapshot, diagnose, load_packs
from tests.mock_isolation import per_thread_sequence


def _ids(values):
    snapshot = build_snapshot(metrics=values)
    return {finding.fault_type_id for finding in diagnose(snapshot, load_packs()).findings}


def _stats(query_total, millis):
    return {"nodes": {"n1": {"indices": {"search": {
        "query_total": query_total, "query_time_in_millis": millis}}}}}


def _latency(first, second):
    with patch.object(observability, "_get_json",
                      side_effect=per_thread_sequence([first, second])), \
         patch.object(observability.time, "sleep", return_value=None):
        return observability._search_latency("http://es:9200", 5.0)


def test_search_latency_uses_window_delta():
    values, notes = _latency(_stats(100, 100), _stats(120, 2100))
    assert notes == []
    # 窗口内 20 次查询共 2000ms → 平均 100ms
    assert values["x.search.query_avg_ms"] == 100.0
    assert "M35" not in _ids(values)


def test_slow_search_hits_m35():
    values, _ = _latency(_stats(100, 100), _stats(102, 5100))
    assert values["x.search.query_avg_ms"] == 2500.0
    assert "M35" in _ids(values)


def test_idle_window_stays_unknown():
    values, notes = _latency(_stats(100, 100), _stats(100, 100))
    assert values == {} and notes == []
    assert "M35" not in _ids(values)


def test_search_latency_fields_attributed_to_search():
    values, _ = _latency(_stats(100, 100), _stats(120, 2100))
    snapshot = build_snapshot(metrics=values)
    assert snapshot.get("x.search.query_avg_ms").source == "search"


def _monitor(answers):
    monkeypatch_patch = patch.object(
        metrics_module, "query_scalar",
        side_effect=lambda url, expression, timeout=0: answers.get(expression))
    return monkeypatch_patch


def test_monitor_storage_ratio_and_wal_failure_hit_ob07():
    answers = {"prometheus_tsdb_storage_blocks_bytes": 99.0,
               "prometheus_tsdb_retention_limit_bytes": 100.0,
               "increase(prometheus_tsdb_wal_writes_failed_total[5m])": 2.0}
    with _monitor(answers):
        values, notes = observability.collect_monitor_storage("http://prom:9090")
    assert notes == []
    assert values["x.monitor.storage_used_ratio"] == 0.99
    assert values["x.monitor.write_error"] == 2.0
    assert "OB07" in _ids(values)


def test_monitor_storage_without_size_retention_keeps_ratio_unknown():
    answers = {"prometheus_tsdb_storage_blocks_bytes": 99.0,
               "prometheus_tsdb_retention_limit_bytes": 0.0,
               "increase(prometheus_tsdb_wal_writes_failed_total[5m])": 0.0}
    with _monitor(answers):
        values, notes = observability.collect_monitor_storage("http://prom:9090")
    assert notes == []
    assert "x.monitor.storage_used_ratio" not in values
    assert values["x.monitor.write_error"] == 0.0
    assert "OB07" not in _ids(values)


def test_monitor_storage_query_failure_degrades():
    with patch.object(metrics_module, "query_scalar", side_effect=OSError("refused")):
        values, notes = observability.collect_monitor_storage("http://prom:9090")
    assert values == {}
    assert notes and "监控存储状态查询失败" in notes[0]


def test_monitor_fields_attributed_to_prometheus():
    answers = {"prometheus_tsdb_storage_blocks_bytes": 99.0,
               "prometheus_tsdb_retention_limit_bytes": 100.0,
               "increase(prometheus_tsdb_wal_writes_failed_total[5m])": 0.0}
    with _monitor(answers):
        values, _ = observability.collect_monitor_storage("http://prom:9090")
    snapshot = build_snapshot(metrics=values)
    assert snapshot.get("x.monitor.storage_used_ratio").source == "prometheus"
