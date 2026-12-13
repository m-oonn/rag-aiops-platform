"""AIOps Executor 节点行为测试。

重点验证工具调用性能与正确性：
  - 多个独立工具调用应并发执行，而不是串行。
"""

import asyncio
import json
import time
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.agent.aiops.executor import (
    _forced_search_log,
    _run_single_tool,
    _run_tool_calls,
)
from src.agent.aiops.tool_guards import _reanchor_change_time_window


@pytest.mark.parametrize("result", [
    {"topics": [{"topic_id": "orders-live"}], "task_id": "check-12", "kb_id": 3},
    json.dumps({"topics": [{"topic_id": "orders-live"}], "task_id": "check-12", "kb_id": 3}),
    json.dumps([{"type": "text", "text": json.dumps({"topics": [{"topic_id": "orders-live"}],
        "task_id": "check-12", "kb_id": 3})}]),
    json.dumps({"topic_id": "orders-live"}) + "\n" + json.dumps({"task_id": "check-12", "kb_id": 3}),
])
def test_identifiers_from_actual_mcp_result_encodings(result):
    from src.agent.aiops.executor import _extract_real_identifiers
    identifiers = _extract_real_identifiers([("定位订单日志", result)])
    assert "topic_id = orders-live" in identifiers
    assert "task_id = check-12" in identifiers
    assert "kb_id = 3" in identifiers


def test_identifiers_keep_legacy_text_and_filter_placeholders():
    from src.agent.aiops.executor import _extract_real_identifiers
    result = _extract_real_identifiers([("旧记录", "topic_id = topic-a\ntask_id: task-12"),
        ("占位记录", {"topic_id": "log-topic-example", "kb_id": True})])
    assert "topic_id = topic-a" in result and "task_id = task-12" in result
    assert "log-topic-example" not in result and "kb_id" not in result


def test_log_fallback_rejects_legacy_snapshot_without_query_provenance(tmp_path, monkeypatch):
    from importlib import import_module
    executor = import_module("src.agent.aiops.executor")
    monkeypatch.setattr(executor, "_LOG_CACHE_DIR", str(tmp_path))
    (tmp_path / "orders.json").write_text(json.dumps({"topic_id": "orders", "logs": [
        {"timestamp": "2020-01-01 00:00:00", "message": "old unrelated failure"}]}), encoding="utf-8")
    assert executor._local_log_fallback({"topic_id": "orders", "start_time": 100,
        "end_time": 200, "query": "request_id:current", "limit": 1}) is None


def test_log_fallback_does_not_read_paths_outside_cache(tmp_path, monkeypatch):
    from importlib import import_module
    executor = import_module("src.agent.aiops.executor")
    cache = tmp_path / "cache"
    cache.mkdir()
    monkeypatch.setattr(executor, "_LOG_CACHE_DIR", str(cache))
    (tmp_path / "outside.json").write_text(json.dumps({"logs": [{"message": "private"}]}), encoding="utf-8")
    assert executor._local_log_fallback({"topic_id": "../outside"}) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["offline", "connection", "timeout"])
