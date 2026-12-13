"""日志采集中断（OB03）：前后窗口计数 → x.log.ingest_rate。"""

from unittest.mock import patch

from src.agent.aiops.collectors import observability
from src.agent.aiops.fault_rules import build_snapshot, diagnose, load_packs
from tests.mock_isolation import on_owner_thread, per_thread_sequence


def _fake_get(url, timeout):
    if "_cluster/health" in url:
        return {"status": "green"}
    if "_cat/shards" in url:
        return []
    if "_cat/nodes" in url:
        return [{"name": "a", "master": "*"}]
    if "_nodes/stats" in url:
        return {"nodes": {"n1": {"indices": {"search": {
            "query_total": 10, "query_time_in_millis": 5}}}}}
    raise AssertionError(url)


def _collect(counts):
    with patch.object(observability, "_get_json", side_effect=on_owner_thread(_fake_get)), \
         patch.object(observability, "_es_count", side_effect=per_thread_sequence(counts)):
        return observability.collect_search_cluster(
            "http://es:9200", log_ingest_index="app-logs-*", log_ingest_window_minutes=5)


def _ids(values):
    snapshot = build_snapshot(metrics=values)
    return {finding.fault_type_id for finding in diagnose(snapshot, load_packs()).findings}


def test_zero_current_with_previous_traffic_hits_ob03():
    values, notes = _collect([0, 120])
    assert notes == []
    assert values["x.log.ingest_rate"] == 0.0
    assert values["x.log.ingest_prev_count"] == 120.0
    assert "OB03" in _ids(values)


def test_ongoing_ingest_does_not_hit_ob03():
    values, notes = _collect([60, 120])
    assert notes == []
    assert values["x.log.ingest_rate"] > 0
    assert "OB03" not in _ids(values)


def test_idle_cluster_is_unknown_not_interrupted():
    values, notes = _collect([0, 0])
    assert values.get("x.log.ingest_rate") is None
    assert notes and "未知" in notes[0]
    assert "OB03" not in _ids(values)


def test_ingest_fields_attributed_to_search():
    values, _ = _collect([10, 100])
    snapshot = build_snapshot(metrics=values)
    assert snapshot.get("x.log.ingest_rate").source == "search"
