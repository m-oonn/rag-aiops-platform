"""语句级 digest：M02 窗口平均耗时、M09 同 digest 劣化 + 无索引扫描。"""

from unittest.mock import patch

from src.agent.aiops.collectors import mysql
from tests.mock_isolation import per_thread_sequence
from src.agent.aiops.fault_rules import build_snapshot, diagnose, load_packs

_MS = 1e9  # SUM_TIMER_WAIT 单位是皮秒


def _ids(values):
    snapshot = build_snapshot(metrics=values)
    return {finding.fault_type_id for finding in diagnose(snapshot, load_packs()).findings}


def _row(count, time_ps, no_index=0.0, text="SELECT id FROM t WHERE v = ?"):
    return {"count": float(count), "time_ps": float(time_ps),
            "no_index": float(no_index), "text": text}


def _baseline(count=100, per_query_ms=1.0, no_index=0.0):
    return {"d1": _row(count, count * per_query_ms * _MS, no_index)}


def test_window_average_without_plan_change_hits_m02_only():
    first = _baseline()
    second = {"d1": _row(105, first["d1"]["time_ps"] + 5 * 1200 * _MS)}
    values = mysql._digest_deltas(first, second)

    assert round(values["query_avg_ms"], 1) == 1200.0
    assert round(values["same_digest_slowup_ratio"], 1) == 1200.0
    assert values["plan_changed"] is False
    metrics = {"x.db.query_avg_ms": values["query_avg_ms"],
               "x.db.plan_changed": values["plan_changed"],
               "x.db.same_digest_slowup_ratio": values["same_digest_slowup_ratio"]}
    ids = _ids(metrics)
    assert "M02" in ids
    assert "M09" not in ids


def test_full_scan_degradation_hits_m09():
    first = _baseline()
    second = {"d1": _row(105, first["d1"]["time_ps"] + 5 * 1200 * _MS, no_index=5)}
    values = mysql._digest_deltas(first, second)

    assert values["plan_changed"] is True
    metrics = {"x.db.query_avg_ms": values["query_avg_ms"],
               "x.db.plan_changed": True,
               "x.db.same_digest_slowup_ratio": values["same_digest_slowup_ratio"],
               "x.db.slow_digest": values["slow_digest"]}
    assert "M09" in _ids(metrics)


def test_idle_window_stays_unknown():
    first = _baseline()
    assert mysql._digest_deltas(first, first) == {}


def test_collect_mysql_emits_digest_fields():
    first = _baseline()
    second = {"d1": _row(103, first["d1"]["time_ps"] + 3 * 50 * _MS)}
    scalars = {"Threads_connected": "10", "max_connections": "100", "read_only": "0"}
    digests = [first, second]
    with patch.object(mysql, "_scalars", side_effect=per_thread_sequence([scalars, scalars])), \
         patch.object(mysql, "_digests", side_effect=per_thread_sequence(digests)), \
         patch.object(mysql, "_replica", return_value={}), \
         patch.object(mysql, "_mdl_wait", return_value=None), \
         patch.object(mysql, "_blocking_pid", return_value=None), \
         patch.object(mysql, "_disk_used_ratio", return_value=None), \
         patch.object(mysql, "_history_list_len", return_value=None), \
         patch.object(mysql.time, "sleep", return_value=None):
        values, notes = mysql.collect_mysql("faultlab-mysql")

    assert notes == []
    assert round(values["x.db.query_avg_ms"], 1) == 50.0
    assert values["x.db.plan_changed"] is False
    assert "x.db.slow_digest" in values


def test_digest_unavailable_keeps_fields_unknown():
    scalars = {"Threads_connected": "10", "max_connections": "100", "read_only": "0"}
    with patch.object(mysql, "_scalars", return_value=scalars), \
         patch.object(mysql, "_digests", return_value={}), \
         patch.object(mysql, "_replica", return_value={}), \
         patch.object(mysql, "_mdl_wait", return_value=None), \
         patch.object(mysql, "_blocking_pid", return_value=None), \
         patch.object(mysql, "_disk_used_ratio", return_value=None), \
         patch.object(mysql, "_history_list_len", return_value=None), \
         patch.object(mysql.time, "sleep", return_value=None):
        values, notes = mysql.collect_mysql("faultlab-mysql")

    assert notes == []
    assert "x.db.query_avg_ms" not in values
    assert "x.db.plan_changed" not in values


def _scalars_with_qps(questions, uptime):
    return {"Threads_connected": "10", "max_connections": "100", "read_only": "0",
            "Questions": str(questions), "Uptime": str(uptime)}


def _collect_with_scalars(first, second, interval_seconds=0.5):
    with patch.object(mysql, "_scalars", side_effect=per_thread_sequence([first, second])), \
         patch.object(mysql, "_digests", return_value={}), \
         patch.object(mysql, "_replica", return_value={}), \
         patch.object(mysql, "_mdl_wait", return_value=None), \
         patch.object(mysql, "_blocking_pid", return_value=None), \
         patch.object(mysql, "_disk_used_ratio", return_value=None), \
         patch.object(mysql, "_history_list_len", return_value=None), \
         patch.object(mysql.time, "sleep", return_value=None):
        return mysql.collect_mysql("faultlab-mysql", interval_seconds=interval_seconds)


def test_qps_spike_ratio_uses_lifetime_baseline():
    # Uptime 1200 秒、共 1200 次查询 → 生命周期均值 1 qps；窗口 0.5 秒新增 200 次 → 400 qps
    values, notes = _collect_with_scalars(_scalars_with_qps(1000, 1200),
                                          _scalars_with_qps(1200, 1200))
    assert notes == []
    assert round(values["x.db.qps_spike_ratio"], 1) == 400.0


def test_quiet_window_does_not_emit_qps_ratio():
    values, _ = _collect_with_scalars(_scalars_with_qps(1000, 1000),
                                      _scalars_with_qps(1005, 1000))
    assert "x.db.qps_spike_ratio" not in values


def test_fresh_instance_baseline_is_ignored():
    values, _ = _collect_with_scalars(_scalars_with_qps(20, 20),
                                      _scalars_with_qps(220, 20))
    assert "x.db.qps_spike_ratio" not in values


def test_cache_penetration_hits_m16():
    assert "M16" in _ids({"x.cache.hit_ratio": 0.3, "x.db.qps_spike_ratio": 5.0})


def test_cache_avalanche_hits_m18():
    assert "M18" in _ids({"x.cache.evicted_delta": 2000, "x.db.qps_spike_ratio": 5.0})
