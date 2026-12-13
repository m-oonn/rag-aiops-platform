"""采集快照落盘、引用与原因确认的接线测试（使用临时 SQLite）。"""

import json

from sqlalchemy.orm import sessionmaker

from src.agent.aiops import run_store
from src.agent.aiops.fault_rules import integration
from src.agent.aiops.fault_rules.causes import confirm
from src.settings import settings


def _runtime(thread_id: str = "thread-evidence"):
    return {"thread_id": thread_id, "user_id": None, "target_id": "target-x"}


def test_snapshot_is_persisted_and_citable(engine, monkeypatch, tmp_path):
    monkeypatch.setattr(run_store, "SessionLocal", sessionmaker(bind=engine))
    monkeypatch.setattr(settings, "PROBE_EVIDENCE_DIR", str(tmp_path))

    evidence_id = integration._persist_snapshot("docker", {}, [
        {"name": "worker", "state": "exited", "exit_code": 137,
         "oom_killed": True, "restart_count": 4, "health": None},
    ], _runtime())
    assert evidence_id and evidence_id.startswith("ev-")

    records = integration.load_runtime_records({"thread_id": "thread-evidence", "user_id": None})
    assert evidence_id in records
    payload = records[evidence_id]["payload"]
    assert "oom_killed=true" in payload

    localization = {"findings": [{"fault_type_id": "K04", "level": "D",
                                  "evidence_ids": [evidence_id]}]}
    confirmed = confirm(localization, records)
    assert [item.code for item in confirmed] == ["container_oom_killed"]
    assert confirmed[0].citations[0]["evidence_id"] == evidence_id
    assert confirmed[0].recommendation["action"]


def test_persist_reuses_fresh_evidence_within_ttl(engine, monkeypatch, tmp_path):
    monkeypatch.setattr(run_store, "SessionLocal", sessionmaker(bind=engine))
    monkeypatch.setattr(settings, "PROBE_EVIDENCE_DIR", str(tmp_path))
    first = integration._persist_snapshot("redis", {"x.cache.conn_used_ratio": 0.96}, [],
                                          _runtime("thread-reuse"))
    second = integration._persist_snapshot("redis", {"x.cache.conn_used_ratio": 0.97}, [],
                                           _runtime("thread-reuse"))
    assert first == second


def test_facts_get_collector_evidence_ids_by_prefix():
    from src.agent.aiops.fault_rules.adapters import build_snapshot

    snapshot = build_snapshot(metrics={
        "m.cpu.util": 1.0, "x.db.read_only": True, "x.mq.consumer_lag": 5200.0,
    })
    integration._attach_evidence(snapshot, {
        "prometheus": "ev-prom", "mysql": "ev-db", "rabbitmq": "ev-mq",
    })
    assert snapshot.get("m.cpu.util").evidence_ids == ("ev-prom",)
    assert snapshot.get("x.db.read_only").evidence_ids == ("ev-db",)
    assert snapshot.get("x.mq.consumer_lag").evidence_ids == ("ev-mq",)


def test_apply_rule_causes_uses_collector_evidence(engine, monkeypatch, tmp_path):
    monkeypatch.setattr(run_store, "SessionLocal", sessionmaker(bind=engine))
    monkeypatch.setattr(settings, "PROBE_EVIDENCE_DIR", str(tmp_path))
    evidence_id = integration._persist_snapshot(
        "mysql", {"x.db.read_only": True}, [], _runtime("thread-db"))
    records = integration.load_runtime_records({"thread_id": "thread-db", "user_id": None})
    localization = {"findings": [{"fault_type_id": "M08", "level": "D",
                                  "evidence_ids": [evidence_id]}]}
    result = {"kind": "unlocated", "conclusion": "未定位", "evidence": [],
              "limitations": [], "fault_localization": localization}
    updated = integration.apply_rule_causes(result, records)
    assert updated["kind"] == "confirmed_cause"
    assert updated["root_cause_code"] == "db_read_only"
    assert updated["recommendations"]
    assert updated["evidence"][0]["quote"] == "read_only=true"


def test_thread_dump_evidence_supports_deadlock_confirmation(engine, monkeypatch, tmp_path):
    monkeypatch.setattr(run_store, "SessionLocal", sessionmaker(bind=engine))
    monkeypatch.setattr(settings, "PROBE_EVIDENCE_DIR", str(tmp_path))
    lines = ['"Thread-1" #10 BLOCKED', "Found one Java-level deadlock:"]
    evidence_id = integration._persist_lines("jvm", lines, _runtime("thread-jvm"))
    records = integration.load_runtime_records({"thread_id": "thread-jvm", "user_id": None})
    localization = {"findings": [{"fault_type_id": "A05", "level": "D",
                                  "evidence_ids": [evidence_id]}]}
    result = {"kind": "unlocated", "conclusion": "未定位", "evidence": [],
              "limitations": [], "fault_localization": localization}
    updated = integration.apply_rule_causes(result, records)
    assert updated["root_cause_code"] == "deadlock_detected"
    assert updated["confirmed_rule_cause"]["witness_token"].lower() == "deadlock"
