"""AIOps continuity contracts; isolated SQL and fake model events only."""
import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic import ValidationError
from sqlalchemy.orm import sessionmaker

from src.agent.aiops import run_store
from src.api.routers import aiops
from src.settings import settings
from src.utils import token_meter


def test_parallel_batch_preserves_each_step_in_events_and_snapshots():
    from src.agent.aiops.graph import AIOpsService, _snapshot_payload

    state = {"past_steps": [("检查端口", "端口关闭"), ("检查进程", "x" * 230)],
             "plan": ["检查日志"], "_step_progress": {"done": 2, "total": 3}}
    snapshot = _snapshot_payload("executor", state)
    event = AIOpsService._format_event("executor", state)
    expected = [
        {"last_step": "检查端口", "result_digest": "端口关闭", "digest_truncated": False},
        {"last_step": "检查进程", "result_digest": "x" * 200, "digest_truncated": True},
    ]
    assert snapshot.get("completed_steps") == expected
    assert event.get("completed_steps") == expected
    assert snapshot["last_step"] == event["current_step"] == "检查进程"
    assert event["done"] == 2 and event["remaining_steps"] == 1


def test_watch_ownership_read_failure_is_recoverable_503(store, monkeypatch):
    run_store.create_run("system-read", None, "系统监察")
    def offline():
        raise OSError("watch association unavailable")
    monkeypatch.setattr(run_store, "SessionLocal", offline)
    # The first read succeeded; the association lookup fails independently.
    monkeypatch.setattr(run_store, "get_run", lambda _: SimpleNamespace(user_id=None))
    with pytest.raises(aiops.HTTPException) as error:
        aiops._owned_run("system-read", SimpleNamespace(id=1, role="admin"))
    assert error.value.status_code == 503


def test_live_evidence_keeps_the_same_hash_as_ledger_reload(store, monkeypatch):
    from src.agent.aiops.executor import _record_probe_evidence
    from src.agent.aiops.events import make_evidence_event
    from src.probe.protocol import evidence

    monkeypatch.setattr(settings, "PROBE_TARGET_ID", "live-target")
    raw = evidence(target_id="live-target", operation="inventory", payload={"services": []})
    metadata = _record_probe_evidence({"thread_id": "live-hash", "user_id": 1}, json.dumps(raw), "inventory")[0]
    event = make_evidence_event(**metadata)
    reloaded = run_store.list_evidence("live-hash", 1)[0]
    assert event.get("raw_hash") == reloaded["raw_hash"] == raw["raw_hash"]
    legacy = make_evidence_event(**{key: value for key, value in metadata.items() if key != "raw_hash"})
    assert not legacy.get("raw_hash")


@pytest.mark.asyncio
@pytest.mark.parametrize('stage', ['planner', 'serial', 'parallel'])
async def test_evidence_storage_failure_cannot_complete_with_unreadable_citations(store, monkeypatch, stage):
    import importlib
    from src.agent.aiops.graph import AIOpsService
    from src.probe.protocol import evidence
    planner = importlib.import_module('src.agent.aiops.planner')
    executor = importlib.import_module('src.agent.aiops.executor')
    raw = evidence(target_id=settings.PROBE_TARGET_ID, operation='inventory', payload={'services': []})
    monkeypatch.setattr(settings, 'PROBE_ENABLED', True)
    monkeypatch.setattr(settings, 'ENABLE_HITL', False)
    monkeypatch.setattr(settings, 'ENABLE_PARALLEL_OBSERVATION', stage == 'parallel')
    monkeypatch.setattr(run_store, 'add_evidence', Mock(side_effect=OSError('private/storage/path')))
    tool = SimpleNamespace(name='probe_inventory', description='inventory', args={}, ainvoke=AsyncMock(return_value=raw))
    monkeypatch.setattr(planner, 'load_agent_tools', AsyncMock(return_value=([tool], None)))
    monkeypatch.setattr(planner, 'can_read_run_evidence', lambda *a: False)
    monkeypatch.setattr(planner, 'resolve_target', lambda *a: {})
    monkeypatch.setattr(planner, '_audited_experience', AsyncMock(return_value=''))
    monkeypatch.setattr(planner, 'create_agent_llm', lambda **k: object())
    model = AsyncMock(return_value=SimpleNamespace(steps=['检查现场']))
    monkeypatch.setattr(planner, 'ainvoke_structured', model)
    monkeypatch.setattr(executor, '_get_tools_for_state', AsyncMock(return_value=([tool], None)))
    monkeypatch.setattr(executor, '_run_step', AsyncMock(return_value=('已有结果', json.dumps(raw))))
    graph = SimpleNamespace(aget_state=AsyncMock(return_value=SimpleNamespace(next=(), values={'response': '可引用的报告'})))
    service = object.__new__(AIOpsService)
    service._thread_runs = {}
    service._create_run_strategy = lambda *a: object()
    service._persistent_graph = AsyncMock(return_value=graph)
    async def stream(_, config, state):
        if stage == 'planner':
            await planner.planner(state)
        else:
            await executor.executor({**state, 'plan': ['[并行] 检查进程', '[并行] 检查端口']})
        yield {'type': 'status', 'message': '后续诊断'}
    service._stream_events = stream
    events = [event async for event in service.execute('故障', user_id=1, persist_run=True)]
    thread = events[0]['thread_id']
    assert all(event['type'] != 'complete' for event in events)
    assert events[-1]['type'] == 'error' and '保存失败' in events[-1]['message']
    assert 'private/storage/path' not in events[-1]['message']
    assert run_store.get_run(thread).status == 'failed'
    assert run_store.list_evidence(thread, 1) == []
    assert service._thread_runs == {}
    if stage == 'planner':
        model.assert_not_awaited()
        call, = run_store.list_tool_calls(thread, 1)
        assert call['status'] == 'failed' and call['reason'] == 'evidence_persistence_failed'


