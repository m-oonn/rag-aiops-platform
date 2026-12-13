"""误报回归集：已修过的三类误报必须保持"不命中"。

1. 多服务场景下 {default} 别名错配（把 A 服务停止说成泛化进程停止）；
2. M29 不能由任意依赖 TCP 失败推断 Broker 宕机；
3. SEC12 不能把已脱敏的 password=[REDACTED] 当明文泄露。
"""

import json

from src.agent.aiops.fault_rules.integration import fault_localization


def _record(operation, payload, evidence_id, collected_at="2026-12-11T00:00:00Z"):
    return {"payload": json.dumps({
        "operation": operation, "data_source": "probe_target",
        "collected_at": collected_at, "evidence_id": evidence_id, "payload": payload,
    }, ensure_ascii=False)}


def test_multi_service_state_does_not_use_default_alias():
    records = {
        "ev-a": _record("services", {"service": "localapp", "state": "running"}, "ev-a"),
        "ev-b": _record("services", {"service": "downstream", "state": "stopped"}, "ev-b"),
    }
    result = fault_localization({"raw_evidence": []}, records, collect=False)
    ids = [finding["fault_type_id"] for finding in result["findings"]]
    # 多服务时必须按名字定位，不能退化成 {default} 造成对象错配
    assert "O07" not in ids or all(
        "default" not in field for finding in result["findings"]
        if finding["fault_type_id"] == "O07" for field in finding["fields"])


def test_generic_dependency_failure_does_not_imply_broker_down():
    records = {
        "ev-dep": _record("dependency_probe", {
            "dependency": "downstream", "tcp": "failed", "tcp_error": "ConnectionRefusedError",
        }, "ev-dep"),
    }
    result = fault_localization({"raw_evidence": []}, records, collect=False)
    assert "M29" not in [finding["fault_type_id"] for finding in result["findings"]]


def test_redacted_password_is_not_a_leak():
    records = {
        "ev-log": _record("text_logs", {
            "service": "localapp",
            "lines": ["proxySettings{username=null, password=[REDACTED]}"],
        }, "ev-log"),
    }
    result = fault_localization({"raw_evidence": []}, records, collect=False)
    assert "SEC12" not in [finding["fault_type_id"] for finding in result["findings"]]
