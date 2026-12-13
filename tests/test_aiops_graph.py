"""AIOps Plan-Execute-Replan 图执行的真实行为测试。

不整体 mock AIOpsService.execute，而是 mock 外部依赖（LLM、MCP 工具、知识库检索），
让 planner / executor / replanner 的真实协作逻辑进入测试。

注意：planner/executor/replanner 都在模块顶部 import 了依赖函数，
所以必须 patch 各模块的本地引用，而不是 patch 依赖函数的定义模块。
"""

from contextlib import ExitStack
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.agent.aiops import AIOpsService
from src.agent.aiops.planner import Plan
from src.agent.aiops.strategies.default import Act, Response


def _make_fake_tool(name: str, result: str):
    """构造支持 ainvoke 的假 MCP 工具。"""
    tool = MagicMock()
    tool.name = name
    tool.description = name
    tool.args = {}
    tool.ainvoke = AsyncMock(return_value=result)
    return tool


def _make_executor_llm(tool_calls_sequence):
    """构造 executor 用的假 LLM(bind_tools 后返回的对象)。

    tool_calls_sequence 按顺序控制 ainvoke 返回值:
      - list: 带 tool_calls 的响应
      - str: 纯文本响应
    """
    call_iter = iter(tool_calls_sequence)

    async def _ainvoke(messages):
        item = next(call_iter)
        response = MagicMock()
        if isinstance(item, list):
            response.tool_calls = item
            response.content = ""
        else:
            response.tool_calls = []
            response.content = item
        return response

    llm = MagicMock()
    llm.ainvoke = _ainvoke
    return llm


def _make_base_llm(executor_llm):
    """构造 planner/executor/replanner 共用的假 LLM。"""
    base_llm = MagicMock()
    base_llm.bind_tools = MagicMock(return_value=executor_llm)
    base_llm.ainvoke = AsyncMock(return_value=MagicMock(content="", tool_calls=[]))
    base_llm.with_structured_output = MagicMock(return_value=MagicMock(ainvoke=AsyncMock()))
    return base_llm


async def _collect_events(aiter):
    """把异步生成器产出的事件收集成列表。"""
    events = []
    async for event in aiter:
        events.append(event)
    return events


def _structured_side_effect(plan_steps=None, act_action="respond", response_text="final report"):
    """返回一个 side_effect 函数，根据 schema 类型返回不同结构化结果。"""
    def side_effect(llm, schema, prompt, prompt_input):
        if schema is Plan:
            return Plan(steps=plan_steps or ["check cpu"])
        if schema is Act:
            return Act(action=act_action, new_steps=[])
        if schema is Response:
            return Response(response=response_text)
        raise ValueError(f"Unknown schema: {schema}")
    return side_effect


def _aiops_patches(base_llm, fake_tools, plan_steps=None, act_action="respond", response_text="final report"):
    """统一构造 AIOps 测试所需的 patch 上下文。

    必须 patch 各模块的本地引用，才能避免真实调用 OpenAI/MCP。
    """
    return (
        # planner 的本地引用
        patch("src.agent.aiops.planner.create_agent_llm", return_value=base_llm),
        patch("src.agent.aiops.planner.ainvoke_structured", side_effect=_structured_side_effect(
            plan_steps=plan_steps, act_action=act_action, response_text=response_text
        )),
        patch("src.agent.aiops.planner._retrieve_experience", return_value=""),
        patch("src.agent.aiops.planner.load_agent_tools", new_callable=AsyncMock, return_value=(fake_tools, None)),

        # executor 的本地引用
        patch("src.agent.aiops.executor.create_agent_llm", return_value=base_llm),
        patch("src.agent.aiops.executor.load_agent_tools", new_callable=AsyncMock, return_value=(fake_tools, None)),

        # replanner 的本地引用
        patch("src.agent.aiops.strategies.default.create_agent_llm", return_value=base_llm),
        patch("src.agent.aiops.strategies.default.ainvoke_structured", side_effect=_structured_side_effect(
            plan_steps=plan_steps, act_action=act_action, response_text=response_text
        )),
    )