@pytest.mark.parametrize("pending_failure", [False, True], ids=["execution-error", "expired-approval"])
def test_failure_keeps_saved_draft_and_watch_projection(store, pending_failure):
    from src.database.models import OpsWatchIncident

    run_store.create_run("failed-draft", None, "故障")
    run_store.mark_pending_review("failed-draft", "已有证据与处置建议")
    with store() as db:
        db.add(OpsWatchIncident(incident_uid="draft-incident", service_name="app", status="open",
                               opened_at=datetime.now(timezone.utc), diagnosis_thread_id="failed-draft"))
        db.commit()
    if pending_failure:
        current = run_store.get_run("failed-draft")
        assert run_store.fail_pending("failed-draft", current.status, current.updated_at, "审批已过期")
    else:
        assert run_store.claim_resume("failed-draft", run_store.STATUS_PENDING_REVIEW)
        run_store.mark_failed("failed-draft", "续跑读取失败")
    failed = run_store.get_run("failed-draft")
    assert failed.status == "failed"
    assert "已有证据与处置建议" in failed.report
    assert ("审批已过期" if pending_failure else "续跑读取失败") in failed.report
    with store() as db:
        incident = db.query(OpsWatchIncident).one()
        assert incident.diagnosis_status == "failed"
        assert incident.diagnosis_report == failed.report
    run_store.mark_failed("failed-draft", "explicit", report="完整的失败报告")
    assert run_store.get_run("failed-draft").report == "完整的失败报告"


def test_investigation_failure_with_empty_response_preserves_saved_draft(store):
    from src.agent.aiops.graph import AIOpsService

    run_store.create_run("empty-failure-response", 1, "故障")
    run_store.mark_pending_review("empty-failure-response", "审核草稿中的证据和建议")
    service = object.__new__(AIOpsService)
    service._thread_runs = {}

    event = service._failed_investigation(
        "empty-failure-response",
        SimpleNamespace(values={
            "investigation_failure": {"message": "调查结果未通过校验"},
            "response": "",
        }),
    )

    saved = run_store.get_run("empty-failure-response")
    assert event["type"] == "error"
    assert saved.status == "failed"
    assert "审核草稿中的证据和建议" in saved.report
    assert "调查结果未通过校验" in saved.report


def test_initial_failure_still_has_a_readable_reason(store):
    run_store.create_run("no-draft", 1, "故障")
    run_store.mark_failed("no-draft", "工具连接失败")
    assert run_store.get_run("no-draft").report == "工具连接失败"


@pytest.mark.asyncio
@pytest.mark.parametrize("nodes", [None, (), ("executor",), ("terminal_review",)],
                         ids=["missing", "finished", "not-a-gate", "different-gate"])
async def test_resume_rejects_missing_or_mismatched_checkpoint_gate(store, nodes):
    from src.agent.aiops.graph import AIOpsService

    run_store.create_run("lost-gate", 1, "故障")
    run_store.mark_pending_review("lost-gate", "保留的报告草稿")
    checkpoint = SimpleNamespace(next=nodes, values={}) if nodes is not None else None
    graph = SimpleNamespace(aget_state=AsyncMock(return_value=checkpoint))
    service = object.__new__(AIOpsService)
    service._thread_runs = {"lost-gate": (object(), graph)}
    service._resume_locks = {}
    called = []
    async def forbidden(*args):
        called.append(args)
        yield {"type": "complete"}
    service._stream_events = forbidden
    events = [event async for event in service.resume("lost-gate", {"action": "approve", "reviewer_id": 1})]
    assert called == []
    assert events[-1]["stage"] == "checkpoint_unavailable"
    assert events[-1]["thread_id"] == "lost-gate"
    failed = run_store.get_run("lost-gate")
    assert failed.status == "failed" and "保留的报告草稿" in failed.report
    assert "lost-gate" not in service._thread_runs


@pytest.mark.asyncio
async def test_resume_checkpoint_read_failure_can_retry_without_failing_draft(store):
    from src.agent.aiops.graph import AIOpsService

    run_store.create_run("offline-gate", 1, "故障")
    run_store.mark_pending_review("offline-gate", "保留草稿")
    service = object.__new__(AIOpsService)
    service._thread_runs = {"offline-gate": (object(), SimpleNamespace(
        aget_state=AsyncMock(side_effect=OSError("offline"))))}
    service._resume_locks = {}
    events = [event async for event in service.resume("offline-gate", {"action": "approve"})]
    assert events[-1]["recoverable"] is True
    assert run_store.get_run("offline-gate").status == "pending_review"


@pytest.mark.asyncio
@pytest.mark.parametrize("opted_in", [False, True])
async def test_planner_does_not_enable_terminal_as_an_implicit_fallback(monkeypatch, opted_in):
    import importlib
    module = importlib.import_module("src.agent.aiops.planner")
    monkeypatch.setattr(settings, "TERMCP_ENABLED", True)
    monkeypatch.setattr(settings, "PROBE_ENABLED", False)
    loader = AsyncMock(return_value=([], "all sources unavailable"))
    monkeypatch.setattr(module, "load_agent_tools", loader)
    monkeypatch.setattr(module, "can_read_run_evidence", lambda *args: False)
    monkeypatch.setattr(module, "_audited_experience", AsyncMock(return_value=""))
    monkeypatch.setattr(module, "create_agent_llm", lambda **kwargs: object())
    monkeypatch.setattr(module, "ainvoke_structured", AsyncMock(return_value=SimpleNamespace(steps=["核对入口"])))
    result = await module.planner({"input": "故障", "terminal_enabled": opted_in})
    assert loader.await_args_list == [((opted_in,), {})]
    assert result["terminal_enabled"] is opted_in


@pytest.mark.asyncio
async def test_planning_reference_timeout_is_audited_and_allows_a_plan(store, monkeypatch):
    import importlib
    import threading
    module = importlib.import_module('src.agent.aiops.planner')
    released = threading.Event()
    def stuck(query):
        released.wait(2)
        return 'late knowledge must not be used'
    monkeypatch.setattr(module, '_retrieve_experience', stuck)
    monkeypatch.setattr(module, '_EXPERIENCE_TIMEOUT', 0.01, raising=False)
    run_store.create_run('reference-timeout', 1, '故障')
    try:
        result = await asyncio.wait_for(module._audited_experience(
            {'thread_id': 'reference-timeout', 'user_id': 1}, '故障'), timeout=0.25)
        assert not result
        call, = run_store.list_tool_calls('reference-timeout', 1)
        assert call['status'] == 'failed' and call['reason'] == 'timeout'
        assert '超时' in call['result']
    finally:
        released.set()


