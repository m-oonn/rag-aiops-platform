"""规则引擎与诊断结果的接线测试：定位结果必须挂在 diagnosis 上，且不改写结论层级。"""

import json

from src.agent.aiops.fault_rules.integration import fault_localization


def _record(operation, payload, collected_at="2026-12-11T00:00:00Z", evidence_id="ev-1"):
    return {"payload": json.dumps({
        "operation": operation, "data_source": "probe_target",
        "collected_at": collected_at, "evidence_id": evidence_id, "payload": payload,
    })}


def test_localization_finds_stopped_service_and_cites_evidence():
    records = {
        "ev-1": _record("services", {"service": "localapp", "state": "stopped"}),
        "ev-2": _record("text_logs", {"service": "localapp", "lines": ["process exited with code 1"]},
                        collected_at="2026-12-11T00:00:02Z", evidence_id="ev-2"),
    }
    state = {"raw_evidence": []}
    result = fault_localization(state, records, collect=False)
    assert result is not None
    primary = result["primary"]
    assert primary["fault_type_id"] in {"O07", "A01"}
    assert primary["level"] == "D"
    assert primary["evidence_ids"]


def test_localization_returns_none_without_any_fact():
    assert fault_localization({"raw_evidence": []}, {}, collect=False) is None


def test_unknown_fields_are_counted_not_treated_as_absent():
    records = {"ev-1": _record("services", {"service": "localapp", "state": "running"})}
    result = fault_localization({"raw_evidence": []}, records, collect=False)
    assert result is not None
    assert result["unknown_count"] > 0
    assert result["missing_fields"]


def test_abnormal_container_logs_only_collects_faulty_containers(monkeypatch):
    from src.agent.aiops.fault_rules import integration

    rows = [
        {"name": "healthy", "state": "running", "exit_code": 0,
         "oom_killed": False, "health": "healthy"},
        {"name": "crashed", "state": "exited", "exit_code": 1,
         "oom_killed": False, "health": None},
        {"name": "healthy-exited", "state": "exited", "exit_code": 0,
         "oom_killed": False, "health": None},
    ]
    calls: list[str] = []

    def fake_logs(name, tail=100):
        calls.append(name)
        return {"lines": ["java.lang.NullPointerException: boom"]}

    monkeypatch.setattr(integration, "collect_logs", fake_logs)
    texts = integration._abnormal_container_logs(rows)
    assert calls == ["crashed"]
    assert "容器 crashed" in texts[0][1]
    assert "NullPointerException" in texts[0][1]