async def test_loaded_log_service_failure_can_recover_from_matching_snapshot(
        tmp_path, monkeypatch, engine, failure):
    from importlib import import_module
    from sqlalchemy.orm import sessionmaker
    from src.utils.log_cache import write_log_cache
    executor = import_module("src.agent.aiops.executor")
    monkeypatch.setattr(executor, "_LOG_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(executor.run_store, "SessionLocal", sessionmaker(bind=engine))
    args = {"topic_id": "orders-live", "start_time": 100, "end_time": 200, "query": "level:ERROR", "limit": 10}
    write_log_cache(tmp_path, {**args, "data_source": "elasticsearch", "logs": [{"message": "observed"}], "total": 1})
    tool = _make_fake_tool("search_log", 0)
    if failure == "offline":
        tool.ainvoke = AsyncMock(return_value={"data_source": "unavailable", "logs": [], "total": 0})
    else:
        tool.ainvoke = AsyncMock(side_effect=ConnectionError() if failure == "connection" else asyncio.TimeoutError())
    message = await _run_single_tool({"name": "search_log", "id": "cached", "args": args},
        {"search_log": tool}, state={"thread_id": "log-recovery", "user_id": 1})
    assert message.artifact["status"] == "fallback"
    assert "local_cache" in message.content and "observed" in message.content
    assert executor.run_store.list_tool_calls("log-recovery", 1)[0]["status"] == "fallback"


@pytest.mark.asyncio
async def test_forced_log_query_does_not_guess_between_services():
    tool = _make_fake_tool("search_log", 0)
    result = await _forced_search_log({"search_log": tool},
        "  topic_id = topic-a\n  topic_id = topic-b", [],
        state={"thread_id": "ambiguous-service", "user_id": 1})
    assert result == ""
    tool.ainvoke.assert_not_awaited()


@pytest.mark.asyncio
async def test_log_target_selection_survives_guard_and_ledger(engine, monkeypatch):
    from importlib import import_module
    from sqlalchemy.orm import sessionmaker
    executor = import_module("src.agent.aiops.executor")
    monkeypatch.setattr(executor.run_store, "SessionLocal", sessionmaker(bind=engine))
    tool = _make_fake_tool("search_log", 0)
    await _run_single_tool({"id": "selected-topic", "name": "search_log", "args": {"topic_id": "topic-b"}},
        {"search_log": tool}, "  topic_id = topic-a\n  topic_id = topic-b",
        {"thread_id": "selected-log-service", "user_id": 1})
    assert tool.ainvoke.call_args.args[0]["topic_id"] == "topic-b"
    row, = executor.run_store.list_tool_calls("selected-log-service", 1)
    assert row["arguments"]["executed"]["topic_id"] == "topic-b"


@pytest.mark.asyncio
@pytest.mark.parametrize("parallel", [False, True])
async def test_non_autonomous_executor_keeps_actual_tool_failure(monkeypatch, engine, parallel):
    from importlib import import_module
    from types import SimpleNamespace
    from langchain_core.messages import AIMessage
    from sqlalchemy.orm import sessionmaker
    from src.agent.aiops.strategies.investigation import execution_checks

    module = import_module("src.agent.aiops.executor")
    monkeypatch.setattr(module.run_store, "SessionLocal", sessionmaker(bind=engine))
    monkeypatch.setattr(module.settings, "ENABLE_PARALLEL_OBSERVATION", parallel)
    tool = MagicMock()
    tool.name = "search_changes"
    tool.ainvoke = AsyncMock(return_value={"data_source": "unavailable", "changes": [], "total": 0,
                                         "message": "backend offline"})
    monkeypatch.setattr(module, "_get_tools_for_state", AsyncMock(return_value=([tool], None)))
    monkeypatch.setattr(module, "create_agent_llm", lambda **kwargs: SimpleNamespace(bind_tools=lambda _: object()))
    async def respond(_, messages, **kwargs):
        if len(messages) == 2:
            return AIMessage(content="", tool_calls=[{"id": "change-query", "name": tool.name, "args": {}}])
        return AIMessage(content="变更源离线，未完成检查")
    monkeypatch.setattr(module, "ainvoke_with_retry", respond)
    state = {"thread_id": "ordinary-failure", "user_id": 1, "plan": ["[并行] 检查变更", "[并行] 核对发布"]}
    result = await module.executor(state)
    checks = execution_checks(result)
    assert len(checks) == (2 if parallel else 1)
    assert all(row["status"] == "unavailable" for row in checks)
    source = next(row for row in result["evidence_source_availability"] if row["source"] == "changes")
    assert source["status"] == "offline"


@pytest.mark.asyncio
@pytest.mark.parametrize("encoding", ["object", "json", "mcp", "mcp_json"])
@pytest.mark.parametrize("tool_name,payload,status,reason", [
    ("search_changes", {"data_source": "unavailable", "changes": [], "total": 0,
                        "message": "backend offline"}, "unavailable", "backend offline"),
    ("get_document_info", {"error": "document withdrawn"}, "failed", "document withdrawn"),
])
async def test_tool_result_failure_matches_ledger_and_source(
        engine, monkeypatch, encoding, tool_name, payload, status, reason):
    from importlib import import_module
    from sqlalchemy.orm import sessionmaker
    from src.agent.aiops.evidence_sources import source_availability

    executor = import_module("src.agent.aiops.executor")
    monkeypatch.setattr(executor.run_store, "SessionLocal", sessionmaker(bind=engine))
    metric = MagicMock()
    monkeypatch.setattr(executor, "AIOPS_TOOL_CALLS_TOTAL", metric)
    result = payload
    if encoding == "json":
        result = json.dumps(payload)
    elif encoding in {"mcp", "mcp_json"}:
        result = [{"type": "text", "text": json.dumps(payload)}]
        if encoding == "mcp_json":
            result = json.dumps(result)
    tool = MagicMock(name=tool_name)
    tool.name = tool_name
    tool.ainvoke = AsyncMock(return_value=result)
    message = await _run_single_tool({"name": tool_name, "args": {}, "id": "bad-result"},
        {tool_name: tool}, state={"thread_id": "result-contract", "user_id": 1})

    assert message.artifact["status"] == status
    assert reason in message.artifact["reason"]
    row, = executor.run_store.list_tool_calls("result-contract", 1)
    assert row["status"] == status and reason in row["reason"]
    assert json.loads(row["result"]) == json.loads(message.content)
    source = next(s for s in source_availability([tool], [message.artifact]) if s["tools"])
    assert source["status"] != "callable"
    assert metric.labels.call_args.kwargs["result"] == status


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name,payload", [
    ("search_changes", {"data_source": "elasticsearch", "changes": [], "total": 0}),
    ("search_log", {"data_source": "elasticsearch", "logs": [{"error": "request failed"}]}),
    ("check_website", {"reachable": False, "error": "connection refused", "http_status": None}),
    ("diagnostic_query", {"data_source": "diagnostic_target", "payload": {"error": "request failed"}}),
])
async def test_empty_query_and_observed_failures_are_successful_tool_calls(
        engine, monkeypatch, tool_name, payload):
    from importlib import import_module
    from sqlalchemy.orm import sessionmaker

    executor = import_module("src.agent.aiops.executor")
    monkeypatch.setattr(executor.run_store, "SessionLocal", sessionmaker(bind=engine))
    tool = MagicMock()
    tool.ainvoke = AsyncMock(return_value=[{"type": "text", "text": json.dumps(payload)}])
    message = await _run_single_tool({"name": tool_name, "args": {}, "id": "good-observation"},
        {tool_name: tool}, state={"thread_id": "valid-result", "user_id": 1})
    assert message.artifact["status"] == "success"
    assert executor.run_store.list_tool_calls("valid-result", 1)[0]["status"] == "success"