@pytest.mark.asyncio
@pytest.mark.parametrize('tool_name', ['probe_inventory', 'probe_list_evidence'])
async def test_planner_initial_probe_error_is_not_a_successful_source(store, monkeypatch, tool_name):
    import importlib
    from src.probe.protocol import evidence
    module = importlib.import_module('src.agent.aiops.planner')
    result = (evidence(target_id=settings.PROBE_TARGET_ID, operation='inventory', payload={'error': 'access_denied'})
              if tool_name == 'probe_inventory' else {'data_source': 'unavailable', 'error': 'connection refused'})
    tool = SimpleNamespace(name=tool_name, description='initial check', args={}, ainvoke=AsyncMock(return_value=result))
    monkeypatch.setattr(settings, 'PROBE_ENABLED', True)
    monkeypatch.setattr(module, 'load_agent_tools', AsyncMock(return_value=([tool], None)))
    monkeypatch.setattr(module, 'can_read_run_evidence', lambda *a: False)
    monkeypatch.setattr(module, 'resolve_target', lambda *a: {})
    monkeypatch.setattr(module, '_audited_experience', AsyncMock(return_value=''))
    monkeypatch.setattr(module, 'create_agent_llm', lambda **k: object())
    monkeypatch.setattr(module, 'ainvoke_structured', AsyncMock(return_value=SimpleNamespace(steps=['检查入口'])))
    run_store.create_run('probe-readiness', 1, '故障')
    update = await module.planner({'thread_id': 'probe-readiness', 'user_id': 1, 'input': '故障'})
    call, = run_store.list_tool_calls('probe-readiness', 1)
    assert call['status'] in {'failed', 'unavailable'}
    source = next(item for item in update['evidence_source_availability'] if item['source'] == 'host_probe')
    assert source['status'] != 'callable'
    assert not update.get('evidence_events')


def test_approved_terminal_step_is_kept_in_replay_snapshot():
    from src.agent.aiops.graph import _snapshot_payload
    state = {"past_steps": [("检查服务", "服务正常")], "plan": ["检查入口"]}
    snapshot = _snapshot_payload("terminal_review", state)
    assert snapshot.get("last_step") == "检查服务"
    assert snapshot["result_digest"] == "服务正常"


@pytest.mark.asyncio
async def test_rejected_review_invalidates_conclusion_and_exposes_new_plan(monkeypatch):
    import src.agent.aiops.human_review as review
    from src.agent.aiops.graph import AIOpsService, _snapshot_payload

    monkeypatch.setattr(review, "interrupt", lambda value: {"action": "reject", "instruction": "核查另一条入口"})
    state = {"plan": [], "response": "旧草稿", "diagnosis": {"kind": "confirmed_cause"},
             "past_steps": [("旧检查", "已有结果")], "raw_evidence": [("旧检查", "已有原文")]}
    update = await review.build_human_review_node()(state)
    merged = {**state, **update}
    assert merged["response"] == "" and merged["diagnosis"] is None
    assert merged["past_steps"] == state["past_steps"] and merged["raw_evidence"] == state["raw_evidence"]
    snapshot = _snapshot_payload("human_review", update)
    event = AIOpsService._format_event("human_review", update)
    assert snapshot["plan"] == update["plan"]
    assert event["type"] == "plan" and event["plan"] == update["plan"]
    assert event["diagnosis"] is None


@pytest.mark.asyncio
async def test_approved_review_keeps_existing_conclusion(monkeypatch):
    import src.agent.aiops.human_review as review
    monkeypatch.setattr(review, "interrupt", lambda value: {"action": "approve"})
    state = {"response": "可用草稿", "diagnosis": {"kind": "confirmed_cause"}}
    update = await review.build_human_review_node()(state)
    assert {**state, **update} == state


def test_review_draft_exposes_its_current_structured_conclusion(monkeypatch):
    from src.agent.aiops.graph import AIOpsService
    monkeypatch.setattr(settings, "ENABLE_HITL", True)
    diagnosis = {"kind": "localized_fault", "conclusion": "补查后结论"}
    event = AIOpsService._format_event("replanner", {"response": "新草稿", "diagnosis": diagnosis})
    assert event.get("diagnosis") == diagnosis


@pytest.mark.asyncio
@pytest.mark.parametrize("resume", [False, True], ids=["initial", "review"])
@pytest.mark.parametrize("response", [None, "", " \n\t"], ids=["missing", "empty", "blank"])
async def test_empty_final_checkpoint_cannot_finish_a_diagnosis(store, monkeypatch, resume, response):
    from src.agent.aiops.graph import AIOpsService
    values = {} if response is None else {"response": response}
    final = SimpleNamespace(next=(), values=values)
    pending = SimpleNamespace(next=("human_review",), values={"response": "原审核草稿"})
    graph = SimpleNamespace(aget_state=AsyncMock(side_effect=[pending, final] if resume else [final]))
    service = object.__new__(AIOpsService)
    service._thread_runs = {}
    service._resume_locks = {}
    service._create_run_strategy = lambda *args: object()
    service._persistent_graph = AsyncMock(return_value=graph)
    async def empty_stream(*args):
        if False:
            yield None
    service._stream_events = empty_stream
    if resume:
        run_store.create_run("empty-final", 1, "故障")
        run_store.mark_pending_review("empty-final", "原审核草稿")
        service._thread_runs["empty-final"] = (object(), graph)
        events = [event async for event in service.resume("empty-final", {"action": "approve"})]
        thread = "empty-final"
    else:
        events = [event async for event in service.execute("故障", user_id=1, persist_run=True)]
        thread = events[0]["thread_id"]
    assert all(event["type"] != "complete" for event in events)
    assert events[-1]["type"] == "error"
    assert run_store.get_run(thread).status == "failed"
    if resume:
        assert "原审核草稿" in run_store.get_run(thread).report


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["timeout", "error", "unavailable"])
async def test_approved_terminal_output_read_has_a_timeout_and_failed_ledger(store, monkeypatch, failure):
    import importlib
    from src.agent.aiops import executor
    module = importlib.import_module("src.agent.aiops.graph")
    nodes = {}
    class Workflow:
        def __init__(self, *args):
            pass
        def add_node(self, name, callback):
            nodes[name] = callback
        def set_entry_point(self, *args):
            pass
        def add_edge(self, *args):
            pass
        def add_conditional_edges(self, *args):
            pass
        def compile(self, **kwargs):
            return object()  # Captures callbacks only; no LangGraph compilation.
    monkeypatch.setattr(module, "StateGraph", Workflow)
    monkeypatch.setattr(module, "interrupt", lambda value: {"action": "approve"})
    monkeypatch.setattr(executor, "_TOOL_INVOKE_TIMEOUT", 0.01)
    cancelled = asyncio.Event()
    async def stuck(args):
        if failure != "timeout":
            return {"error": "output unavailable", **({"data_source": "unavailable"} if failure == "unavailable" else {})}
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()
    tool = SimpleNamespace(name="shell_output", ainvoke=stuck)
    monkeypatch.setattr(executor, "_get_tools_cached", AsyncMock(return_value=([tool], None)))
    service = object.__new__(module.AIOpsService)
    service.checkpointer = object()
    service._build_graph(object())
    approval = {"shell_id": "shell", "session_id": "session", "request_id": "approval",
                "command": "uptime", "step": "核对服务"}
    state = {"thread_id": "output-timeout", "user_id": 1, "terminal_approval": approval, "plan": ["核对服务"]}
    with pytest.raises(asyncio.TimeoutError if failure == "timeout" else RuntimeError):
        await asyncio.wait_for(nodes["terminal_review"](state), 0.2)
    assert cancelled.is_set() == (failure == "timeout")
    call, = run_store.list_tool_calls("output-timeout", 1)
    assert call["status"] == "failed"
    assert call["reason"] == ("terminal_output_timeout" if failure == "timeout" else "terminal_output_unavailable")


