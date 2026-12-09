"""RAG 流式问答：事件顺序与意图分派。

`RAGService.query_stream` 是 `/chat/stream` 的唯一数据源，前端依赖它的
事件顺序做增量渲染：`meta` 先到、检索命中时 `sources` 必须早于首个
`token`、纯聊天不得出现 `sources`。这里锁定这三条。
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.models.vector import SearchResult
from src.services.rag_service import RAGService
from src.settings import settings


def _result(ident, score=0.9):
    return SearchResult(
        id=ident,
        score=score,
        text=f"片段 {ident}",
        metadata={"filename": "manual.pdf", "page": 1},
    )


def _make_service(intent, results=None):
    service = RAGService.__new__(RAGService)
    service.retriever = MagicMock()
    service.retriever.retrieve.return_value = list(results or [])
    service.reranker = MagicMock()
    service.reranker.rerank.side_effect = lambda query, documents: list(documents)
    service.llm_client = MagicMock()
    service.llm_client.generate_response_stream.side_effect = (
        lambda *a, **kw: iter(["RAG", " 回答"])
    )
    service.llm_client.generate_general_response_stream.side_effect = (
        lambda *a, **kw: iter(["闲聊", "回答"])
    )
    service.memory = MagicMock()
    service.memory.get_short_term_memory.return_value = []
    service.analyzer = MagicMock()
    service.analyzer.analyze.return_value = {
        "intent": intent,
        "is_multi_hop": False,
        "sub_queries": [],
        "reason": "test",
    }
    return service


def _collect(service, query_text, kb_ids=None, config=None):
    async def run():
        events = []
        async for kind, payload in service.query_stream(
            query_text, kb_ids=kb_ids, assistant_config=config
        ):
            events.append((kind, payload))
        return events

    return asyncio.run(run())


def test_chat_intent_streams_without_sources(monkeypatch):
    """纯聊天：不检索、不发 sources，只有 token 与 done。"""
    monkeypatch.setattr(settings, "ENABLE_RERANK", False)
    service = _make_service("chat", [_result("a")])

    events = _collect(service, "你好", kb_ids=[1])

    assert events[0][0] == "meta"
    assert [kind for kind, _ in events] == ["meta", "token", "token", "done"]
    service.retriever.retrieve.assert_not_called()
    assert events[-1][1]["answer"] == "闲聊回答"
    assert events[-1][1]["source_documents"] == []


def test_rag_intent_emits_sources_before_first_token(monkeypatch):
    """知识库问答：sources 必须早于首个 token，且来源结构与同步响应同构。"""
    monkeypatch.setattr(settings, "ENABLE_RERANK", False)
    service = _make_service("knowledge", [_result("doc-1", 0.91)])

    events = _collect(service, "系统支持哪些能力", kb_ids=[1])

    kinds = [kind for kind, _ in events]
    assert kinds == ["meta", "sources", "token", "token", "done"]
    documents = events[1][1]
    assert documents[0]["id"] == "doc-1"
    assert set(documents[0]) == {"id", "text", "score", "metadata"}
    assert events[-1][1]["answer"] == "RAG 回答"
    assert events[-1][1]["source_documents"] == documents


def test_rag_intent_falls_back_to_chat_without_kb(monkeypatch):
    """knowledge 意图但没绑知识库：降级为纯聊天，不发 sources。"""
    monkeypatch.setattr(settings, "ENABLE_RERANK", False)
    service = _make_service("knowledge", [_result("a")])

    events = _collect(service, "系统支持哪些能力")

    assert [kind for kind, _ in events] == ["meta", "token", "token", "done"]
    service.llm_client.generate_general_response_stream.assert_called_once()
    service.llm_client.generate_response_stream.assert_not_called()


def test_meta_carries_resolved_intent(monkeypatch):
    """meta 事件带回意图，前端据此决定是否等待 sources。"""
    monkeypatch.setattr(settings, "ENABLE_RERANK", False)
    service = _make_service("chat")

    events = _collect(service, "你好")

    assert events[0][1]["intent"] == "chat"