def _make_fake_tool(name: str, delay: float):
    """构造一个会 sleep 一段时间的假工具，用来验证并发。"""
    tool = MagicMock()
    tool.name = name

    async def _ainvoke(args):
        await asyncio.sleep(delay)
        return f"{name}_result"

    tool.ainvoke = AsyncMock(side_effect=_ainvoke)
    return tool


@pytest.mark.asyncio
async def test_run_tool_calls_executes_independent_tools_in_parallel(monkeypatch):
    """一次步骤中的多个独立工具调用应并发执行，总耗时接近最慢者。"""
    tool_a = _make_fake_tool("tool_a", 0.1)
    tool_b = _make_fake_tool("tool_b", 0.1)
    tool_map = {"tool_a": tool_a, "tool_b": tool_b}
    monkeypatch.setattr("src.agent.aiops.executor.run_store.start_tool_call",
                        lambda *args: f"audit-{args[5]}")
    monkeypatch.setattr("src.agent.aiops.executor.run_store.finish_tool_call", lambda *args, **kwargs: True)
    tool_calls = [
        {"id": "tc_a", "name": "tool_a", "args": {}},
        {"id": "tc_b", "name": "tool_b", "args": {}},
    ]

    start = time.monotonic()
    messages = await _run_tool_calls(tool_calls, tool_map,
        state={"thread_id": "parallel-run", "user_id": 1, "past_steps": []})
    elapsed = time.monotonic() - start

    assert len(messages) == 2
    # 串行执行约 0.2s；并发应在 0.15s 内完成
    assert elapsed < 0.15, f"tool calls appear sequential, elapsed={elapsed:.3f}s"

    # 确保每个工具都被调用到了
    tool_a.ainvoke.assert_awaited_once()
    tool_b.ainvoke.assert_awaited_once()