@pytest.fixture
def store(engine, monkeypatch, tmp_path):
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(run_store, "SessionLocal", factory)
    monkeypatch.setattr(settings, "PROBE_EVIDENCE_DIR", str(tmp_path / "evidence"))
    return factory


def test_run_history_pages_survive_updates_and_inserts(store, client, test_user, other_user, auth_headers):
    from src.database.models import AiopsRun

    path = "/api/v1/aiops/runs"
    for index in range(200):
        run_store.create_run(f"history-{index:03}", test_user.id, f"diagnosis {index}")
    run_store.create_run("foreign-history", other_user.id, "another user's diagnosis")

    def page(before_id=None):
        params = {"stable_order": "true", "limit": 100}
        if before_id is not None:
            params["before_id"] = before_id
        response = client.get(path, params=params, headers=auth_headers)
        assert response.status_code == 200
        payload = response.json()
        return [run["thread_id"] for run in payload["runs"]], payload["next_before_id"]

    first_page, next_before_id = page()
    assert next_before_id is not None
    run_store.create_run("just-created", test_user.id, "new diagnosis")
    with store() as db:
        row = db.query(AiopsRun).filter_by(thread_id="history-000").one()
        row.updated_at = datetime(2030, 1, 1, tzinfo=timezone.utc)
        db.commit()

    second_page, last_cursor = page(next_before_id)
    assert last_cursor is None
    assert first_page + second_page == [f"history-{index:03}" for index in range(199, -1, -1)]
    refreshed, _ = page()
    assert refreshed[0] == "just-created"
    default_response = client.get(path, params={"limit": 1}, headers=auth_headers)
    assert default_response.json()["runs"][0]["thread_id"] == "history-000"


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["create", "prepare", "cancel"])
async def test_startup_failure_keeps_a_recoverable_run_without_leaking_live_state(store, monkeypatch, stage):
    from src.agent.aiops.graph import AIOpsService
    service = object.__new__(AIOpsService)
    service._thread_runs = {}
    service._create_run_strategy = lambda *args: object()
    service._persistent_graph = AsyncMock(side_effect=asyncio.CancelledError() if stage == "cancel" else OSError("checkpoint unavailable"))
    if stage == "create":
        monkeypatch.setattr(run_store, "create_run", Mock(side_effect=OSError("database unavailable")))
    events = []
    async def consume():
        async for event in service.execute("故障", user_id=1, persist_run=True):
            events.append(event)
    if stage == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await consume()
    else:
        await consume()
        assert events[-1]["type"] == "error"
    assert service._thread_runs == {}
    if stage == "create":
        service._persistent_graph.assert_not_awaited()
        assert not events[-1].get("thread_id")
    else:
        thread = events[0]["thread_id"]
        assert run_store.get_run(thread).status == "failed"


@pytest.mark.parametrize("query", ["", " \n\t", "x" * 12001], ids=["empty", "blank", "oversize"])
def test_invalid_input_is_rejected_before_stream_creation(query):
    with pytest.raises(ValidationError):
        aiops.AIOpsRequest(query=query)


@pytest.mark.asyncio
async def test_token_meter_isolated_between_concurrent_diagnoses():
    """并发诊断不能把模型用量记到另一场或互相清空。"""
    ready = asyncio.Event()

    async def one(model):
        token_meter.start_meter()
        await ready.wait()
        active = token_meter.get_active_meter()
        active.on_llm_end(SimpleNamespace(llm_output={
            "token_usage": {"prompt_tokens": 3, "completion_tokens": 2},
            "model_name": model,
        }))
        return token_meter.stop_meter()

    first = asyncio.create_task(one("model-a"))
    second = asyncio.create_task(one("model-b"))
    await asyncio.sleep(0)
    ready.set()
    meters = await asyncio.gather(first, second)
    assert [meter.calls for meter in meters] == [1, 1]
    assert [set(meter.by_model) for meter in meters] == [{"model-a"}, {"model-b"}]


@pytest.mark.asyncio
async def test_resume_emits_usage_for_human_review(monkeypatch, test_user):
    monkeypatch.setattr(run_store, "get_run", lambda thread_id: SimpleNamespace(
        status=run_store.STATUS_PENDING_REVIEW, user_id=test_user.id,
        updated_at=datetime(2026, 11, 18, tzinfo=timezone.utc),
    ))

    async def fake_resume(thread_id, decision):
        meter = token_meter.get_active_meter()
        assert meter is not None
        meter.on_llm_end(SimpleNamespace(llm_output={
            "token_usage": {"prompt_tokens": 4, "completion_tokens": 1},
            "model_name": "resume-model",
        }))
        yield {"type": "complete", "thread_id": thread_id, "response": "ok"}

    monkeypatch.setattr(aiops.aiops_service, "resume", fake_resume)
    response = await aiops.review_run(
        "resume-usage", aiops.ReviewRequest(action="approve", expected_updated_at="2026-11-18T00:00:00+00:00"), test_user,
    )
    events = []
    async for item in response.body_iterator:
        if isinstance(item, dict) and item.get("data"):
            events.append(json.loads(item["data"]))
    await asyncio.sleep(0)
    usage = next(event for event in events if event.get("type") == "usage")
    assert usage["llm_calls"] == 1
    assert usage["input_tokens"] == 4


@pytest.mark.asyncio
async def test_detached_producer_failure_is_explicit_to_subscriber():
    async def broken():
        yield {"event": "message", "data": json.dumps({"type": "status", "thread_id": "failed-reader"})}
        raise OSError("checkpoint unreadable")
    rows = [row async for row in aiops._detached_events(broken())]
    events = [json.loads(row["data"]) for row in rows]
    assert events[-1]["type"] == "error"
    assert events[-1]["recoverable"] is True
    assert "checkpoint unreadable" not in events[-1]["message"]


