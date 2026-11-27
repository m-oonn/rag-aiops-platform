"""Bind a report review to the exact draft that the reviewer saw; no real graph."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.orm import sessionmaker

from src.agent.aiops import run_store
from src.agent.aiops.graph import AIOpsService
from src.api.routers import aiops


@pytest.fixture
def store(engine, monkeypatch):
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(run_store, "SessionLocal", factory)
    return factory


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["approve", "reject"])
async def test_review_endpoint_rejects_a_previous_draft_revision(store, test_user, action):
    run_store.create_run("review-revision", test_user.id, "故障")
    run_store.mark_pending_review("review-revision", "用户读过的草稿")
    revision = run_store._utc_iso(run_store.get_run("review-revision").updated_at)
    run_store.mark_pending_review("review-revision", "另一标签页补查后的新草稿")
    with pytest.raises(aiops.HTTPException) as error:
        await aiops.review_run("review-revision", aiops.ReviewRequest(
            action=action, expected_updated_at=revision), test_user)
    assert error.value.status_code == 409
    assert run_store.get_run("review-revision").report == "另一标签页补查后的新草稿"


@pytest.mark.asyncio
async def test_delayed_review_cannot_claim_a_new_pending_revision(store):
    run_store.create_run("delayed-review", 1, "故障")
    run_store.mark_pending_review("delayed-review", "第一版")
    revision = run_store._utc_iso(run_store.get_run("delayed-review").updated_at)
    run_store.mark_pending_review("delayed-review", "第二版")
    graph = SimpleNamespace(aget_state=AsyncMock(return_value=SimpleNamespace(
        next=("human_review",), values={"response": "第二版"})))
    service = object.__new__(AIOpsService)
    service._thread_runs = {"delayed-review": (object(), graph)}
    called = []
    async def stream(*args):
        called.append(args)
        yield {"type": "status"}
    service._stream_events = stream
    events = [event async for event in service._resume("delayed-review", {
        "action": "approve", "reviewer_id": 1, "expected_updated_at": revision})]
    assert called == []
    assert events[-1]["stage"] == "resume_conflict"
    assert run_store.get_run("delayed-review").status == "pending_review"


def test_pending_review_event_supplies_the_saved_revision(store):
    run_store.create_run("review-event", 1, "故障")
    revision = run_store.mark_pending_review("review-event", "草稿")
    event = object.__new__(AIOpsService)._yield_pending_review("review-event", "草稿", revision)
    assert event.get("expected_updated_at") == run_store._utc_iso(run_store.get_run("review-event").updated_at)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["new_terminal", "report_review"])
async def test_queued_terminal_continue_does_not_resume_a_different_approval(store, monkeypatch, test_user, change):
    from src.agent.aiops.graph import NODE_HUMAN_REVIEW, NODE_TERMINAL_REVIEW

    thread_id = "queued-terminal"
    run_store.create_run(thread_id, test_user.id, "故障")
    run_store.mark_pending_terminal(thread_id, {"request_id": "original"})
    verify = AsyncMock()
    monkeypatch.setattr(aiops, "verify_terminal_approval", verify)
    monkeypatch.setattr("src.agent.aiops.graph.verify_terminal_approval", verify)
    checkpoint = SimpleNamespace(next=(NODE_TERMINAL_REVIEW,), values={
        "terminal_approval": {"request_id": "replacement"}})
    graph = SimpleNamespace(aget_state=AsyncMock(return_value=checkpoint))
    service = object.__new__(AIOpsService)
    service._resume_locks = {}
    service._thread_runs = {thread_id: (object(), graph)}
    executed = []

    async def stream(*args):
        executed.append(args)
        yield {"type": "status"}

    service._stream_events = stream
    monkeypatch.setattr(aiops, "aiops_service", service)
    response = await aiops.continue_run(thread_id, test_user)
    if change == "new_terminal":
        run_store.mark_pending_terminal(thread_id, {"request_id": "replacement"})
    else:
        run_store.mark_pending_review(thread_id, "新草稿")
        checkpoint.next = (NODE_HUMAN_REVIEW,)
        checkpoint.values = {"report": "新草稿"}
    before = run_store.get_run(thread_id)
    events = [aiops.json.loads(row["data"]) async for row in response.body_iterator]
    assert executed == []
    assert verify.await_count == 1
    assert events[0]["stage"] == "resume_conflict"
    assert events[0]["recoverable"] is True
    after = run_store.get_run(thread_id)
    assert (after.status, after.updated_at, after.report, after.terminal_approval) == (
        before.status, before.updated_at, before.report, before.terminal_approval)
