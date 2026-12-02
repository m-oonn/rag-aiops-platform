"""长期记忆：存储隔离 + RAGService 召回/写入链路。

覆盖三件事：
1. `LongTermMemoryStore` 按 user_id 过滤，不同用户互不可见；
2. `MemorySystem.add_long_term_memory` / `retrieve_long_term_memory` 真读写；
3. `RAGService.query` 在 `enable_long_term` 为真时召回并拼进上下文，
   结束后把这一轮问答写回去；没有 user_id 时不召回也不串用户。
"""

import json
import shutil
import uuid
from pathlib import Path

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from src.database import long_term_memory_store as store_module
from src.database.long_term_memory_store import LongTermMemoryStore
from src.services.memory_service import MemorySystem
from src.services.rag_service import RAGService


@pytest.fixture
def memory_dir(monkeypatch):
    """把长期记忆落到每个用例自己的目录，并清掉单例，避免互相污染。

    不用 pytest 的 tmp_path / tempfile.mkdtemp：本机的临时目录会报
    「could not create numbered dir with prefix pytest-」，而 mkdtemp 建出来的目录
    继承不了写权限（本机 tests/ 上有一条 Everyone 的删除拒绝 ACE）。
    所以用 uuid 直接在 data/ 下建目录：data/ 已被 .gitignore 忽略。
    """
    target = Path(__file__).resolve().parent.parent / "data" / f"ltsm-{uuid.uuid4().hex[:12]}"
    target.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(store_module, "_memory_dir", lambda: target)
    monkeypatch.setattr(LongTermMemoryStore, "_instance", None)
    yield target
    monkeypatch.setattr(LongTermMemoryStore, "_instance", None)
    shutil.rmtree(target, ignore_errors=True)


# ── 存储层 ──────────────────────────────────────────


def test_store_persists_and_filters_by_user(memory_dir):
    store = LongTermMemoryStore()
    assert store.add("u1", "用户偏好用中文回答", [1.0, 0.0, 0.0], "2026-01-01")
    assert store.add("u2", "用户是运维工程师", [0.0, 1.0, 0.0], "2026-01-02")
    assert store.size() == 2

    hits = store.search([1.0, 0.0, 0.0], top_k=5, user_id="u1")
    assert [h["text"] for h in hits] == ["用户偏好用中文回答"]

    hits = store.search([1.0, 0.0, 0.0], top_k=5, user_id="u2")
    assert [h["text"] for h in hits] == ["用户是运维工程师"]

    # 落盘后可重新加载
    LongTermMemoryStore._instance = None
    reloaded = LongTermMemoryStore()
    assert reloaded.size() == 2
    assert reloaded.search([0.0, 1.0, 0.0], top_k=1, user_id="u2")[0]["text"] == "用户是运维工程师"


def test_store_rejects_empty_input(memory_dir):
    store = LongTermMemoryStore()
    assert store.add("", "text", [1.0]) is False
    assert store.add("u1", "", [1.0]) is False
    assert store.add("u1", "text", []) is False
    assert store.size() == 0


def test_store_search_without_user_id_sees_all(memory_dir):
    store = LongTermMemoryStore()
    store.add("u1", "a", [1.0, 0.0])
    store.add("u2", "b", [0.9, 0.1])
    assert store.size() == 2
    hits = store.search([1.0, 0.0], top_k=10)
    assert len(hits) == 2
    assert hits[0]["score"] >= hits[1]["score"]


def test_store_zero_vector_returns_nothing(memory_dir):
    store = LongTermMemoryStore()
    store.add("u1", "a", [1.0, 0.0])
    assert store.search([0.0, 0.0], top_k=5) == []
    assert store.search([1.0, 0.0], top_k=0) == []


# ── MemorySystem ────────────────────────────────────


def test_memory_system_long_term_roundtrip(memory_dir):
    memory = MemorySystem()
    assert memory.add_long_term_memory("u1", "用户叫小王", [1.0, 0.0]) is True
    hits = memory.retrieve_long_term_memory([1.0, 0.0], top_k=3, user_id="u1")
    assert hits[0]["text"] == "用户叫小王"
    assert memory.retrieve_long_term_memory([1.0, 0.0], top_k=3, user_id="other") == []


