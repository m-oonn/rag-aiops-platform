"""MySQL 采集器的离线单测。"""

from unittest.mock import patch

from src.agent.aiops.collectors import mysql as mysql_module
from tests.mock_isolation import per_thread_sequence


SAMPLE_1 = "Threads_connected\t19\nSlow_queries\t4\nRow_lock_waits\t10\nmax_connections\t20\nread_only\t0\nmax_wait_sec\t0\nmax_trx_age_sec\t0\n"
SAMPLE_2 = "Threads_connected\t19\nSlow_queries\t6\nRow_lock_waits\t12\nmax_connections\t20\nread_only\t1\nmax_wait_sec\t7\nmax_trx_age_sec\t95\n"

REPLICA = ("Seconds_Behind_Master\t12\n"
           "Slave_IO_Running\tNo\n"
           "Slave_SQL_Running\tYes\n")


def test_mysql_collector_computes_ratios_and_deltas():
    with patch.object(mysql_module, "_exec_sql",
                      side_effect=per_thread_sequence([SAMPLE_1, SAMPLE_2])), \
         patch.object(mysql_module, "_replica", return_value={}), \
         patch.object(mysql_module, "_mdl_wait", return_value=None), \
         patch.object(mysql_module, "_blocking_pid", return_value=None), \
         patch.object(mysql_module, "_disk_used_ratio", return_value=None), \
         patch.object(mysql_module, "_history_list_len", return_value=None), \
         patch.object(mysql_module, "_digests", return_value={}), \
         patch.object(mysql_module.time, "sleep", return_value=None):
        values, notes = mysql_module.collect_mysql("faultlab-mysql")

    assert notes == []
    assert values["x.db.conn_used_ratio"] == 0.95
    assert values["x.db.slow_query_delta"] == 2
    assert values["x.db.lock_waits_delta"] == 2
    assert values["x.db.lock_wait_sec"] == 7
    assert values["x.db.long_txn_sec"] == 95
    assert values["x.db.read_only"] is True


def test_mysql_collector_parses_replica_state():
    with patch.object(mysql_module, "_exec_sql", return_value=SAMPLE_2), \
         patch.object(mysql_module, "_replica", return_value={
             "Seconds_Behind_Master": "12", "Slave_IO_Running": "No",
             "Slave_SQL_Running": "Yes"}), \
         patch.object(mysql_module, "_mdl_wait", return_value=None), \
         patch.object(mysql_module, "_blocking_pid", return_value=None), \
         patch.object(mysql_module, "_disk_used_ratio", return_value=None), \
         patch.object(mysql_module.time, "sleep", return_value=None):
        values, _ = mysql_module.collect_mysql("faultlab-mysql")
    assert values["x.db.repl_lag_sec"] == 12
    assert values["x.db.repl_io_stopped"] is True
    assert values["x.db.repl_sql_stopped"] is False
    assert values["x.db.repl_broken"] is True


def test_mysql_collector_reads_mdl_blocking_and_fs():
    with patch.object(mysql_module, "_exec_sql", return_value=SAMPLE_2), \
         patch.object(mysql_module, "_replica", return_value={}), \
         patch.object(mysql_module, "_mdl_wait", return_value=2.0), \
         patch.object(mysql_module, "_blocking_pid", return_value="42"), \
         patch.object(mysql_module, "_disk_used_ratio", return_value=0.99), \
         patch.object(mysql_module.time, "sleep", return_value=None):
        values, _ = mysql_module.collect_mysql("faultlab-mysql")

    assert values["x.db.mdl_wait"] == 2.0
    assert values["x.db.blocking_pid"] == "42"
    assert values["x.db.fs_used_ratio"] == 0.99

    from src.agent.aiops.fault_rules import build_snapshot, diagnose, load_packs

    snapshot = build_snapshot(metrics=values)
    ids = {finding.fault_type_id for finding in diagnose(snapshot, load_packs()).findings}
    assert "M10" in ids


def test_mysql_collector_reports_unavailable():
    from src.agent.aiops.collectors.docker import DockerUnavailable

    with patch.object(mysql_module, "_exec_sql", side_effect=DockerUnavailable("no daemon")):
        values, notes = mysql_module.collect_mysql("faultlab-mysql")
    assert values == {}
    assert notes and "no daemon" in notes[0]


def test_mysql_containers_filters_by_image():
    rows = [
        {"name": "faultlab-mysql", "state": "running", "image": "mysql:8.0"},
        {"name": "redis", "state": "running", "image": "redis:7"},
        {"name": "old-mysql", "state": "exited", "image": "mysql:8.0"},
    ]
    with patch.object(mysql_module, "collect_containers", return_value=(rows, None)):
        assert mysql_module.mysql_containers() == ["faultlab-mysql"]


def test_db_fields_are_attributed_to_mysql():
    from src.agent.aiops.fault_rules import build_snapshot

    snapshot = build_snapshot(metrics={"x.db.read_only": True})
    assert snapshot.get("x.db.read_only").source == "mysql"
