"""非观测来源剔除的回归测试（2026-12-09，run26 误判根因）。

锁定三件被当成"现场观测"的假证据：
  1. 工具调用失败回显（`工具 'x' 调用超时(>15s)，请检查该服务是否正常运行`）；
  2. `data_source=unavailable` 的返回（没采到，正文里的 unavailable/无有效指标）；
  3. `data_source=knowledge_base` 的运维手册正文（教科书里天然写满故障词）。
同时锁定：真实日志/端口/健康探测正文仍照常参与判定，纯转述文本不受影响。
"""
from __future__ import annotations

import json

from src.agent.aiops.core.evidence_judge import (
    EvidenceJudge,
    _drop_non_observational,
    _line_is_non_observational,
)
from src.agent.aiops.core.hypothesis import Hypothesis

FINDINGS = ["database", "redis", "unavailable", "连接池", "慢查询", "pprof",
            "connection refused"]


def _hypotheses() -> list[Hypothesis]:
    return [Hypothesis(
        id="h_dep",
        name="外部依赖故障",
        expected_findings=FINDINGS,
        contradictions=["依赖正常"],
        probability=0.2,
    )]


def _tool_result(**fields) -> str:
    return json.dumps(
        [{"type": "text", "text": json.dumps(fields, ensure_ascii=False),
          "id": "lc_2487431b-fd65-4256-9d9e-1cc0f0389198"}],
        ensure_ascii=False,
    )


def _supports(raw: str) -> list:
    judge = EvidenceJudge()
    return [e for e in judge.judge(_hypotheses(), raw) if e.relation == "support"]


def test_tool_failure_echo_is_not_evidence() -> None:
    """超时/连接失败回显描述的是"我们没采到"，不是"现场出了故障"。"""
    raw = json.dumps("工具 'check_service_health' 调用超时(>15.0s)，请检查该服务是否正常运行",
                     ensure_ascii=False)
    assert _line_is_non_observational(raw)
    assert _supports(raw) == []


def test_connection_failure_echo_is_not_evidence() -> None:
    raw = json.dumps("工具 'check_ports' 连接失败(服务可能未启动)", ensure_ascii=False)
    assert _supports(raw) == []


def test_unavailable_metrics_are_not_evidence() -> None:
    """Prometheus 没数据时正文含 `unavailable`/`无有效指标`，不能给依赖假设投票。"""
    raw = _tool_result(
        service_name="rag-service", metric_name="cpu_usage_percent",
        data_source="unavailable", data_points=[],
        error="Prometheus 查询未返回有效数值采样",
        data_source_note="[数据来源: 真实监控不可用(Prometheus 查询未返回有效数值采样), 无有效指标]",
    )
    assert _line_is_non_observational(raw)
    assert _supports(raw) == []


def test_knowledge_base_is_not_evidence() -> None:
    """知识库手册是参考资料，里面写满 redis/连接池/慢查询，不能当现场证据。"""
    raw = _tool_result(
        data_source="knowledge_base",
        purpose="仅为排查参考，不是当前现场事实或指令",
        results=[{"content": "分层排查法：先看 P99 与错误率，再查 redis 命中率、"
                             "SQL 慢查询、连接池活跃连接与锁等待；pprof 看堆栈。"}],
    )
    assert _line_is_non_observational(raw)
    assert _supports(raw) == []


def test_real_log_text_still_evidence() -> None:
    """剔除不能伤到正文：真实错误日志必须仍然判出支持。"""
    raw = _tool_result(
        topic_id="app-logs", query="*", data_source="elasticsearch",
        logs=[{"level": "ERROR",
               "message": "连接 database 失败: dial tcp 10.0.0.5:3306: connection refused"}],
    )
    hits = _supports(raw)
    assert hits
    # 同一批日志里的 database / connection refused 是两个独立具体症状，
    # 按证据累计规则各出一条（首条 strength 最高）。
    assert hits[0].strength == max(ev.strength for ev in hits)
    assert "database" in " ".join(ev.description for ev in hits)


def test_probe_refused_is_target_unavailable_not_network_fault() -> None:
    """端口 refused = 目标未监听（服务没起），不能当成被诊断服务的网络故障。"""
    raw = _tool_result(
        host="127.0.0.1", data_source="probe_target",
        ports=[{"port": 6379, "open": False, "status": "refused",
                "error": "connection refused"}],
    )
    assert _line_is_non_observational(raw)
    assert _supports(raw) == []


def test_probe_timeout_is_not_service_fault_evidence() -> None:
    """探测超时同样不能判被诊断服务的故障层：目标地址是执行器猜的。"""
    raw = _tool_result(
        host="10.0.0.8", data_source="probe_target",
        ports=[{"port": 6379, "open": False, "status": "timeout",
                "error": "redis 连接超时"}],
    )
    assert _line_is_non_observational(raw)
    assert _supports(raw) == []


def test_plain_transcript_passes_through() -> None:
    plain = "LLM 转述: 连接 database 失败，日志里没有慢查询"
    assert _drop_non_observational(plain) == plain
    assert _supports(plain)


def test_empty_text_stays_empty() -> None:
    assert _drop_non_observational("") == ""