@pytest.mark.asyncio
async def test_run_tool_calls_keeps_order_and_handles_missing_tool(monkeypatch):
    """返回的 ToolMessage 顺序应与输入一致，缺失工具给出友好提示。"""
    tool_a = _make_fake_tool("tool_a", 0.0)
    tool_map = {"tool_a": tool_a}
    monkeypatch.setattr("src.agent.aiops.executor.run_store.start_tool_call",
                        lambda *args: f"audit-{args[5]}")
    monkeypatch.setattr("src.agent.aiops.executor.run_store.finish_tool_call", lambda *args, **kwargs: True)
    tool_calls = [
        {"id": "tc_a", "name": "tool_a", "args": {}},
        {"id": "tc_missing", "name": "missing_tool", "args": {}},
    ]

    messages = await _run_tool_calls(tool_calls, tool_map,
        state={"thread_id": "ordered-run", "user_id": 1, "past_steps": []})

    assert len(messages) == 2
    assert messages[0].tool_call_id == "tc_a"
    assert "tool_a_result" in messages[0].content
    assert messages[1].tool_call_id == "tc_missing"
    assert "不存在" in messages[1].content


# ── 变更查询时间窗锚定 ──────────────────────────────────────────────────
# 背景: search_changes 的窗口错位会查成"窗口内无变更",进而误判 h_change 矛盾、
# 把结论从正确的变更根因上带反 —— 故与指标工具同样做"贴近当前"的确定性纠偏。


def test_reanchor_change_time_window_defaults_to_last_hour():
    """0/0(未给窗口)应锚定为"最近 1 小时"的毫秒时间戳。"""
    now_ms = int(time.time() * 1000)
    args = {"service_name": "order-service", "start_time": 0, "end_time": 0}

    _reanchor_change_time_window("search_changes", args)

    assert isinstance(args["end_time"], int) and isinstance(args["start_time"], int)
    assert abs(args["end_time"] - now_ms) < 5000  # 右端贴近当前
    assert abs((args["end_time"] - args["start_time"]) - 3600 * 1000) < 5000  # 时长 1 小时


def test_reanchor_change_time_window_preserves_intended_duration():
    """给了"旧但合理"的窗口时,右端对齐当前、保留原时长。"""
    now_ms = int(time.time() * 1000)
    three_h = 3 * 3600 * 1000
    args = {"start_time": now_ms - 5 * 3600 * 1000, "end_time": now_ms - 2 * 3600 * 1000}

    _reanchor_change_time_window("search_changes", args)

    assert abs(args["end_time"] - now_ms) < 5000
    assert abs((args["end_time"] - args["start_time"]) - three_h) < 5000


def test_reanchor_change_time_window_keeps_fresh_window():
    """窗口右端已贴近当前时不应改动(避免无谓漂移)。"""
    now_ms = int(time.time() * 1000)
    args = {"start_time": now_ms - 3600 * 1000, "end_time": now_ms - 60 * 1000}
    before = dict(args)

    _reanchor_change_time_window("search_changes", args)

    assert args == before


def test_reanchor_change_time_window_handles_garbage():
    """字符串/非法时间戳按缺失处理,退化为最近 1 小时。"""
    args = {"start_time": "2026-10-10 09:00:00", "end_time": None}

    _reanchor_change_time_window("search_changes", args)

    assert isinstance(args["start_time"], int) and isinstance(args["end_time"], int)
    assert abs((args["end_time"] - args["start_time"]) - 3600 * 1000) < 5000


@pytest.mark.asyncio
async def test_run_single_tool_anchors_change_window():
    """search_changes 经 _run_single_tool 时应被锚定(验证调用点接线)。"""
    captured = {}

    async def _ainvoke(args):
        captured.update(args)
        return "ok"

    tool = MagicMock()
    tool.name = "search_changes"
    tool.ainvoke = AsyncMock(side_effect=_ainvoke)

    tc = {"id": "tc_change", "name": "search_changes",
          "args": {"service_name": "order-service", "start_time": 0, "end_time": 0}}
    await _run_single_tool(tc, {"search_changes": tool},
                           state={"thread_id": "change-window-test", "user_id": 1})

    now_ms = int(time.time() * 1000)
    assert abs(captured["end_time"] - now_ms) < 5000
    assert abs((captured["end_time"] - captured["start_time"]) - 3600 * 1000) < 5000