@pytest.mark.asyncio
async def test_meter_starts_in_producer_context(monkeypatch, test_user):
    token_meter.stop_meter()
    async def execute(**kwargs):
        assert token_meter.get_active_meter() is not None
        yield {"type": "complete", "thread_id": "context"}
    monkeypatch.setattr(aiops.aiops_service, "execute", execute)
    response = await aiops.diagnose_stream(aiops.AIOpsRequest(query="context"), test_user)
    rows = [row async for row in response.body_iterator]
    assert token_meter.get_active_meter() is None
    assert any(json.loads(row["data"])["type"] == "usage" for row in rows)


@pytest.mark.asyncio
async def test_run_details_preserves_complete_event_context():
    from src.agent.aiops.graph import AIOpsService
    values = {
        "hypothesis_space": [{"id": "h1", "hypothesis": "downstream"}],
        "sidebar_branches": [{"id": "b1"}],
        "belief_history": [{"step": 1}],
        "evidence_source_availability": [{"source": "logs", "status": "unavailable"}],
    }
    service = object.__new__(AIOpsService)
    service._create_strategy = lambda: object()
    service._persistent_graph = AsyncMock(return_value=SimpleNamespace(aget_state=AsyncMock(
        return_value=SimpleNamespace(values=values))))
    result = await service.run_details("saved")
    for field, value in values.items():
        assert result[field] == value


@pytest.mark.asyncio
async def test_saved_report_with_missing_checkpoint_is_not_reported_as_available(store, test_user, monkeypatch):
    run_store.create_run("saved-report-only", test_user.id, "fault")
    run_store.mark_completed("saved-report-only", "saved report text")
    state = AsyncMock(return_value=SimpleNamespace(values={}, created_at=None))
    monkeypatch.setattr(aiops.aiops_service, "_persistent_graph", AsyncMock(return_value=SimpleNamespace(aget_state=state)))

    result = await aiops.get_run_status("saved-report-only", test_user)

    assert result["status"] == "completed"
    assert result["report"] == "saved report text"
    assert result["diagnosis"] is None
    assert result["details_status"] == "missing"


@pytest.mark.asyncio
async def test_checkpoint_setup_failure_closes_connection_and_allows_retry(tmp_path, monkeypatch):
    from contextlib import asynccontextmanager
    from src.agent.aiops.graph import AIOpsService, AsyncSqliteSaver

    first = SimpleNamespace(setup=AsyncMock(side_effect=OSError("temporarily unavailable")))
    second = SimpleNamespace(setup=AsyncMock())
    connections = iter([first, second])
    closed = []

    @asynccontextmanager
    async def connection(_path):
        saver = next(connections)
        try:
            yield saver
        finally:
            closed.append(saver)

    monkeypatch.setattr(AsyncSqliteSaver, "from_conn_string", connection)
    monkeypatch.setattr(settings, "AIOPS_CHECKPOINT_DB_PATH", str(tmp_path / "checkpoint.db"))
    service = AIOpsService()
    monkeypatch.setattr(service, "_build_graph", lambda strategy, checkpointer: checkpointer)
    try:
        with pytest.raises(OSError, match="temporarily unavailable"):
            await service._persistent_graph(None)
        assert closed == [first]
        assert await service._persistent_graph(None) is second
        second.setup.assert_awaited_once()
    finally:
        await service.close()
    assert closed == [first, second]


def test_resume_claim_is_durable_and_single_use(store):
    run_store.create_run("claim", 1, "故障")
    run_store.mark_pending_review("claim", "草稿")
    assert run_store.claim_resume("claim", run_store.STATUS_PENDING_REVIEW) is True
    assert run_store.get_run("claim").status == run_store.STATUS_RUNNING
    assert run_store.claim_resume("claim", run_store.STATUS_PENDING_REVIEW) is False


def test_resume_claim_rejects_old_revision_after_replanning(store):
    run_store.create_run("revision", 1, "故障")
    run_store.mark_pending_review("revision", "草稿1")
    old = run_store.get_run("revision")
    run_store.mark_pending_review("revision", "草稿2")
    assert not run_store.claim_resume("revision", old.status, old.updated_at)
    assert run_store.get_run("revision").report == "草稿2"


def test_resume_storage_failure_does_not_grant_execution(monkeypatch):
    monkeypatch.setattr(run_store, "SessionLocal", lambda: (_ for _ in ()).throw(OSError("offline")))
    assert not run_store.claim_resume("offline", run_store.STATUS_PENDING_REVIEW)


@pytest.mark.asyncio
async def test_expired_approval_preflight_cannot_overwrite_new_execution(store, monkeypatch, test_user):
    run_store.create_run("late-approval", test_user.id, "故障")
    run_store.mark_pending_terminal("late-approval", {"request_id": "r1"})
    async def verify(approval):
        assert run_store.claim_resume("late-approval", run_store.STATUS_PENDING_TERMINAL)
        raise aiops.TerminalApprovalStatusError("expired", status_code=410, terminal=True)
    monkeypatch.setattr(aiops, "verify_terminal_approval", verify)
    with pytest.raises(aiops.HTTPException) as error:
        await aiops.continue_run("late-approval", test_user)
    assert error.value.status_code == 409
    assert run_store.get_run("late-approval").status == run_store.STATUS_RUNNING


@pytest.mark.asyncio
async def test_continue_has_its_own_meter(monkeypatch, test_user):
    monkeypatch.setattr(run_store, "get_run", lambda _: SimpleNamespace(
        status=run_store.STATUS_PENDING_TERMINAL, user_id=test_user.id, terminal_approval={}, updated_at=None))
    monkeypatch.setattr(aiops, "verify_terminal_approval", AsyncMock())
    async def resume(*args):
        meter = token_meter.get_active_meter()
        assert meter is not None
        meter.on_llm_end(SimpleNamespace(llm_output={"usage": {"input_tokens": 5, "output_tokens": 2}}))
        yield {"type": "complete"}
    monkeypatch.setattr(aiops.aiops_service, "resume", resume)
    response = await aiops.continue_run("continue-meter", test_user)
    events = [json.loads(row["data"]) async for row in response.body_iterator]
    assert events[-1]["llm_calls"] == 1
    assert events[-1]["input_tokens"] == 5
    assert token_meter.get_active_meter() is None


@pytest.mark.asyncio
async def test_exception_emits_recoverable_error_then_usage():
    async def broken():
        token_meter.get_active_meter().on_llm_end(SimpleNamespace(llm_output={"usage": {"input_tokens": 2}}))
        raise OSError("private-path")
        yield
    events = [json.loads(row["data"]) async for row in aiops._metered_events(broken())]
    assert events[0]["recoverable"] is True
    assert "private-path" not in events[0]["message"]
    assert events[-1]["llm_calls"] == 1
    assert token_meter.get_active_meter() is None


