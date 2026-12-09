"""RAG 问答链路不得阻塞事件循环（2026-12-09 回归）。

现场：一次知识库问答 POST /api/v1/chat/ 挂 192s，期间 /api/v1/health 与
/api/v1/auth/me 全部超时。原因是 RAGService.query() 虽然声明为 async，
内部走的却是同步调用（Redis 读历史、LLM 意图分类、Milvus 检索、DashScope
重排、LLM 生成），全部在事件循环线程里阻塞。

修复后这些同步段统一丢进线程池（asyncio.to_thread）。本测试用一个同步
sleep 冒充真实阻塞调用，同时跑一个 10ms 心跳，断言心跳没有断流——
如果哪天有人把某条路径改回直接调用，心跳会出现与 sleep 等长的空档。
"""

import asyncio
import time
from unittest.mock import MagicMock

import pytest

from src.services.rag_service import RAGService

# 冒充一次阻塞调用的时长；心跳间隔 10ms，阈值取 sleep 的一半，
# 既留足调度抖动余量，又能可靠抓住"整个调用期都在阻塞"的情况。
BLOCK_SECONDS = 0.3
MAX_ALLOWED_GAP = BLOCK_SECONDS / 2


def _blocking_return(value):
    """返回一个会同步阻塞的 side_effect，模拟真实 IO。"""

    def _inner(*args, **kwargs):
        time.sleep(BLOCK_SECONDS)
        return value

    return _inner


def _make_service(intent="chat"):
    service = RAGService.__new__(RAGService)
    service.retriever = MagicMock()
    service.llm_client = MagicMock()
    service.reranker = MagicMock()
    service.memory = MagicMock()
    service.analyzer = MagicMock()

    service.memory.get_short_term_memory.return_value = []
    service.memory.recall = MagicMock(return_value="")
    service.llm_client.generate_general_response.side_effect = _blocking_return("回答")
    service.llm_client.generate_response_with_metrics.side_effect = _blocking_return(
        ("回答", 0.1, 1.0)
    )
    service.retriever.retrieve.return_value = []
    service.analyzer.analyze.side_effect = _blocking_return(
        {"intent": intent, "is_multi_hop": False, "sub_queries": [], "reason": "test"}
    )
    return service


async def _max_event_loop_gap(duration):
    """采样事件循环心跳，返回最长空档（秒）。"""
    stamps = []
    deadline = time.monotonic() + duration
    while time.monotonic() < deadline:
        stamps.append(time.monotonic())
        await asyncio.sleep(0.01)
    if len(stamps) < 2:
        return float("inf")
    return max(b - a for a, b in zip(stamps, stamps[1:]))


async def _assert_loop_stays_responsive(coro, duration=BLOCK_SECONDS + 0.1):
    query_task = asyncio.create_task(coro)
    gap = await _max_event_loop_gap(duration)
    result = await query_task
    assert gap < MAX_ALLOWED_GAP, (
        f"事件循环被阻塞了 {gap * 1000:.0f}ms（阈值 {MAX_ALLOWED_GAP * 1000:.0f}ms），"
        f"说明 RAG 链路里还有同步调用没有丢进线程池"
    )
    return result


@pytest.mark.asyncio
async def test_general_chat_does_not_block_event_loop():
    """chat 意图走 General Chat，LLM 同步生成期间事件循环应保持可调度。"""
    service = _make_service(intent="chat")

    result = await _assert_loop_stays_responsive(service.query("你好"))

    assert result["answer"] == "回答"


@pytest.mark.asyncio
async def test_rag_path_does_not_block_event_loop():
    """knowledge 意图 + 有 KB 走 RAG，检索与生成期间事件循环应保持可调度。"""
    service = _make_service(intent="knowledge")

    result = await _assert_loop_stays_responsive(
        service.query("这套系统支持哪些部署方式", kb_ids=[1])
    )

    assert result["answer"] == "回答"


@pytest.mark.asyncio
async def test_intent_analysis_does_not_block_event_loop():
    """规则未命中时的 LLM 意图分类同样是同步 HTTP，不得占用事件循环。"""
    service = _make_service(intent="chat")

    # 不含问候/故障关键词，强制走 LLM 分类那条分支。
    result = await _assert_loop_stays_responsive(
        service.query("这套系统支持哪些部署方式")
    )

    service.analyzer.analyze.assert_called_once()
    assert result["answer"] == "回答"


@pytest.mark.asyncio
async def test_short_term_memory_read_does_not_block_event_loop():
    """Redis 读历史是同步阻塞调用，不能挡在事件循环上。"""
    service = _make_service(intent="chat")
    service.memory.get_short_term_memory.side_effect = _blocking_return([])

    await _assert_loop_stays_responsive(service.query("你好"))

    service.memory.get_short_term_memory.assert_called_once()