@pytest.mark.asyncio
async def test_aiops_service_stream_emits_plan_step_report_complete():
    """AIOps 诊断流应按 plan -> step_complete -> report -> complete 顺序产出事件。"""
    service = AIOpsService()
    fake_tool = _make_fake_tool("check_cpu", "CPU usage: 15%")
    executor_llm = _make_executor_llm([
        [{"id": "tc_1", "name": "check_cpu", "args": {}}],
        "CPU is normal",
    ])
    base_llm = _make_base_llm(executor_llm)

    with ExitStack() as stack:
        for ctx in _aiops_patches(base_llm, [fake_tool], plan_steps=["check cpu"], response_text="CPU usage is healthy."):
            stack.enter_context(ctx)
        events = await _collect_events(service.execute("check cpu status", session_id="test-1"))

    event_types = [e["type"] for e in events]
    assert event_types == ["plan", "step_complete", "report", "complete"], f"unexpected event sequence: {event_types}"

    plan_event = events[0]
    assert plan_event["plan"] == ["check cpu"]

    step_event = events[1]
    assert step_event["current_step"] == "check cpu"

    report_event = events[2]
    assert report_event["report"].startswith("CPU usage is healthy.")
    assert "## 证据来源" in report_event["report"]

    complete_event = events[3]
    assert complete_event["type"] == "complete"


@pytest.mark.asyncio
async def test_aiops_service_empty_input_yields_error_event():
    """空输入时应产出 error 事件而不是未处理异常。"""
    service = AIOpsService()
    fake_tool = _make_fake_tool("check_cpu", "CPU usage: 15%")
    executor_llm = _make_executor_llm([
        [{"id": "tc_1", "name": "check_cpu", "args": {}}],
        "CPU is normal",
    ])
    base_llm = _make_base_llm(executor_llm)

    with ExitStack() as stack:
        for ctx in _aiops_patches(base_llm, [fake_tool], plan_steps=["check cpu"], response_text="Report A"):
            stack.enter_context(ctx)
        events = await _collect_events(service.execute("", session_id="test-empty"))

    assert any(e["type"] == "error" for e in events), f"expected error event, got: {[e['type'] for e in events]}"


@pytest.mark.asyncio
async def test_json_error_does_not_break_failure_event(monkeypatch):
    from src.settings import settings
    monkeypatch.setattr(settings, 'PROBE_ENABLED', False)
    monkeypatch.setattr(settings, 'TERMCP_ENABLED', False)
    monkeypatch.setattr(settings, 'ENABLE_HITL', False)
    service = AIOpsService()
    async def fail(*args, **kwargs):
        raise RuntimeError("Error code: 402 - {'error': {'code': 'evaluation_budget_exceeded'}}")
        yield
    monkeypatch.setattr(service, '_stream_events', fail)
    events = await _collect_events(service.execute('read only overview'))
    assert len(events) == 1 and events[0]['type'] == 'error'
    assert 'evaluation_budget_exceeded' in str(events[0])


@pytest.mark.asyncio
async def test_aiops_service_session_isolation():
    """不同 session_id 之间的执行状态应互相隔离。

    使用不同的输入、不同的 plan 和不同的报告内容，
    确保第二次执行不会被第一次执行的状态污染。
    """
    service = AIOpsService()

    # Session A: 检查 CPU，报告 "CPU Report"
    fake_tool_a = _make_fake_tool("check_cpu", "CPU usage: 15%")
    executor_llm_a = _make_executor_llm([
        [{"id": "tc_1", "name": "check_cpu", "args": {}}],
        "CPU is normal",
    ])
    base_llm_a = _make_base_llm(executor_llm_a)

    with ExitStack() as stack:
        for ctx in _aiops_patches(base_llm_a, [fake_tool_a],
                                  plan_steps=["check cpu"], response_text="CPU Report"):
            stack.enter_context(ctx)
        events_a = await _collect_events(service.execute("check cpu", session_id="session-a"))

    # Session B: 检查内存，报告 "Memory Report"
    fake_tool_b = _make_fake_tool("check_memory", "Memory usage: 80%")
    executor_llm_b = _make_executor_llm([
        [{"id": "tc_1", "name": "check_memory", "args": {}}],
        "Memory is high",
    ])
    base_llm_b = _make_base_llm(executor_llm_b)

    with ExitStack() as stack:
        for ctx in _aiops_patches(base_llm_b, [fake_tool_b],
                                  plan_steps=["check memory"], response_text="Memory Report"):
            stack.enter_context(ctx)
        events_b = await _collect_events(service.execute("check memory", session_id="session-b"))

    # 两个 session 的事件序列都应完整
    assert [e["type"] for e in events_a] == ["plan", "step_complete", "report", "complete"]
    assert [e["type"] for e in events_b] == ["plan", "step_complete", "report", "complete"]

    # Session A 的 plan 和 report 应反映 CPU 诊断，不被 Session B 污染
    plan_a = events_a[0]["plan"]
    report_a = next(e for e in events_a if e["type"] == "report")["report"]
    assert plan_a == ["check cpu"], f"Session A plan contaminated: {plan_a}"
    assert report_a.startswith("CPU Report"), f"Session A report contaminated: {report_a}"

    # Session B 的 plan 和 report 应反映内存诊断
    plan_b = events_b[0]["plan"]
    report_b = next(e for e in events_b if e["type"] == "report")["report"]
    assert plan_b == ["check memory"], f"Session B plan contaminated: {plan_b}"
    assert report_b.startswith("Memory Report"), f"Session B report contaminated: {report_b}"


