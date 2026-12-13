"""故障类型规则引擎的离线单测。

覆盖三值语义、聚合算子、规则包校验、冲突消解与证据适配器；
不需要外部服务，`pytest` 默认即跑。
"""

import json

import pytest

from src.agent.aiops.fault_rules import (
    Fact,
    RuleExpressionError,
    Snapshot,
    build_snapshot,
    describe,
    diagnose,
    facts_from_texts,
    load_pack,
    load_packs,
)
from src.agent.aiops.fault_rules.adapters import facts_from_docker, facts_from_records
from src.agent.aiops.fault_rules.model import ROLE_PRIMARY, ROLE_SYMPTOM, Truth
from src.agent.aiops.fault_rules.pack import parse_rule
from src.agent.aiops.fault_rules.engine import evaluate_expression


def snapshot_with(**values):
    snap = Snapshot()
    for name, value in values.items():
        snap.add(Fact(field=name.replace("__", "."), value=value))
    return snap


def test_missing_field_is_unknown_not_false():
    snap = snapshot_with()
    truth, used, evidence, missing = evaluate_expression(
        {"field": "m.disk.fs_used_ratio{/}", "op": ">=", "value": 0.98}, snap)
    assert truth is Truth.UNKNOWN
    assert missing == ("m.disk.fs_used_ratio{/}",)
    assert evidence == ()


def test_all_and_any_three_valued_logic():
    snap = snapshot_with(m__cpu__util=10)
    # all 中一个 FALSE 直接 FALSE，即使另一项缺失
    truth, *_ = evaluate_expression({"all": [
        {"field": "m.cpu.util", "op": ">", "value": 90},
        {"field": "m.mem.avail_ratio", "op": "<", "value": 0.05},
    ]}, snap)
    assert truth is Truth.FALSE
    # any 中一项 TRUE 即 TRUE
    truth, *_ = evaluate_expression({"any": [
        {"field": "m.cpu.util", "op": "<", "value": 90},
        {"field": "m.mem.avail_ratio", "op": "<", "value": 0.05},
    ]}, snap)
    assert truth is Truth.TRUE


def test_consecutive_needs_enough_samples():
    rule = {"field": "m.cpu.util", "agg": "consecutive", "n": 3, "op": ">=", "value": 85}
    few = snapshot_with(m__cpu__util={"samples": [[0, 90], [15, 91]]})
    assert evaluate_expression(rule, few)[0] is Truth.UNKNOWN
    enough = snapshot_with(m__cpu__util={"samples": [[0, 90], [15, 91], [30, 99]]})
    assert evaluate_expression(rule, enough)[0] is Truth.TRUE
    dip = snapshot_with(m__cpu__util={"samples": [[0, 90], [15, 40], [30, 99]]})
    assert evaluate_expression(rule, dip)[0] is Truth.FALSE


def test_pct_rate_and_count_aggregations():
    samples = {"samples": [[0, 100], [15, 200], [30, 900], [45, 1000]]}
    snap = snapshot_with(p__http__elapsed_ms=samples)
    assert evaluate_expression(
        {"field": "p.http.elapsed_ms", "agg": "pct", "q": 95, "op": ">", "value": 900}, snap)[0] is Truth.TRUE
    assert evaluate_expression(
        {"field": "p.http.elapsed_ms", "agg": "delta", "op": ">", "value": 800}, snap)[0] is Truth.TRUE
    assert evaluate_expression(
        {"field": "p.http.elapsed_ms", "agg": "rate", "op": ">", "value": 10}, snap)[0] is Truth.TRUE
    assert evaluate_expression(
        {"field": "p.http.elapsed_ms", "agg": "count", "op": ">=", "value": 900, "min": 2}, snap)[0] is Truth.TRUE


def test_string_operators():
    snap = snapshot_with(l__evidence__text="java.lang.OutOfMemoryError: Java heap space")
    assert evaluate_expression(
        {"field": "l.evidence.text", "op": "contains", "value": "outofmemoryerror"}, snap)[0] is Truth.TRUE
    assert evaluate_expression(
        {"field": "l.evidence.text", "op": "regex", "value": r"OutOfMemory"}, snap)[0] is Truth.TRUE
    assert evaluate_expression(
        {"field": "l.evidence.text", "op": "not_contains", "value": "disk full"}, snap)[0] is Truth.TRUE


def test_real_packs_load_and_are_unique():
    rules = load_packs()
    assert len(rules) >= 60
    ids = [rule.id for rule in rules]
    assert len(ids) == len(set(ids))
    stats = describe(rules)
    assert stats["by_level"]["D"] > 0
    assert set(stats["by_section"]) >= {"host", "network", "app", "api", "change", "container"}