@pytest.mark.asyncio
@pytest.mark.parametrize("raises, expected_status", [(False, "success"), (True, "failed")])
async def test_run_single_tool_persists_call_and_outcome(monkeypatch, raises, expected_status):
    from importlib import import_module

    executor_module = import_module("src.agent.aiops.executor")
    started = []
    finished = []
    monkeypatch.setattr(executor_module.run_store, "start_tool_call",
                        lambda *args: started.append(args) or "tc-persisted")
    monkeypatch.setattr(executor_module.run_store, "finish_tool_call",
                        lambda call_uid, **kwargs: finished.append((call_uid, kwargs)) or True)
    tool = MagicMock()
    tool.name = "tool_a"
    tool.ainvoke = AsyncMock(side_effect=RuntimeError("backend unavailable") if raises else None,
                             return_value="observed result")
    state = {"thread_id": "audit-run", "user_id": 7, "past_steps": [("previous", "done")]}

    message = await _run_single_tool({
        "id": "call-1", "name": "tool_a", "args": {"service": "mall"},
    }, {"tool_a": tool}, state=state, step="check mall service")

    assert started[0][:6] == ("audit-run", 7, 1, "check mall service", "call-1", "tool_a")
    assert started[0][6]["proposed"] == {"service": "mall"}
    assert finished[0][0] == "tc-persisted"
    assert finished[0][1]["status"] == expected_status
    assert finished[0][1]["elapsed_ms"] >= 0
    assert message.artifact["status"] == expected_status


def test_blocked_tool_proposal_is_persisted(monkeypatch):
    from importlib import import_module

    executor_module = import_module("src.agent.aiops.executor")
    started = []
    finished = []
    monkeypatch.setattr(executor_module.run_store, "start_tool_call",
                        lambda *args: started.append(args) or "tc-blocked")
    monkeypatch.setattr(executor_module.run_store, "finish_tool_call",
                        lambda call_uid, **kwargs: finished.append((call_uid, kwargs)) or True)

    executor_module._record_blocked_tool_call(
        "probe_text_log", {"service": "mall"}, "call-2",
        {"thread_id": "audit-run", "user_id": 7, "past_steps": []},
        "read mall logs", "service_outside_business_scope",
    )

    assert started[0][5] == "probe_text_log"
    assert started[0][6]["proposed"] == {"service": "mall"}
    assert finished == [("tc-blocked", {
        "status": "blocked", "reason": "service_outside_business_scope",
        "result": {"blocked": True, "reason": "service_outside_business_scope"}, "elapsed_ms": 0,
    })]


@pytest.mark.asyncio
async def test_run_single_tool_fails_closed_when_audit_cannot_start(monkeypatch):
    from importlib import import_module

    executor_module = import_module("src.agent.aiops.executor")
    monkeypatch.setattr(executor_module.run_store, "start_tool_call", lambda *args: None)
    tool = _make_fake_tool("tool_a", 0)
    message = await _run_single_tool({
        "id": "call-3", "name": "tool_a", "args": {},
    }, {"tool_a": tool}, state={"thread_id": "audit-run", "user_id": 7})

    tool.ainvoke.assert_not_awaited()
    assert message.artifact["status"] == "unavailable"
    assert message.artifact["reason"] == "tool_call_audit_unavailable"


@pytest.mark.asyncio
async def test_forced_log_fallback_uses_the_same_persisted_tool_path(monkeypatch):
    from importlib import import_module

    executor_module = import_module("src.agent.aiops.executor")
    started = []
    finished = []
    monkeypatch.setattr(executor_module.run_store, "start_tool_call",
                        lambda *args: started.append(args) or "tc-fallback")
    monkeypatch.setattr(executor_module.run_store, "finish_tool_call",
                        lambda call_uid, **kwargs: finished.append((call_uid, kwargs)) or True)
    tool = _make_fake_tool("search_log", 0)

    result = await _forced_search_log(
        {"search_log": tool}, "topic_id = topic-123", [],
        state={"thread_id": "audit-run", "user_id": 7, "past_steps": []},
        step="search error logs",
    )

    assert result == "search_log_result"
    assert started[0][5] == "search_log"
    assert started[0][6]["proposed"]["topic_id"] == "topic-123"
    assert finished[0][1]["status"] == "success"