@pytest.mark.asyncio
async def test_segmented_investigation_runs_beyond_graph_default_recursion_without_replay(monkeypatch):
    from langgraph.graph import StateGraph, END
    from src.agent.aiops.state import PlanExecuteState

    calls = []
    def execute(state):
        calls.append(len(state.get("past_steps", [])))
        return {"past_steps": [(f"check-{len(calls)}", "actual result")]}
    def replan(state):
        return {"response": "done" if len(state["past_steps"]) == 35 else "", "plan": ["next"]}
    service = AIOpsService()
    workflow = StateGraph(PlanExecuteState)
    workflow.add_node("executor", execute)
    workflow.add_node("replanner", replan)
    workflow.set_entry_point("executor")
    workflow.add_edge("executor", "replanner")
    workflow.add_conditional_edges("replanner", lambda s: END if s.get("response") else "executor")
    graph = workflow.compile(checkpointer=service.checkpointer)
    events = [event async for event in service._stream_events(graph,
        {"configurable": {"thread_id": "segmented"}}, {"input": "symptom", "plan": ["next"],
        "past_steps": [], "response": "", "autonomous_investigation": True})]
    assert calls == list(range(35))
    assert events[-1]["type"] == "report"


# ── 计划层变更核查保底（_ensure_change_check_step） ──────────────────


def _named_tool(name: str):
    tool = MagicMock()
    tool.name = name
    return tool


def test_planner_appends_change_check_when_missing():
    """有变更查询能力但计划漏排时，确定性补一步变更核查。"""
    from src.agent.aiops.planner import _CHANGE_CHECK_STEP, _ensure_change_check_step
    steps = ["查 CPU 指标", "查服务日志"]
    out = _ensure_change_check_step(steps, [_named_tool("search_changes")])
    assert len(out) == 3 and out[-1] == _CHANGE_CHECK_STEP


def test_planner_keeps_existing_change_check():
    from src.agent.aiops.planner import _ensure_change_check_step
    steps = ["查 CPU 指标", "查一下最近有没有发布或配置变更"]
    assert _ensure_change_check_step(steps, [_named_tool("search_changes")]) == steps


def test_planner_skips_change_check_without_tool():
    from src.agent.aiops.planner import _ensure_change_check_step
    steps = ["查 CPU 指标"]
    assert _ensure_change_check_step(steps, [_named_tool("query_metrics")]) == steps


def test_planner_change_check_respects_plan_cap():
    """已满 6 步时替换最后一步，不突破计划费用边界。"""
    from src.agent.aiops.planner import _CHANGE_CHECK_STEP, _ensure_change_check_step
    steps = [f"步骤{i}" for i in range(6)]
    out = _ensure_change_check_step(steps, [_named_tool("search_changes")])
    assert len(out) == 6 and out[-1] == _CHANGE_CHECK_STEP


def test_planner_summary_mention_is_not_a_change_check():
    """`结合变更情况给出结论` 只是总结措辞，不算已做变更核查。"""
    from src.agent.aiops.planner import _CHANGE_CHECK_STEP, _ensure_change_check_step
    steps = ["查 CPU 指标", "结合变更情况给出根因判断"]
    out = _ensure_change_check_step(steps, [_named_tool("search_changes")])
    assert out[-1] == _CHANGE_CHECK_STEP and len(out) == 3


def test_planner_summary_with_change_words_is_not_a_change_check():
    """总结句里写"汇总…变更记录"不算已核查变更，仍要补一步真查询。"""
    from src.agent.aiops.planner import _CHANGE_CHECK_STEP, _ensure_change_check_step
    steps = ["查 CPU 指标", "汇总内存、CPU、变更记录和日志，给出根因判断"]
    out = _ensure_change_check_step(steps, [_named_tool("search_changes")])
    assert out[-1] == _CHANGE_CHECK_STEP and len(out) == 3