@pytest.mark.asyncio
async def test_subscriber_disconnect_does_not_cancel_metered_work():
    release, done = asyncio.Event(), asyncio.Event()
    async def work():
        yield {"type": "status"}
        await release.wait()
        assert token_meter.get_active_meter() is not None
        done.set()
        yield {"type": "complete"}
    subscription = aiops._detached_events(aiops._metered_events(work()))
    await anext(subscription)
    await subscription.aclose()
    release.set()
    await asyncio.wait_for(done.wait(), timeout=2)
    await asyncio.sleep(0)
    assert token_meter.get_active_meter() is None


@pytest.mark.asyncio
async def test_shutdown_finishes_detached_diagnosis_before_closing_checkpoint(store, monkeypatch):
    from src.main import app
    from src.agent.aiops.graph import AIOpsService

    run_store.create_run("shutdown-owned", 1, "故障")
    service = object.__new__(AIOpsService)
    service._thread_runs = {}
    service._resume_locks = {}
    service._create_run_strategy = lambda _: object()
    service._persistent_graph = AsyncMock(return_value=object())
    entered = asyncio.Event()
    async def stream(*args):
        entered.set()
        yield {"type": "status", "thread_id": "shutdown-owned"}
        await asyncio.Event().wait()
    service._stream_events = stream
    monkeypatch.setattr(run_store, "create_run", lambda *args: None)
    # Resume uses a known durable thread id and exercises the same cancellation path.
    run_store.mark_pending_review("shutdown-owned", "保留草稿")
    checkpoint = SimpleNamespace(next=("human_review",), values={"response": "保留草稿"})
    service._thread_runs["shutdown-owned"] = (object(), SimpleNamespace(aget_state=AsyncMock(return_value=checkpoint)))
    subscription = aiops._detached_events(aiops._metered_events(service.resume("shutdown-owned", {"action": "approve"})))
    await anext(subscription)
    await subscription.aclose()
    monkeypatch.setattr(settings, "OPS_WATCH_ENABLED", False)
    async def close():
        assert not any(not task.done() for task in aiops._diagnosis_tasks)
        assert run_store.get_run("shutdown-owned").status == "failed"
    monkeypatch.setattr(aiops.aiops_service, "close", close)
    try:
        async with app.router.lifespan_context(app):
            await asyncio.wait_for(entered.wait(), timeout=2)
    finally:
        tasks = list(aiops._diagnosis_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    assert "保留草稿" in run_store.get_run("shutdown-owned").report


@pytest.mark.asyncio
async def test_two_service_instances_cannot_resume_the_same_review(store):
    from src.agent.aiops.graph import AIOpsService, NODE_HUMAN_REVIEW
    from src.database.models import AiopsApproval
    run_store.create_run("parallel-resume", 1, "故障")
    run_store.mark_pending_review("parallel-resume", "草稿")
    entered, release = asyncio.Event(), asyncio.Event()
    checkpoint = SimpleNamespace(next=(NODE_HUMAN_REVIEW,), values={"response": "草稿"})
    graph = SimpleNamespace(aget_state=AsyncMock(side_effect=lambda config: checkpoint))
    calls = []

    async def stream(*args):
        calls.append(args)
        entered.set()
        await release.wait()
        checkpoint.next = ()
        yield {"type": "status", "message": "done"}

    services = []
    for _ in range(2):
        service = object.__new__(AIOpsService)
        service._thread_runs = {"parallel-resume": (object(), graph)}
        service._resume_locks = {}
        service._stream_events = stream
        services.append(service)

    async def collect(service):
        return [event async for event in service.resume("parallel-resume", {"action": "approve", "reviewer_id": 1})]

    first = asyncio.create_task(collect(services[0]))
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        second = asyncio.create_task(collect(services[1]))
        await asyncio.sleep(0)
        assert run_store.get_run("parallel-resume").status == run_store.STATUS_RUNNING
        assert len(calls) == 1
    finally:
        release.set()
        await first
        if 'second' in locals():
            other = await second
    assert other[-1]["stage"] == "resume_conflict"
    with store() as db:
        assert db.query(AiopsApproval).count() == 1


@pytest.mark.asyncio
async def test_completed_resumes_release_per_run_locks(store):
    from src.agent.aiops.graph import AIOpsService, NODE_HUMAN_REVIEW

    service = object.__new__(AIOpsService)
    service._thread_runs = {}
    service._resume_locks = {}

    async def complete(*args):
        yield {"type": "status", "message": "done"}

    service._stream_events = complete
    for index in range(20):
        thread_id = f"resume-lock-{index}"
        run_store.create_run(thread_id, 1, "failure")
        run_store.mark_pending_review(thread_id, "draft")
        checkpoint = SimpleNamespace(next=(NODE_HUMAN_REVIEW,), values={"response": "draft"})
        final_state = SimpleNamespace(next=(), values={"response": "completed report"})
        graph = SimpleNamespace(aget_state=AsyncMock(side_effect=[checkpoint, final_state]))
        service._thread_runs[thread_id] = (object(), graph)

        events = [event async for event in service.resume(
            thread_id, {"action": "approve", "reviewer_id": 1})]

        assert events[-1]["type"] == "complete"
        assert run_store.get_run(thread_id).status == run_store.STATUS_COMPLETED
        assert thread_id not in service._resume_locks


@pytest.mark.asyncio
async def test_active_resume_lock_survives_duplicate_submission_until_release(store):
    from src.agent.aiops.graph import AIOpsService, NODE_HUMAN_REVIEW
    from src.database.models import AiopsApproval

    thread_id = "resume-lock-active"
    run_store.create_run(thread_id, 1, "failure")
    run_store.mark_pending_review(thread_id, "draft")
    entered, release = asyncio.Event(), asyncio.Event()
    checkpoint = SimpleNamespace(next=(NODE_HUMAN_REVIEW,), values={"response": "draft"})
    final_state = SimpleNamespace(next=(), values={"response": "completed report"})
    graph = SimpleNamespace(aget_state=AsyncMock(side_effect=[checkpoint, final_state]))
    service = object.__new__(AIOpsService)
    service._thread_runs = {thread_id: (object(), graph)}
    service._resume_locks = {}

    async def stream(*args):
        entered.set()
        await release.wait()
        checkpoint.next = ()
        yield {"type": "status", "message": "done"}

    service._stream_events = stream

    async def collect():
        return [event async for event in service.resume(
            thread_id, {"action": "approve", "reviewer_id": 1})]

    first = asyncio.create_task(collect())
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        lock = service._resume_locks[thread_id]
        duplicate = [event async for event in service.resume(
            thread_id, {"action": "approve", "reviewer_id": 1})]
        assert duplicate[-1]["stage"] == "resume_conflict"
        assert service._resume_locks[thread_id] is lock and lock.locked()
    finally:
        release.set()
    assert (await first)[-1]["type"] == "complete"
    assert thread_id not in service._resume_locks
    with store() as db:
        assert db.query(AiopsApproval).count() == 1


@pytest.mark.parametrize("session_id", ["a/b", "a" * 129, "../escape"], ids=["slash", "oversize", "path"])
def test_session_prefix_cannot_create_unreadable_run_ids(session_id):
    with pytest.raises(ValidationError):
        aiops.AIOpsRequest(query="故障", session_id=session_id)


@pytest.mark.asyncio
async def test_run_reread_returns_original_input_and_server_times(store, test_user, monkeypatch):
    run_store.create_run("reread", test_user.id, "原始故障描述")
    monkeypatch.setattr(aiops.aiops_service, "run_details", AsyncMock(return_value={"diagnosis": None}))
    result = await aiops.get_run_status("reread", test_user)
    assert result["query"] == "原始故障描述"
    assert result["created_at"].endswith("+00:00")
    assert result["updated_at"].endswith("+00:00")


@pytest.mark.asyncio
async def test_checkpoint_read_failure_preserves_durable_report(store, test_user, monkeypatch):
    run_store.create_run("checkpoint-error", test_user.id, "故障")
    run_store.mark_completed("checkpoint-error", "持久化报告")
    monkeypatch.setattr(aiops.aiops_service, "run_details", AsyncMock(side_effect=OSError("offline")))
    result = await aiops.get_run_status("checkpoint-error", test_user)
    assert result["report"] == "持久化报告"
    assert result["details_status"] == "unavailable"


@pytest.mark.asyncio
async def test_status_read_retries_when_run_revision_changes_during_checkpoint_read(test_user, monkeypatch):
    from types import SimpleNamespace
    first = SimpleNamespace(thread_id="moving", status="running", report="", query="故障",
                            created_at=datetime.now(timezone.utc), updated_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
                            terminal_approval=None, user_id=test_user.id)
    second = SimpleNamespace(**{**first.__dict__, "status": "completed", "report": "最终报告",
                                "updated_at": datetime(2026, 1, 1, 0, 0, 1, tzinfo=timezone.utc)})
    reads = iter([first, second, second])
    monkeypatch.setattr(aiops, "_owned_run", lambda thread_id, user: next(reads))
    details = iter([
        {"diagnosis": None, "investigation": None, "knowledge_references": []},
        {"diagnosis": {"kind": "confirmed_cause"}, "investigation": {"status": "done"}, "knowledge_references": []},
    ])
    monkeypatch.setattr(aiops.aiops_service, "run_details", AsyncMock(side_effect=lambda _: next(details)))
    result = await aiops.get_run_status("moving", test_user)
    assert result["status"] == "completed"
    assert result["report"] == "最终报告"
    assert result["diagnosis"]["kind"] == "confirmed_cause"


@pytest.mark.asyncio
async def test_unstable_checkpoint_read_returns_latest_durable_status_without_stale_details(test_user, monkeypatch):
    rows = [SimpleNamespace(thread_id="moving", user_id=test_user.id, status=status, report=report,
                            query="故障", created_at=None, updated_at=datetime(2026, 1, 1, 0, 0, index), terminal_approval=None)
            for index, (status, report) in enumerate([("pending_review", "旧草稿"), ("running", "旧草稿"), ("completed", "最终报告")])]
    reads = iter(rows)
    monkeypatch.setattr(aiops, "_owned_run", lambda *_: next(reads))
    monkeypatch.setattr(aiops.aiops_service, "run_details", AsyncMock(return_value={"diagnosis": {"kind": "old"}}))
    result = await aiops.get_run_status("moving", test_user)
    assert result["status"] == "completed" and result["report"] == "最终报告"
    assert result["details_status"] == "unavailable" and result["diagnosis"] is None


@pytest.mark.asyncio
async def test_api_always_uses_persisted_runs(monkeypatch, test_user):
    arguments = []
    async def fake_execute(**kwargs):
        arguments.append(kwargs)
        yield {"type": "complete", "thread_id": "persisted", "response": "ok"}
    monkeypatch.setattr(aiops.aiops_service, "execute", fake_execute)
    response = await aiops.diagnose_stream(aiops.AIOpsRequest(query="故障"), test_user)
    async for _ in response.body_iterator:
        pass
    assert arguments[0]["persist_run"] is True


def test_database_unavailability_is_not_not_found(client, auth_headers, monkeypatch):
    monkeypatch.setattr(run_store, "SessionLocal", lambda: (_ for _ in ()).throw(OSError("offline")))
    result = client.get("/api/v1/aiops/runs/unavailable", headers=auth_headers)
    assert result.status_code == 503


def test_finished_run_drops_obsolete_terminal_approval(store):
    run_store.create_run("old-approval", 1, "故障")
    run_store.mark_pending_terminal("old-approval", {"request_id": "old"})
    run_store.mark_completed("old-approval", "报告")
    assert run_store.get_run("old-approval").terminal_approval is None


def test_required_state_write_failure_does_not_report_success(monkeypatch):
    monkeypatch.setattr(run_store, "SessionLocal", lambda: (_ for _ in ()).throw(OSError("offline")))
    with pytest.raises(OSError):
        run_store.mark_pending_review("unavailable", "草稿")


def test_expired_evidence_from_the_future_is_not_fresh(store):
    from src.probe.protocol import evidence
    future = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    raw = evidence(target_id="t", operation="inventory", payload={}, collected_at=future)
    eid = run_store.add_evidence("future", 1, "t", "inventory", raw)
    assert run_store.list_evidence("future", 1)[0]["fresh"] is False
    assert run_store.get_evidence("future", eid, 1)["fresh"] is False


def test_raw_file_tampering_is_explicit_in_the_evidence_view(store):
    import json
    from pathlib import Path
    from src.probe.protocol import evidence
    raw = evidence(target_id="t", operation="inventory", payload={"count": 1})
    eid = run_store.add_evidence("raw-tamper", 1, "t", "inventory", raw)
    row = run_store.get_evidence("raw-tamper", eid, 1)
    Path(row["raw_ref"]).write_text(json.dumps({**raw, "payload": {"count": 999}}), encoding="utf-8")
    result = run_store.get_evidence("raw-tamper", eid, 1, include_raw=True)
    assert result["raw"] is None
    assert result["raw_status"] == "integrity_failed"


def test_knowledge_reference_can_locate_a_chunk_after_the_first_page(client, auth_headers, db, test_user):
    from src.database.models import KnowledgeBase, KnowledgeDocument, DocumentChunk
    kb = KnowledgeBase(kb_uid="reference-kb", name="reference", owner_id=test_user.id)
    db.add(kb)
    db.flush()
    doc = KnowledgeDocument(doc_uid="reference-doc", kb_id=kb.id, filename="reference.md", file_path="unused", file_type="md", status=2)
    db.add(doc)
    db.flush()
    db.add_all([DocumentChunk(chunk_uid=f"reference-{i}", doc_id=doc.id, content=f"段落{i}", vector_id="") for i in range(101)])
    db.commit()
    result = client.get(f"/api/v1/knowledge-bases/documents/{doc.id}/chunks?chunk_uid=reference-100&limit=1", headers=auth_headers)
    assert result.status_code == 200
    assert [row["chunk_uid"] for row in result.json()] == ["reference-100"]
    legacy_list = client.get(f"/api/v1/knowledge-bases/documents/{doc.id}/chunks?limit=1", headers=auth_headers)
    assert legacy_list.status_code == 200 and len(legacy_list.json()) == 1


def test_startup_migration_preserves_legacy_evidence_and_adds_stored_hash(tmp_path, monkeypatch):
    import importlib
    from sqlalchemy import create_engine, inspect, text
    main = importlib.import_module("src.main")
    legacy = create_engine(f"sqlite:///{tmp_path / 'legacy.db'}")
    try:
        with legacy.begin() as connection:
            connection.execute(text("CREATE TABLE aiops_evidence (id INTEGER PRIMARY KEY, raw_hash VARCHAR(80))"))
            connection.execute(text("INSERT INTO aiops_evidence (id, raw_hash) VALUES (1, 'sha256:original')"))
        monkeypatch.setattr(main, "engine", legacy)
        main._migrate_schema()
        main._migrate_schema()
        column = next(c for c in inspect(legacy).get_columns("aiops_evidence") if c["name"] == "stored_hash")
        assert column["nullable"] is True
        with legacy.connect() as connection:
            assert connection.execute(text("SELECT raw_hash, stored_hash FROM aiops_evidence WHERE id=1")).one() == ("sha256:original", None)
    finally:
        legacy.dispose()


@pytest.mark.parametrize("secret", [False, True], ids=["verifiable-legacy", "redacted-legacy"])
def test_legacy_evidence_without_stored_hash_remains_explicit(store, secret):
    from src.database.models import AiopsEvidence
    from src.probe.protocol import evidence
    raw = evidence(target_id="t", operation="inventory", payload={"count": 1, **({"password": "private"} if secret else {})})
    eid = run_store.add_evidence("legacy", 1, "t", "inventory", raw)
    with store() as db:
        db.query(AiopsEvidence).filter_by(evidence_id=eid).update({"stored_hash": None})
        db.commit()
    result = run_store.get_evidence("legacy", eid, 1, include_raw=True)
    assert result["raw_status"] == ("integrity_failed" if secret else "available")
    assert (result["raw"] is None) is secret

@pytest.mark.asyncio
async def test_planner_model_failure_preserves_evidence_source_availability(monkeypatch):
    import importlib
    module = importlib.import_module('src.agent.aiops.planner')
    log_tool = SimpleNamespace(name='search_log', description='logs', args={}, ainvoke=AsyncMock())
    monkeypatch.setattr(settings, 'PROBE_ENABLED', False)
    monkeypatch.setattr(module, 'load_agent_tools', AsyncMock(return_value=([log_tool], None)))
    monkeypatch.setattr(module, 'can_read_run_evidence', lambda *a: False)
    monkeypatch.setattr(module, 'resolve_target', lambda *a: {})
    monkeypatch.setattr(module, '_audited_experience', AsyncMock(return_value=''))
    monkeypatch.setattr(module, 'create_agent_llm', lambda **k: object())
    monkeypatch.setattr(module, 'ainvoke_structured', AsyncMock(side_effect=RuntimeError('planner unavailable')))

    update = await module.planner({'input': '检查故障', 'terminal_enabled': False})

    # 经验检索的调用记录也会进入就绪核对，checked_at 是运行时刻，故只比对来源与可用性。
    expected = module.source_availability([log_tool], [])
    actual = update['evidence_source_availability']
    assert [(item['source'], item['available']) for item in actual] == \
        [(item['source'], item['available']) for item in expected]
    assert next(item for item in actual if item['source'] == 'knowledge')['checked_at']
    assert next(item for item in update['evidence_source_availability'] if item['source'] == 'logs')['available']
    assert update['investigation_tools'] == module.investigation_tool_catalog([log_tool])


@pytest.mark.asyncio
@pytest.mark.parametrize('event_type,metric_result', [
    ('complete', 'success'), ('error', 'failed'), ('pending_review', 'pending_review'),
    ('pending_terminal_approval', 'pending_terminal'),
])
async def test_initial_stream_counts_the_actual_outcome(monkeypatch, test_user, event_type, metric_result):
    async def execute(**kwargs):
        yield {'type': event_type}
    counter = Mock()
    monkeypatch.setattr(aiops, 'AIOPS_DIAGNOSIS_TOTAL', counter)
    monkeypatch.setattr(aiops.aiops_service, 'execute', execute)
    response = await aiops.diagnose_stream(aiops.AIOpsRequest(query='网关不通'), test_user)
    events = [json.loads(row['data']) async for row in response.body_iterator]
    assert [event['type'] for event in events] == [event_type, 'usage']
    counter.labels.assert_called_once_with(result=metric_result)


@pytest.mark.asyncio
async def test_initial_stream_closes_service_iterator_before_usage(monkeypatch, test_user):
    closed = asyncio.Event()
    async def execute(**kwargs):
        try:
            yield {'type': 'complete'}
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            closed.set()
    iterator = execute()
    monkeypatch.setattr(aiops.aiops_service, 'execute', lambda **kwargs: iterator)
    try:
        response = await aiops.diagnose_stream(aiops.AIOpsRequest(query='网关不通'), test_user)
        async for row in response.body_iterator:
            if json.loads(row['data'])['type'] == 'usage':
                assert closed.is_set()
    finally:
        await iterator.aclose()
