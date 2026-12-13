"""存储与中间件剩余单点：S04 对象存储健康、M19 大 key、M04 undo 历史链。"""

from src.agent.aiops.collectors import mysql, object_store, redis
from src.agent.aiops.fault_rules import build_snapshot, diagnose, load_packs


def _ids(values):
    snapshot = build_snapshot(metrics=values)
    return {finding.fault_type_id for finding in diagnose(snapshot, load_packs()).findings}


def _enable_storage(monkeypatch, url="http://minio:9000"):
    monkeypatch.setattr(object_store.settings, "OBJECT_STORAGE_HEALTH_ENABLED", True)
    monkeypatch.setattr(object_store.settings, "OBJECT_STORAGE_HEALTH_URL", url)


def test_healthy_cluster_does_not_hit_s04(monkeypatch):
    _enable_storage(monkeypatch)
    monkeypatch.setattr(object_store, "_probe", lambda url, timeout: (200, ""))
    values, notes = object_store.collect_object_storage()
    assert notes == []
    assert values["x.storage.cluster_health"] == "healthy"
    assert values["x.storage.replica_ok"] is True
    assert values["x.storage.service_up"] is True
    assert "S04" not in _ids(values)


def test_degraded_cluster_hits_s04(monkeypatch):
    _enable_storage(monkeypatch)

    def probe(url, timeout):
        return (503, "") if "/health/cluster" in url else (200, "")

    monkeypatch.setattr(object_store, "_probe", probe)
    values, notes = object_store.collect_object_storage()
    assert notes == []
    assert values["x.storage.cluster_health"] == "degraded"
    assert values["x.storage.replica_ok"] is False
    assert "S04" in _ids(values)


def test_unreachable_endpoint_is_unknown_not_fault(monkeypatch):
    _enable_storage(monkeypatch)
    monkeypatch.setattr(object_store, "_probe", lambda url, timeout: (None, "connection refused"))
    values, notes = object_store.collect_object_storage()
    assert values == {}
    assert notes and "不可达" in notes[0]
    assert "S04" not in _ids(values)


def test_disabled_returns_nothing(monkeypatch):
    _enable_storage(monkeypatch)
    monkeypatch.setattr(object_store.settings, "OBJECT_STORAGE_HEALTH_ENABLED", False)
    assert object_store.collect_object_storage() == ({}, [])


def test_storage_fields_attributed_to_object_store(monkeypatch):
    _enable_storage(monkeypatch)
    monkeypatch.setattr(object_store, "_probe", lambda url, timeout: (200, ""))
    values, _ = object_store.collect_object_storage()
    snapshot = build_snapshot(metrics=values)
    assert snapshot.get("x.storage.cluster_health").source == "object_store"


def test_redis_bigkey_bytes_picked_from_sample(monkeypatch):
    monkeypatch.setattr(redis, "_sample", lambda container: {"role": "master"})
    monkeypatch.setattr(redis, "exec_read", lambda container, args, timeout=0: "11534336\n")
    values, _ = redis.collect_redis("cache")
    assert values["x.cache.value_bytes"] == 11534336.0
    assert "M19" in _ids(values)


def test_redis_bigkey_absent_when_scan_empty(monkeypatch):
    monkeypatch.setattr(redis, "_sample", lambda container: {"role": "master"})
    monkeypatch.setattr(redis, "exec_read", lambda container, args, timeout=0: "")
    values, _ = redis.collect_redis("cache")
    assert "x.cache.value_bytes" not in values
    assert "M19" not in _ids(values)


def test_history_list_len_from_innodb_metrics(monkeypatch):
    monkeypatch.setattr(mysql, "_one", lambda container, sql: "15000")
    assert mysql._history_list_len("db") == 15000.0


def test_history_list_len_zero_is_a_reading(monkeypatch):
    monkeypatch.setattr(mysql, "_one", lambda container, sql: "0")
    assert mysql._history_list_len("db") == 0.0


def test_history_list_len_falls_back_to_innodb_status(monkeypatch):
    monkeypatch.setattr(mysql, "_one", lambda container, sql: "")
    monkeypatch.setattr(mysql, "exec_read",
                        lambda container, args, timeout=0: "History list length 25000\n")
    assert mysql._history_list_len("db") == 25000.0


def test_history_list_len_parses_escaped_status_line(monkeypatch):
    """mysql -e 把整段状态压成一行、换行是字面 \\n。"""
    monkeypatch.setattr(mysql, "_one", lambda container, sql: "")
    monkeypatch.setattr(
        mysql, "exec_read",
        lambda container, args, timeout=0: "InnoDB\\t\\t\\nTRANSACTIONS\\nHistory list length 25000\\nEND")
    assert mysql._history_list_len("db") == 25000.0


def test_m04_hits_on_history_list_with_long_transaction():
    values = {"x.db.long_txn_sec": 120.0, "x.db.history_list_len": 15000.0}
    assert "M04" in _ids(values)


def test_m04_needs_long_transaction():
    assert "M04" not in _ids({"x.db.history_list_len": 15000.0})
