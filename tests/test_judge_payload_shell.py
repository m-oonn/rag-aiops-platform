"""第 2 项的回归测试：原始工具返回的结构清洗。

锁定三件真实污染（web-844ed79e 场景）：
  1. `search_log` 的查询回显不能被当成现场证据；
  2. 调用 ID 的 UUID 片段不能命中基础设施裸词 `fd`；
  3. 键名 `endpoint` 不能命中服务接口假设。
同时锁定：真实日志正文仍能被裁判读到，纯转述文本原样通过。
"""
from __future__ import annotations

import json

from src.agent.aiops.core.evidence_judge import EvidenceJudge, _strip_payload_shell
from src.agent.aiops.core.hypothesis import Hypothesis

FINDINGS = [
    "database", "redis", "connection refused", "connection reset",
    "503", "5xx", "endpoint", "fd",
]


def _hypotheses() -> list[Hypothesis]:
    return [Hypothesis(
        id="h_dep",
        name="外部依赖故障",
        expected_findings=FINDINGS,
        contradictions=["依赖正常"],
        probability=0.2,
    )]


def _tool_result(**fields) -> str:
    """复刻 MCP 工具返回的真实形态：外层 text 包装 + 内层 JSON 字符串。"""
    return json.dumps(
        [{"type": "text", "text": json.dumps(fields, ensure_ascii=False),
          "id": "lc_2487431b-fd65-4256-9d9e-1cc0f0389198"}],
        ensure_ascii=False,
    )


def test_query_echo_is_not_evidence() -> None:
    raw = _tool_result(topic_id="order-service-logs", query="database OR redis OR connection reset",
                       total=0, logs=[], message="成功查询 0 条日志")
    judge = EvidenceJudge()
    hits = [e for e in judge.judge(_hypotheses(), raw) if e.relation == "support"]
    assert hits == []


def test_call_id_uuid_is_not_evidence() -> None:
    raw = _tool_result(topic_id="t", query="*", total=0, logs=[], message="ok")
    assert "fd" not in _strip_payload_shell(raw)


def test_key_names_are_not_evidence() -> None:
    raw = _tool_result(endpoint="http://127.0.0.1:6988/health", reachable=True)
    judge = EvidenceJudge()
    assert [e for e in judge.judge(_hypotheses(), raw) if e.relation == "support"] == []


def test_real_log_text_is_still_evidence() -> None:
    """剥壳不能伤到正文：真实错误日志必须仍然判出支持。"""
    raw = _tool_result(
        topic_id="app-logs",
        query="*",
        logs=[{"level": "ERROR",
               "message": "连接 database 失败: dial tcp 10.0.0.5:3306: connection refused"}],
    )
    judge = EvidenceJudge()
    hits = [e for e in judge.judge(_hypotheses(), raw) if e.relation == "support"]
    assert hits
    # 同批日志里 database 与 connection refused 是两个独立具体症状，
    # 会按证据累计规则各出一条，首条强度最高。
    assert hits[0].strength == max(e.strength for e in hits)
    assert "database" in " ".join(e.description for e in hits)


def test_plain_transcript_passes_through() -> None:
    plain = "LLM 转述: 连接 database 失败，connection refused"
    assert _strip_payload_shell(plain) == plain
    judge = EvidenceJudge()
    assert [e for e in judge.judge(_hypotheses(), plain) if e.relation == "support"]


def test_truncated_payload_falls_back_to_key_stripping() -> None:
    """整块 JSON 解析不了时，仍要删掉查询回显与键名，且不因解析失败而抛错。

    截断串走的是正则兜底：`query` 的键值对删掉，剩余键名（`topic_id`/`logs`）也删掉——
    键名会命中假设的裸词（`endpoint`、`fd` 就是这么来的），值本身才是现场内容。
    """
    truncated = '{"topic_id": "x", "query": "database OR redis", "logs": [{"messa'
    cleaned = _strip_payload_shell(truncated)
    assert '"query"' not in cleaned
    assert "database OR redis" not in cleaned
    assert "topic_id" not in cleaned
    assert "logs" not in cleaned
    assert '"x"' in cleaned  # 值保留，不做二次破坏
    assert "messa" in cleaned
