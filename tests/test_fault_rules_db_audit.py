"""数据库删除审计（M13）：binlog 删除行数 + 涉及表数。"""

from unittest.mock import patch

from src.agent.aiops.collectors import mysql
from src.agent.aiops.collectors.docker import DockerUnavailable
from src.agent.aiops.fault_rules import build_snapshot, diagnose, load_packs
from src.settings import settings

_SCALARS = {"Threads_connected": "10", "max_connections": "100", "read_only": "0"}


def _ids(values):
    snapshot = build_snapshot(metrics=values)
    return {finding.fault_type_id for finding in diagnose(snapshot, load_packs()).findings}


def test_binlog_deletions_counted(monkeypatch):
    monkeypatch.setattr(mysql, "_exec_sql",
                        lambda container, sql: "mysql-bin.000003\t1024\nmysql-bin.000004\t2048")
    monkeypatch.setattr(mysql, "_one",
                        lambda container, sql: "/var/lib/mysql/"
                        if "datadir" in sql else "2026-12-13 10:00:00")
    monkeypatch.setattr(mysql, "exec_read", lambda container, args, timeout=0: "2500 1")

    deleted, tables, notes = mysql._deletion_audit("db", 15)
    assert (deleted, tables, notes) == (2500, 1, [])


def test_no_binlog_is_unknown(monkeypatch):
    monkeypatch.setattr(mysql, "_exec_sql", lambda container, sql: "")
    deleted, tables, notes = mysql._deletion_audit("db", 15)
    assert deleted is None and tables == 0
    assert notes and "未开启 binlog" in notes[0]


def test_binlog_parse_failure_degrades(monkeypatch):
    monkeypatch.setattr(mysql, "_exec_sql",
                        lambda container, sql: "mysql-bin.000003\t1024")
    monkeypatch.setattr(mysql, "_one",
                        lambda container, sql: "/var/lib/mysql/"
                        if "datadir" in sql else "2026-12-13 10:00:00")
    monkeypatch.setattr(mysql, "exec_read",
                        side_effect=DockerUnavailable("mysqlbinlog missing"))
    deleted, _, notes = mysql._deletion_audit("db", 15)
    assert deleted is None
    assert notes and "binlog 解析失败" in notes[0]


def _collect(monkeypatch, deleted=2500, tables=1, enabled=True):
    monkeypatch.setattr(settings, "DB_AUDIT_ENABLED", enabled)
    monkeypatch.setattr(settings, "DB_AUDIT_WINDOW_MINUTES", 15)
    monkeypatch.setattr(mysql, "_scalars", return_value=_SCALARS)
    monkeypatch.setattr(mysql, "_digests", return_value={})
    monkeypatch.setattr(mysql, "_replica", return_value={})
    monkeypatch.setattr(mysql, "_mdl_wait", return_value=None)
    monkeypatch.setattr(mysql, "_blocking_pid", return_value=None)
    monkeypatch.setattr(mysql, "_disk_used_ratio", return_value=None)
    monkeypatch.setattr(mysql, "_history_list_len", return_value=None)
    monkeypatch.setattr(mysql, "_deletion_audit", lambda *a, **k: (deleted, tables, []))
    monkeypatch.setattr(mysql.time, "sleep", return_value=None)
    return mysql.collect_mysql("faultlab-mysql")


def test_mass_delete_hits_m13(monkeypatch):
    values, notes = _collect(monkeypatch)

    assert notes == []
    assert values["x.db.rows_delta"] == -2500.0
    assert values["x.audit.delete_ops"] == 1.0
    assert "M13" in _ids(values)


def test_small_delete_does_not_hit_m13(monkeypatch):
    values, _ = _collect(monkeypatch, deleted=20)
    assert values["x.db.rows_delta"] == -20.0
    assert "M13" not in _ids(values)


def test_audit_disabled_keeps_fields_absent(monkeypatch):
    values, _ = _collect(monkeypatch, enabled=False)
    assert "x.db.rows_delta" not in values
    assert "x.audit.delete_ops" not in values


def test_audit_field_attributed_to_mysql():
    snapshot = build_snapshot(metrics={"x.audit.delete_ops": 1.0})
    assert snapshot.get("x.audit.delete_ops").source == "mysql"