def test_duplicate_rule_id_rejected(tmp_path):
    text = "version: 1\nsection: host\nrules:\n  - id: O03\n    name: a\n    level: D\n    expression:\n      field: x\n"
    (tmp_path / "a.yaml").write_text(text, encoding="utf-8")
    (tmp_path / "b.yaml").write_text(text, encoding="utf-8")
    with pytest.raises(RuleExpressionError):
        load_packs(tmp_path)


def test_invalid_level_and_id_rejected(tmp_path):
    bad_level = "version: 1\nsection: host\nrules:\n  - id: O03\n    name: a\n    level: X\n    expression:\n      field: x\n"
    path = tmp_path / "a.yaml"
    path.write_text(bad_level, encoding="utf-8")
    with pytest.raises(RuleExpressionError):
        load_pack(path)
    with pytest.raises(RuleExpressionError):
        parse_rule({"id": "oops", "name": "a", "level": "D", "expression": {"field": "x"}}, "host", "t")


def test_diagnose_marks_app_evidence_and_downgrades_infra_symptom():
    rules = load_packs()
    snap = build_snapshot(
        texts=[("ev-1", "java.lang.NullPointerException: null")],
        metrics={"m.cpu.util": {"samples": [[0, 99], [15, 99], [30, 99], [45, 99], [60, 99]]},
                 "m.load.ratio": 4.0},
    )
    result = diagnose(snap, rules)
    primary = result.primary
    assert primary is not None and primary.role == ROLE_PRIMARY
    # 应用层已有 D 级证据时，主机层 I 级命中降级为症状
    o01 = [finding for finding in result.findings if finding.fault_type_id == "O01"]
    assert o01 and o01[0].role == ROLE_SYMPTOM


def test_unknowns_are_reported_not_silently_dropped():
    rules = load_packs()
    result = diagnose(Snapshot(), rules)
    assert result.findings == []
    assert result.unknowns
    assert result.missing_fields


def test_probe_records_adapter_builds_expected_fields():
    records = {
        "ev-svc": {"payload": json.dumps({
            "operation": "services", "data_source": "probe_target",
            "collected_at": "2026-12-11T00:00:00Z", "evidence_id": "ev-svc",
            "payload": {"service": "localapp", "state": "stopped"},
        })},
        "ev-port": {"payload": json.dumps({
            "operation": "ports", "data_source": "probe_target",
            "collected_at": "2026-12-11T00:00:01Z", "evidence_id": "ev-port",
            "payload": {"local_port": 7063, "ports": []},
        })},
        "ev-dep": {"payload": json.dumps({
            "operation": "dependency_probe", "data_source": "probe_target",
            "collected_at": "2026-12-11T00:00:02Z", "evidence_id": "ev-dep",
            "payload": {"dependency": "downstream", "tcp": "failed",
                        "tcp_error": "ConnectionRefusedError"},
        })},
        "ev-log": {"payload": json.dumps({
            "operation": "text_logs", "data_source": "probe_target",
            "collected_at": "2026-12-11T00:00:03Z", "evidence_id": "ev-log",
            "payload": {"service": "localapp", "lines": ["process exited with code 1"]},
        })},
    }
    snap = facts_from_records(records)
    assert snap.value("h.service.state{localapp}") == "stopped"
    assert snap.value("h.service.state{default}") == "stopped"
    assert snap.value("h.port.listening{7063}") is False
    assert snap.value("p.dep.tcp{downstream}") == "failed"
    assert snap.value("p.dep.any_tcp_failed") is True
    assert "Refused" in snap.value("p.tcp.error")
    assert "exited" in snap.value("l.evidence.text")


def test_texts_keep_all_evidence_ids():
    facts = facts_from_texts([("ev-1", "a"), ("ev-2", "b")])
    assert facts[0].evidence_ids == ("ev-1", "ev-2")
    assert facts[0].value == "a\nb"


def test_docker_adapter_aggregates_flags():
    snap = facts_from_docker([
        {"name": "redis", "state": "running", "exit_code": 0, "oom_killed": False,
         "restart_count": 0, "health": "healthy"},
        {"name": "worker", "state": "exited", "exit_code": 137, "oom_killed": True,
         "restart_count": 4},
    ])
    assert snap.value("k.container.oom_killed.any") is True
    assert snap.value("k.container.state.any") == "running"
    assert snap.value("k.container.oom_killed{worker}") is True
    assert snap.value("k.container.restart_delta_10m")["samples"][0][1] == 4.0
