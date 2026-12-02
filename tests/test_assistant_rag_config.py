"""助手 rag_config 必须真正生效：检索条数与重排开关不再只看全局设置。

改动前 `src/api/routers/chat.py` 把 `assistant.rag_config` 塞进了
`assistant_config`，但 `RAGService.query()` 从不读它，三条检索路径都硬编码
`settings.ENABLE_RERANK`，助手页保存的「检索数量」对实际检索毫无影响。
本文件锁定「请求 > 助手配置 > 全局默认」这条回退顺序。
"""

from unittest.mock import MagicMock

import pytest

from src.models.vector import SearchResult
from src.services.rag_service import DEFAULT_TOP_K, RAGService, _resolve_top_k
from src.settings import settings


def _result(ident, score=0.6):
    return SearchResult(
        id=ident,
        score=score,
        text=f"片段 {ident}",
        metadata={"filename": "handbook.pdf", "page": 1},
    )


def _service(results=None, intent="knowledge", is_multi_hop=False, sub_queries=None):
    service = RAGService.__new__(RAGService)
    service.retriever = MagicMock()
    service.retriever.retrieve.return_value = list(results or [_result("a")])
    service.reranker = MagicMock()
    service.reranker.rerank.side_effect = lambda query, documents: list(documents)
    service.llm_client = MagicMock()
    service.llm_client.generate_response_with_metrics.return_value = ("回答", 0.1, 1.0)
    service.llm_client.generate_response.return_value = "回答"
    service.memory = MagicMock()
    service.memory.get_short_term_memory.return_value = []
    service.analyzer = MagicMock()
    service.analyzer.analyze.return_value = {
        "intent": intent,
        "is_multi_hop": is_multi_hop,
        "sub_queries": sub_queries or [],
        "reason": "test",
    }
    return service


# ── 纯函数：回退顺序 ──

def test_request_value_wins_over_assistant_config():
    assert _resolve_top_k(7, {"top_k": 3}) == 7


def test_assistant_config_used_when_request_omitted():
    assert _resolve_top_k(None, {"top_k": 3}) == 3


def test_global_default_when_neither_side_gives_one():
    assert _resolve_top_k(None, {}) == DEFAULT_TOP_K
    assert _resolve_top_k(None, {"top_k": None}) == DEFAULT_TOP_K


@pytest.mark.parametrize("bad", [0, -1, "abc", "", [], {}])
def test_invalid_assistant_values_fall_back_instead_of_crashing(bad):
    assert _resolve_top_k(None, {"top_k": bad}) == DEFAULT_TOP_K


def test_out_of_range_values_are_clamped_to_the_field_limits():
    assert _resolve_top_k(None, {"top_k": 999}) == 50
    assert _resolve_top_k(999, {}) == 50


def test_string_number_from_json_is_accepted():
    """助手配置来自 JSON 列，历史数据里 top_k 可能是字符串。"""
    assert _resolve_top_k(None, {"top_k": "4"}) == 4


# ── 主链路：请求没给 top_k 时助手配置真的影响检索 ──

@pytest.mark.asyncio
async def test_retriever_is_called_with_assistant_top_k(monkeypatch):
    monkeypatch.setattr(settings, "ENABLE_RERANK", False)
    service = _service()

    await service.query(
        "连接拒绝时怎样核对监听端口？",
        top_k=None,
        kb_ids=[1],
        assistant_config={"rag_config": {"top_k": 3, "enable_rerank": False}},
    )

    assert service.retriever.retrieve.call_args.kwargs["top_k"] == 3


@pytest.mark.asyncio
async def test_request_top_k_overrides_assistant_config_on_the_real_path(monkeypatch):
    monkeypatch.setattr(settings, "ENABLE_RERANK", False)
    service = _service()

    await service.query(
        "连接拒绝时怎样核对监听端口？",
        top_k=9,
        kb_ids=[1],
        assistant_config={"rag_config": {"top_k": 3, "enable_rerank": False}},
    )

    assert service.retriever.retrieve.call_args.kwargs["top_k"] == 9


# ── 重排开关：助手配置优先于全局设置 ──

@pytest.mark.asyncio
async def test_assistant_can_switch_rerank_off_while_globally_on(monkeypatch):
    monkeypatch.setattr(settings, "ENABLE_RERANK", True)
    service = _service([_result("a")])

    await service.query(
        "问题",
        kb_ids=[1],
        assistant_config={"rag_config": {"top_k": 5, "enable_rerank": False}},
    )

    service.reranker.rerank.assert_not_called()


@pytest.mark.asyncio
async def test_assistant_can_switch_rerank_on_while_globally_off(monkeypatch):
    monkeypatch.setattr(settings, "ENABLE_RERANK", False)
    service = _service([_result("a")])

    await service.query(
        "问题",
        kb_ids=[1],
        assistant_config={"rag_config": {"top_k": 5, "enable_rerank": True}},
    )

    service.reranker.rerank.assert_called_once()


@pytest.mark.asyncio
async def test_missing_enable_rerank_falls_back_to_global_switch(monkeypatch):
    monkeypatch.setattr(settings, "ENABLE_RERANK", True)
    service = _service([_result("a")])

    await service.query("问题", kb_ids=[1], assistant_config={"rag_config": {"top_k": 5}})

    service.reranker.rerank.assert_called_once()


@pytest.mark.asyncio
async def test_multi_hop_respects_assistant_rerank_off(monkeypatch):
    """多跳路径也要读助手配置：改动前 `_multi_hop_query` 只认全局开关。"""
    monkeypatch.setattr(settings, "ENABLE_RERANK", True)
    monkeypatch.setattr(settings, "ENABLE_MULTI_HOP", True)
    service = _service([_result("a")], is_multi_hop=True, sub_queries=["子问题一", "子问题二"])

    await service.query(
        "问题",
        kb_ids=[1],
        assistant_config={"rag_config": {"top_k": 5, "enable_rerank": False}},
    )

    service.reranker.rerank.assert_not_called()


@pytest.mark.asyncio
async def test_no_assistant_config_keeps_previous_behaviour(monkeypatch):
    """没有助手（如裸 /query 接口）时行为不变：全局开关 + 请求的 top_k。"""
    monkeypatch.setattr(settings, "ENABLE_RERANK", True)
    service = _service([_result("a")])

    await service.query("问题", top_k=2, kb_ids=[1], assistant_config=None)

    service.reranker.rerank.assert_called_once()
    assert service.retriever.retrieve.call_args.kwargs["top_k"] == 4  # top_k * 2
