"""问答接口的相关性门槛：低分片段不得进入来源与上下文。

2026-11-24 现场记录（runtime/ops-rag-aiops-20261124/rag-live.json）：
真实可答问题的 5 条来源得分 0.489~0.742；手册中根本不存在的提问返回
5 条来源，得分 0.188~0.253，最高 0.253。改动前这两批都会原样进入
source_documents。本文件锁定「低分不落地」这一行为。
"""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.models.vector import SearchResult
from src.services.rag_service import RAGService, _filter_relevant
from src.settings import settings


def _result(ident, score, text=None):
    return SearchResult(
        id=ident,
        score=score,
        text=text or f"片段 {ident}",
        metadata={"filename": "01-downstream-connectivity.pdf", "page": 1},
    )


# 来自 11-24 真实运行的两个批次（顺序即接口返回顺序）
ANSWERABLE = [0.7423, 0.6990, 0.5960, 0.4893, 0.5870]
UNRELATED = [0.2431, 0.2079, 0.2313, 0.2530, 0.1875]


def _service(results):
    service = RAGService.__new__(RAGService)
    service.retriever = MagicMock()
    service.retriever.retrieve.return_value = list(results)
    service.reranker = MagicMock()
    service.reranker.rerank.side_effect = lambda query, documents: list(documents)
    service.llm_client = MagicMock()
    service.llm_client.generate_response_with_metrics.return_value = ("回答", 0.1, 1.0)
    service.llm_client.generate_response.return_value = "回答"
    return service


def _capture_context(service):
    """取出发给模型的全部文本参数，用于断言低分片段没有进提示词。"""
    calls = service.llm_client.generate_response_with_metrics.call_args or \
        service.llm_client.generate_response.call_args
    return "\n".join(str(arg) for arg in calls[0])


def test_threshold_sits_in_the_gap_between_the_two_recorded_batches():
    """0.30 必须落在「可答最低分」与「无关最高分」之间。"""
    assert max(UNRELATED) < settings.RAG_CHAT_MIN_SCORE < min(ANSWERABLE)


def test_unrelated_question_returns_no_sources_and_no_context(monkeypatch):
    """问手册里没有的内容时，不得把 5 条低分片段当作来源交出。"""
    monkeypatch.setattr(settings, "ENABLE_RERANK", True)
    service = _service([_result(f"c{i}", s) for i, s in enumerate(UNRELATED)])

    result = service._single_hop_query("月球背面的地下基地建成于哪一年？", top_k=5, kb_ids=[1])

    assert result["source_documents"] == []
    context = _capture_context(service)
    assert "片段 c0" not in context
    assert "片段 c3" not in context


def test_answerable_question_keeps_all_sources(monkeypatch):
    """阈值不能误伤正常问答：真实命中批次应完整保留。"""
    monkeypatch.setattr(settings, "ENABLE_RERANK", True)
    service = _service([_result(f"k{i}", s) for i, s in enumerate(ANSWERABLE)])

    result = service._single_hop_query("连接拒绝时怎样核对监听端口和 PID？", top_k=5, kb_ids=[1])

    assert [doc["score"] for doc in result["source_documents"]] == ANSWERABLE


def test_boundary_score_is_kept_and_just_below_is_dropped(monkeypatch):
    """门槛边界：等于阈值的保留，略低于阈值的丢弃。"""
    monkeypatch.setattr(settings, "ENABLE_RERANK", True)
    threshold = settings.RAG_CHAT_MIN_SCORE
    service = _service(
        [_result("keep", threshold), _result("drop", threshold - 0.001)]
    )

    result = service._single_hop_query("问题", top_k=5, kb_ids=[1])

    assert [doc["id"] for doc in result["source_documents"]] == ["keep"]


def test_multi_hop_also_gates_merged_results(monkeypatch):
    """多跳合并后的结果同样要过门槛，低分子查询不能进入最终来源。"""
    monkeypatch.setattr(settings, "ENABLE_RERANK", True)
    service = _service([])
    service.retriever.retrieve.side_effect = [
        [_result("good", 0.61)],
        [_result("weak", 0.21)],
    ]

    result = service._multi_hop_query("问题", ["子问题一", "子问题二"], top_k=5, kb_ids=[1])

    assert [doc["id"] for doc in result["source_documents"]] == ["good"]
    context = _capture_context(service)
    assert "片段 weak" not in context


def test_multi_hop_keeps_only_gated_fragments_in_every_step_context(monkeypatch):
    """被门槛挡掉的片段不得以「某一跳的上下文」身份进入提示词。

    改动前逐跳结果是边检索边拼进 accumulated_context 的，门槛只过滤了
    source_documents 与「最终检索结果」段，模型仍能读到低分原文。
    """
    monkeypatch.setattr(settings, "ENABLE_RERANK", True)
    service = _service([])
    service.retriever.retrieve.side_effect = [
        [_result("good", 0.61), _result("weak-in-step-one", 0.11)],
        [_result("also-good", 0.55), _result("weak-in-step-two", 0.09)],
    ]

    result = service._multi_hop_query("问题", ["子问题一", "子问题二"], top_k=5, kb_ids=[1])

    assert [doc["id"] for doc in result["source_documents"]] == ["good", "also-good"]
    context = _capture_context(service)
    assert "片段 weak-in-step-one" not in context
    assert "片段 weak-in-step-two" not in context
    # 达标的片段仍要保留在逐跳上下文里，供模型串联推理。
    assert "--- Step 1 Context ---" in context
    assert "片段 good" in context
    assert "片段 also-good" in context


def test_filter_relevant_drops_unscored_results():
    """无评分结果不能当作来源：判不了相关性就不该进 source_documents。

    与 MCP 知识库工具口径一致（`r.score is not None and r.score >= 门槛`）。
    """
    results = [SimpleNamespace(id="a", score=None), SimpleNamespace(id="b", score=None)]
    assert _filter_relevant(results, "test") == []


def test_gate_uses_its_own_threshold_not_the_mcp_one(monkeypatch):
    """MCP 的 0.10 与问答接口的 0.30 是两个口径，不能互相顶替。"""
    monkeypatch.setattr(settings, "RAG_MIN_SCORE", 0.9)
    service = _service([_result("k", 0.74)])

    result = service._single_hop_query("问题", top_k=5, kb_ids=[1])

    assert [doc["id"] for doc in result["source_documents"]] == ["k"]