@pytest.mark.asyncio
async def test_run_single_tool_refuses_unscoped_diagnostic_state(monkeypatch):
    from importlib import import_module

    executor_module = import_module("src.agent.aiops.executor")
    tool = _make_fake_tool("tool_a", 0)
    message = await _run_single_tool({
        "id": "call-no-thread", "name": "tool_a", "args": {},
    }, {"tool_a": tool}, state={"user_id": 7, "past_steps": []})

    tool.ainvoke.assert_not_awaited()
    assert message.artifact["reason"] == "tool_call_audit_context_missing"


@pytest.mark.asyncio
async def test_run_single_tool_aborts_when_result_cannot_be_recorded(monkeypatch):
    from importlib import import_module

    executor_module = import_module("src.agent.aiops.executor")
    monkeypatch.setattr(executor_module.run_store, "start_tool_call", lambda *args: "tc-persisted")
    monkeypatch.setattr(executor_module.run_store, "finish_tool_call", lambda *args, **kwargs: False)
    tool = _make_fake_tool("tool_a", 0)

    with pytest.raises(executor_module.run_store.ToolCallAuditError):
        await _run_single_tool({
            "id": "call-finish-failed", "name": "tool_a", "args": {},
        }, {"tool_a": tool}, state={"thread_id": "audit-run", "user_id": 7})

    tool.ainvoke.assert_awaited_once()


@pytest.mark.asyncio
async def test_run_step_does_not_swallow_audit_persistence_failure(monkeypatch):
    from importlib import import_module
    from types import SimpleNamespace
    from langchain_core.messages import AIMessage

    executor_module = import_module("src.agent.aiops.executor")
    tool = MagicMock()
    tool.name = "query_metrics"
    tool.description = "query metrics"
    tool.ainvoke = AsyncMock(return_value={"cpu": 12})
    monkeypatch.setattr(executor_module, "_get_tools_for_state",
                        AsyncMock(return_value=([tool], None)))
    monkeypatch.setattr(executor_module, "create_agent_llm",
                        lambda **kwargs: SimpleNamespace(bind_tools=lambda _: object()))
    monkeypatch.setattr(executor_module, "ainvoke_with_retry", AsyncMock(return_value=AIMessage(
        content="", tool_calls=[{"id": "metric-1", "name": "query_metrics", "args": {}}])))
    monkeypatch.setattr(executor_module.run_store, "start_tool_call", lambda *args: "tc-persisted")
    monkeypatch.setattr(executor_module.run_store, "finish_tool_call", lambda *args, **kwargs: False)

    with pytest.raises(executor_module.run_store.ToolCallAuditError):
        await executor_module._run_step("check CPU", {
            "thread_id": "audit-run", "user_id": 7, "past_steps": [],
        })

    tool.ainvoke.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["tools", "steps"])
async def test_fatal_parallel_failure_waits_for_sibling_cancellation(monkeypatch, engine, entry):
    from importlib import import_module
    from sqlalchemy.orm import sessionmaker

    module = import_module("src.agent.aiops.executor")
    monkeypatch.setattr(module.run_store, "SessionLocal", sessionmaker(bind=engine))
    monkeypatch.setattr(module.settings, "ENABLE_PARALLEL_OBSERVATION", True)
    started, released, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    finished_late = []

    async def slow(_args):
        started.set()
        try:
            await released.wait()
            finished_late.append("executed after failure")
            return "late result"
        finally:
            await asyncio.sleep(0)
            closed.set()

    async def fatal(_args):
        await started.wait()
        return "result whose audit cannot be saved"

    tool_map = {name: MagicMock(name=name, ainvoke=AsyncMock(side_effect=invoke))
                for name, invoke in [("fatal", fatal), ("slow", slow)]}
    original_start, original_finish = module.run_store.start_tool_call, module.run_store.finish_tool_call
    failed_uids = set()

    def start(*args):
        uid = original_start(*args)
        if args[5] == "fatal":
            failed_uids.add(uid)
        return uid

    monkeypatch.setattr(module.run_store, "start_tool_call", start)
    monkeypatch.setattr(module.run_store, "finish_tool_call",
        lambda uid, **kwargs: False if uid in failed_uids else original_finish(uid, **kwargs))
    state = {"thread_id": f"parallel-failure-{entry}", "user_id": 1, "past_steps": [],
             "plan": ["[并行] fatal", "[并行] slow"]}

    async def step(task, current):
        name = task.split()[-1]
        message = await module._run_single_tool({"id": name, "name": name, "args": {}},
                                                tool_map, state=current, step=task)
        return message.content, ""

    monkeypatch.setattr(module, "_get_tools_for_state", AsyncMock(return_value=([], None)))
    monkeypatch.setattr(module, "_run_step", step)
    try:
        with pytest.raises(module.run_store.ToolCallAuditError):
            if entry == "tools":
                await module._run_tool_calls([{"id": n, "name": n, "args": {}} for n in tool_map],
                                             tool_map, state=state)
            else:
                await module.executor(state)
        assert closed.is_set(), "batch returned while its sibling was still running"
        assert finished_late == []
        rows = module.run_store.list_tool_calls(state["thread_id"], 1)
        assert next(row for row in rows if row["tool"] == "slow")["status"] == "cancelled"
    finally:
        released.set()
        await asyncio.wait_for(closed.wait(), 1)
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['reuse', 'expired', 'wrong_target', 'not_persisted', 'truncated',
                                  'wrong_source', 'wrong_hash', 'collector_error', 'scope_conflict',
                                  'terminal', 'mixed', 'different_arguments', 'later_step'])