@pytest.mark.asyncio
async def test_recall_returns_prompt_ready_text(memory_dir):
    memory = MemorySystem()
    memory.add_long_term_memory("u1", "用户叫小王", [1.0, 0.0])
    fake_embedding = MagicMock()
    fake_embedding.embed_query.return_value = [1.0, 0.0]
    with patch("src.embedding.get_embedding_service", return_value=fake_embedding):
        text = await memory.recall("u1", "我叫什么")
    assert text == "- 用户叫小王"


@pytest.mark.asyncio
async def test_recall_is_empty_on_embedding_failure(memory_dir):
    memory = MemorySystem()
    fake_embedding = MagicMock()
    fake_embedding.embed_query.side_effect = RuntimeError("boom")
    with patch("src.embedding.get_embedding_service", return_value=fake_embedding):
        assert await memory.recall("u1", "任意问题") == ""


# ── RAGService 链路 ─────────────────────────────────


def _make_service(intent="chat"):
    service = RAGService.__new__(RAGService)
    service.retriever = MagicMock()
    service.llm_client = MagicMock()
    service.reranker = MagicMock()
    service.memory = MagicMock()
    service.analyzer = MagicMock()
    service.memory.recall = AsyncMock(return_value="")
    service.memory.remember_turn = AsyncMock(return_value=True)
    service.memory.get_short_term_memory.return_value = []
    service.llm_client.generate_general_response.return_value = "回答"
    service.llm_client.generate_response_with_metrics.return_value = ("回答", 0.1, 1.0)
    service.retriever.retrieve.return_value = []
    service.analyzer.analyze.return_value = {
        "intent": intent, "is_multi_hop": False, "sub_queries": [], "reason": "test"
    }
    return service


def _config(enable_long_term):
    return {"memory_config": {"enable_short_term": True, "enable_long_term": enable_long_term}}


@pytest.mark.asyncio
async def test_query_recalls_and_injects_long_term_memory(memory_dir):
    service = _make_service("chat")
    service.memory.recall = AsyncMock(return_value="- 用户叫小王")
    captured = {}

    def fake_general(query, context, model=None, temperature=None):
        captured["context"] = context
        return "你好，小王"

    service.llm_client.generate_general_response.side_effect = fake_general

    result = await service.query("我叫什么", assistant_config=_config(True), user_id="u1")

    service.memory.recall.assert_awaited_once_with("u1", "我叫什么")
    assert "长期记忆" in captured["context"]
    assert "用户叫小王" in captured["context"]
    assert result["answer"] == "你好，小王"
    service.memory.remember_turn.assert_awaited_once()


@pytest.mark.asyncio
async def test_query_skips_long_term_when_disabled(memory_dir):
    service = _make_service("chat")
    result = await service.query("你好", assistant_config=_config(False), user_id="u1")

    service.memory.recall.assert_not_awaited()
    service.memory.remember_turn.assert_not_awaited()
    assert result["answer"] == "回答"


@pytest.mark.asyncio
async def test_query_without_user_id_does_not_recall_or_write(memory_dir):
    service = _make_service("chat")
    result = await service.query("你好", assistant_config=_config(True))

    service.memory.recall.assert_not_awaited()
    service.memory.remember_turn.assert_not_awaited()
    assert result["answer"] == "回答"


@pytest.mark.asyncio
async def test_rag_path_receives_long_term_context(memory_dir):
    service = _make_service("knowledge")
    service.memory.recall = AsyncMock(return_value="- 用户叫小王")
    service.llm_client.generate_response_with_metrics.return_value = ("RAG 回答", 0.1, 1.0)
    captured = {}

    original = service._single_hop_query

    def spy(*args, **kwargs):
        captured["history_str"] = kwargs.get("history_str", args[2] if len(args) > 2 else "")
        return {"query": args[0], "answer": "RAG 回答", "source_documents": []}

    service._single_hop_query = spy
    try:
        await service.query("查一下", kb_ids=[1], assistant_config=_config(True), user_id="u1")
    finally:
        service._single_hop_query = original

    assert "长期记忆" in captured["history_str"]
    assert "用户叫小王" in captured["history_str"]


@pytest.mark.asyncio
async def test_remember_turn_failure_does_not_break_answer(memory_dir):
    service = _make_service("chat")
    service.memory.remember_turn = AsyncMock(side_effect=RuntimeError("db down"))

    result = await service.query("你好", assistant_config=_config(True), user_id="u1")

    assert result["answer"] == "回答"