async def test_first_executor_reuses_only_the_fresh_saved_planning_inventory(case, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from importlib import import_module
    from langchain_core.messages import AIMessage, ToolMessage
    from src.probe.protocol import evidence

    module = import_module('src.agent.aiops.executor')
    monkeypatch.setattr(module.settings, 'PROBE_ENABLED', True)
    target = module.settings.PROBE_TARGET_ID
    original = evidence(target_id='other-host' if case == 'wrong_target' else target,
        operation='inventory', payload={'configured_services': {'orders': {}}}, truncated=case == 'truncated')
    if case == 'expired':
        original['collected_at'] = (datetime.now(timezone.utc) - timedelta(minutes=4)).isoformat()
    if case == 'wrong_source':
        original['data_source'] = 'termcp_approved_target'
    if case == 'wrong_hash':
        original['payload']['extra'] = 'not covered by the hash'
    if case == 'collector_error':
        original = evidence(target_id=target, operation='inventory', payload={'error': 'unavailable'})
    saved_id = 'ev-' + 'a' * 32
    state = {'autonomous_investigation': True, 'terminal_enabled': case == 'terminal', 'thread_id': 'inventory-reuse',
        'target_resolution': {'status': 'resolved', 'target_id': target, 'allowed_services': ['orders'],
                              'mismatches': ['orders identity conflict'] if case == 'scope_conflict' else []},
        'raw_evidence': [('probe_inventory', json.dumps(original))],
        'evidence_events': [] if case == 'not_persisted' else [{'evidence_id': saved_id, 'kind': 'inventory',
            **{k: original[k] for k in ('target_id', 'raw_hash', 'collected_at')}}],
        'past_steps': [('existing step', 'done')] if case == 'later_step' else []}
    tools = [_make_fake_tool('probe_inventory', 0), _make_fake_tool('probe_resource_snapshot', 0)]
    monkeypatch.setattr(module, '_get_tools_for_state', AsyncMock(return_value=(tools, None)))
    monkeypatch.setattr(module, 'create_agent_llm', MagicMock())
    calls = [{'name': 'probe_inventory', 'id': 'inventory', 'args': {'limit': 5} if case == 'different_arguments' else {}}]
    if case == 'mixed':
        calls.append({'name': 'probe_resource_snapshot', 'id': 'resources', 'args': {}})
    invoke = AsyncMock(side_effect=[AIMessage(content='', tool_calls=calls), AIMessage(content='step summary')])
    monkeypatch.setattr(module, 'ainvoke_with_retry', invoke)
    actual_tool = AsyncMock(side_effect=lambda tc, *_: ToolMessage(content='live result', tool_call_id=tc['id']))
    monkeypatch.setattr(module, '_run_single_tool', actual_tool)

    summary, raw = await module._run_step('核对主机清单', state)

    if case == 'reuse':
        assert saved_id in summary
        assert json.loads(raw) == {'data_source': 'planning_evidence_reuse', 'tool': 'probe_inventory',
                                   'evidence_id': saved_id}
        assert invoke.await_count == 1
        actual_tool.assert_not_awaited()
    else:
        assert summary == 'step summary'
        assert invoke.await_count == 2
        assert [c.args[0]['name'] for c in actual_tool.await_args_list] == [c['name'] for c in calls]
