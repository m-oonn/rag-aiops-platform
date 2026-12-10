"""运维诊断 Agent 的独立 SSE 端点(简历版)。

为什么独立端点、不接进 chat/rag_service:
  - rag_service.query() 已改为 async,但 Plan-Execute-Replan 图仍需要独立 async 流式控制;
  - 诊断过程要实时推给前端(计划→逐步执行→报告),SSE 最自然;
  - 解耦: 运维诊断自成一路,不动现有 RAG 链路,demo 时单独展示。
"""

import asyncio
import json
import re
import time
from contextlib import aclosing
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, field_validator
from sse_starlette.sse import EventSourceResponse

from src.agent.aiops import aiops_service, run_store
from src.api.dependencies import get_current_user, require_admin
from src.database.sql_session import get_db
from sqlalchemy.orm import Session
from src.database.models import User
from src.agent.aiops.termcp_tools import TerminalApprovalStatusError, verify_terminal_approval
from src.settings import settings
from src.utils.logger import logger
from src.utils.metrics import (
    AIOPS_DIAGNOSIS_TOTAL,
    AIOPS_DIAGNOSIS_DURATION,
    AIOPS_ACTIVE_DIAGNOSES,
)

router = APIRouter()
_diagnosis_tasks: set[asyncio.Task] = set()


async def shutdown_diagnoses() -> None:
    """Finish cancellation and persist interrupted runs before closing checkpoints."""
    tasks = list(_diagnosis_tasks)
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


async def _detached_events(events):
    """Disconnect only the subscriber; the owned run keeps persisting its work."""
    queue = asyncio.Queue()
    end = object()
    connected = True

    async def produce():
        try:
            async for event in events:
                if connected:
                    queue.put_nowait(event)
        except Exception:
            logger.exception("[aiops] 后台诊断流异常")
            if connected:
                queue.put_nowait({"event": "message", "data": json.dumps({
                    "type": "error", "stage": "stream_exception", "recoverable": True,
                    "message": "诊断连接发生异常，请重新读取已保存状态后继续",
                }, ensure_ascii=False)})
        finally:
            queue.put_nowait(end)

    task = asyncio.create_task(produce())
    _diagnosis_tasks.add(task)
    task.add_done_callback(_diagnosis_tasks.discard)
    try:
        while True:
            event = await queue.get()
            if event is end:
                break
            yield event
    finally:
        connected = False


async def _metered_events(events):
    """Own measurement in the task doing work, including review and continue."""
    from src.utils.token_meter import start_meter, stop_meter
    meter = start_meter()
    started = time.monotonic()
    try:
        async for event in events:
            yield {"event": "message", "data": json.dumps(event, ensure_ascii=False)}
    except Exception:
        logger.exception("[aiops] 诊断流读取失败")
        yield {"event": "message", "data": json.dumps({
            "type": "error", "stage": "stream_exception", "recoverable": True,
            "message": "诊断连接发生异常，请重新读取已保存状态后继续",
        }, ensure_ascii=False)}
    finally:
        stop_meter()
    usage = {**meter.as_dict(), "elapsed_s": round(time.monotonic() - started, 2)}
    yield {"event": "message", "data": json.dumps({"type": "usage", **usage}, ensure_ascii=False)}


class AIOpsRequest(BaseModel):
    """诊断请求。"""

    query: str = Field(min_length=1, max_length=12000)
    session_id: str | None = Field(default=None, max_length=128, pattern=r"^[A-Za-z0-9_.-]+$")
    terminal_enabled: bool = False

    @field_validator("query")
    @classmethod
    def nonblank_query(cls, value):
        if not value.strip():
            raise ValueError("请描述故障现象")
        return value.strip()


@router.post("")
async def diagnose_stream(
    request: AIOpsRequest,
    current_user: User = Depends(get_current_user),
):
    """故障诊断(流式 SSE)。

    事件流(event: message, data: JSON):
      {type: plan}          计划已制定
      {type: step_complete} 每步执行完成
      {type: report}        最终报告
      {type: complete}      诊断结束(带完整 response)
      {type: error}         出错
    """
    session_id = request.session_id or "default"
    if request.terminal_enabled and not settings.TERMCP_ENABLED:
        raise HTTPException(status_code=503, detail="受控终端诊断尚未启用")
    async def event_generator():
        start_time = time.monotonic()
        AIOPS_ACTIVE_DIAGNOSES.inc()
        final_result = "failed"
        outcomes = {"complete": "success", "error": "failed", "pending_review": "pending_review",
                    "pending_terminal_approval": "pending_terminal"}
        try:
            async with aclosing(aiops_service.execute(
                user_input=request.query, session_id=session_id,
                user_id=current_user.id,
                terminal_enabled=request.terminal_enabled,
                persist_run=True,
            )) as events:
                async for event in events:
                    outcome = outcomes.get(event.get("type"))
                    if outcome is not None:
                        final_result = outcome
                    yield event
                    if outcome in {"success", "failed"}:
                        break
        except asyncio.CancelledError:
            final_result = "interrupted"
            raise
        except Exception as e:
            logger.error(f"[aiops] SSE 流异常: {e}", exc_info=True)
            yield {"type": "error", "stage": "stream_exception", "recoverable": True,
                   "message": "诊断连接发生异常，请重新读取已保存状态后继续"}
        finally:
            # Prometheus 业务指标:诊断结果 + 耗时 + 活跃数
            duration = time.monotonic() - start_time
            AIOPS_DIAGNOSIS_TOTAL.labels(result=final_result).inc()
            AIOPS_DIAGNOSIS_DURATION.observe(duration)
            AIOPS_ACTIVE_DIAGNOSES.dec()
            logger.info(f"[aiops] 诊断结束 result={final_result} duration={duration:.2f}s")

    return EventSourceResponse(_detached_events(_metered_events(event_generator())))


def _owned_run(thread_id: str, user: User):
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", thread_id):
        raise HTTPException(status_code=400, detail="thread_id 非法")
    try:
        run = run_store.get_run(thread_id)
        owned = run and (run.user_id == user.id or (
            run.user_id is None and getattr(user, "role", "user") == "admin"
            and run_store.is_watch_run(thread_id)
        ))
    except run_store.RunReadError as exc:
        raise HTTPException(status_code=503, detail="诊断记录暂不可读取") from exc
    if not owned:
        raise HTTPException(status_code=404, detail="诊断不存在")
    return run


async def _owned_run_async(thread_id: str, user: User):
    """async 端点专用包装：`_owned_run` 里是同步 SQLAlchemy 查询。

    直接调用会占住事件循环（每次 1~2 次 session + query，鉴权失败时还会
    多查一次 watch 关联表），因此统一丢进线程池。
    """
    return await asyncio.to_thread(_owned_run, thread_id, user)


class ReviewRequest(BaseModel):
    action: Literal["approve", "reject"]
    instruction: str | None = Field(default=None, max_length=4000)
    expected_updated_at: str = Field(min_length=10, max_length=64)

    @field_validator("expected_updated_at")
    @classmethod
    def valid_review_revision(cls, value):
        revision = run_store._parse_utc(value)
        if revision is None:
            raise ValueError("审核版本无效，请重新读取诊断")
        return run_store._utc_iso(revision)


class ExperienceReviewRequest(BaseModel):
    action: Literal["publish", "reject", "withdraw"]
    note: str = Field(min_length=1, max_length=4000, pattern=r"\S")
    kb_id: int | None = Field(default=None, gt=0)


@router.get("/runs/{thread_id}/experience")
def get_experience(thread_id: str, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    from src.agent.aiops.experience import find_candidate, candidate_view
    _owned_run(thread_id, current_user)
    return {"experience": candidate_view(db, find_candidate(db, thread_id))}


@router.post("/runs/{thread_id}/experience")
def create_experience(thread_id: str, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    from src.agent.aiops.experience import capture_candidate, candidate_view, ExperienceConflict
    run = _owned_run(thread_id, current_user)
    try:
        row = capture_candidate(db, run)
        db.commit()
        return {"experience": candidate_view(db, row)}
    except ExperienceConflict as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/runs/{thread_id}/experience/review")
def review_experience(thread_id: str, request: ExperienceReviewRequest,
                      current_user: User = Depends(require_admin), db: Session = Depends(get_db)):
    from src.agent.aiops.experience import find_candidate, review_candidate, candidate_view, ExperienceConflict
    _owned_run(thread_id, current_user)
    row = find_candidate(db, thread_id)
    if row is None:
        raise HTTPException(status_code=409, detail="经验候选不存在，请先生成候选")
    try:
        row = review_candidate(db, row, reviewer_id=current_user.id, **request.model_dump())
        return {"experience": candidate_view(db, row)}
    except PermissionError as exc:
        db.rollback()
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ExperienceConflict as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        db.rollback()
        logger.warning("[aiops] 经验审核发布失败(error_type=%s)", type(exc).__name__)
        raise HTTPException(status_code=503, detail="经验发布失败，未发布内容不会进入检索") from exc


@router.post("/runs/{thread_id}/review")
async def review_run(thread_id: str, request: ReviewRequest,
                     current_user: User = Depends(get_current_user)):
    run = await _owned_run_async(thread_id, current_user)
    if run.status != run_store.STATUS_PENDING_REVIEW:
        raise HTTPException(status_code=409, detail="诊断当前不处于报告待审状态")
    if request.expected_updated_at != run_store._utc_iso(run.updated_at):
        raise HTTPException(status_code=409, detail="报告版本已变化，请重新读取并复核新草稿")
    decision = {**request.model_dump(), "reviewer_id": current_user.id, "expected_status": run.status}
    return EventSourceResponse(_detached_events(_metered_events(aiops_service.resume(thread_id, decision))))


@router.get("/runs")
def list_user_runs(
    limit: int = Query(default=100, ge=1, le=100),
    offset: int = Query(default=0, ge=0, le=100000),
    stable_order: bool = Query(default=False),
    before_id: int | None = Query(default=None, ge=1),
    current_user: User = Depends(get_current_user),
):
    if (stable_order and offset) or (before_id is not None and not stable_order):
        raise HTTPException(status_code=422, detail="游标分页须启用稳定顺序，且不同时传入偏移量")
    try:
        runs = run_store.list_runs(
            current_user.id, limit=limit + int(stable_order), offset=offset,
            stable_order=stable_order, before_id=before_id,
        )
    except run_store.RunReadError as exc:
        raise HTTPException(status_code=503, detail="诊断历史暂不可读取") from exc
    result = {"runs": [{
        "thread_id": run.thread_id,
        "query": run.query,
        "status": run.status,
        "created_at": run_store._utc_iso(run.created_at),
        "updated_at": run_store._utc_iso(run.updated_at),
    } for run in runs[:limit]]}
    if stable_order:
        result["next_before_id"] = runs[limit - 1].id if len(runs) > limit else None
    return result


@router.get("/runs/{thread_id}")
async def get_run_status(thread_id: str, current_user: User = Depends(get_current_user)):
    run = await _owned_run_async(thread_id, current_user)
    details = None
    for attempt in range(2):
        revision = run.updated_at
        try:
            details = {"details_status": "available", **await aiops_service.run_details(thread_id)}
        except Exception as exc:
            logger.warning("[aiops] 诊断详情暂不可读取(thread=%s, error_type=%s)", thread_id, type(exc).__name__)
            details = {"diagnosis": None, "investigation": None, "knowledge_references": [], "details_status": "unavailable"}
        latest = await _owned_run_async(thread_id, current_user)
        if latest.updated_at == revision:
            run = latest
            break
        if attempt == 1:
            details = {"diagnosis": None, "investigation": None, "knowledge_references": [], "details_status": "unavailable"}
        run = latest
    approval = run.terminal_approval if run.status == run_store.STATUS_PENDING_TERMINAL and isinstance(run.terminal_approval, dict) else None
    return {
        "thread_id": run.thread_id,
        "status": run.status,
        "report": run.report,
        "query": run.query,
        "created_at": run_store._utc_iso(run.created_at),
        "updated_at": run_store._utc_iso(run.updated_at),
        "terminal_approval": approval,
        "termcp_ui_url": settings.TERMCP_UI_URL if approval else None,
        **details,
    }


@router.post("/runs/{thread_id}/continue")
async def continue_run(thread_id: str, current_user: User = Depends(get_current_user)):
    run = await _owned_run_async(thread_id, current_user)
    if run.status == run_store.STATUS_PENDING_TERMINAL:
        try:
            await verify_terminal_approval(run.terminal_approval or {})
        except TerminalApprovalStatusError as exc:
            if exc.terminal:
                marked = await asyncio.to_thread(
                    run_store.fail_pending, thread_id, run.status, run.updated_at, str(exc)
                )
                if not marked:
                    raise HTTPException(status_code=409, detail="诊断状态已变化，请重新读取后继续") from exc
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
        decision = {"action": "approve", "expected_status": run.status,
                    "expected_updated_at": run_store._utc_iso(run.updated_at)}
    elif run.status == run_store.STATUS_PENDING_REVIEW:
        raise HTTPException(status_code=409, detail="此诊断等待的不是 Termcp 命令审批")
    else:
        raise HTTPException(status_code=409, detail="诊断当前不处于可续跑状态")

    return EventSourceResponse(_detached_events(_metered_events(aiops_service.resume(thread_id, decision))))


@router.get("/runs/{thread_id}/steps")
async def get_run_steps(
    thread_id: str,
    current_user: User = Depends(get_current_user),
):
    """诊断步级快照（B3：回放/审计数据源）。

    快照由 AIOpsService 在图执行时落库（ENABLE_STEP_SNAPSHOTS 开启时）；
    未开启或无记录时返回空列表。
    """
    run = await _owned_run_async(thread_id, current_user)
    try:
        steps = await asyncio.to_thread(run_store.list_step_snapshots, thread_id)
    except run_store.StepSnapshotReadError as exc:
        raise HTTPException(status_code=503, detail="步骤快照暂不可读取") from exc
    status = ("write_failed" if run.degraded == "step_snapshot_write_failed" else
              "partial" if any(row.get("status") == "corrupt" for row in steps) else
              "available" if steps else "empty" if settings.ENABLE_STEP_SNAPSHOTS else "disabled")
    return {"thread_id": thread_id, "total": len(steps), "steps": steps, "status": status}


@router.get("/runs/{thread_id}/tool-calls")
async def get_run_tool_calls(thread_id: str, current_user: User = Depends(get_current_user)):
    """Return the redacted per-call execution ledger for an owned run."""
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", thread_id):
        raise HTTPException(status_code=400, detail="thread_id 非法")
    try:
        run = await asyncio.to_thread(run_store.get_run, thread_id)
    except run_store.RunReadError as exc:
        raise HTTPException(status_code=503, detail="工具调用审计记录暂不可读取") from exc
    if run:
        await _owned_run_async(thread_id, current_user)
    try:
        calls = await asyncio.to_thread(
            run_store.list_tool_calls, thread_id, run.user_id if run else current_user.id
        )
    except run_store.ToolCallAuditReadError as exc:
        raise HTTPException(status_code=503, detail="工具调用审计记录暂不可读取") from exc
    if not run and not calls:
        raise HTTPException(status_code=404, detail="诊断不存在")
    return {"thread_id": thread_id, "total": len(calls), "tool_calls": calls}


@router.get("/runs/{thread_id}/evidence")
async def get_run_evidence(thread_id: str, current_user: User = Depends(get_current_user)):
    """Return the redacted evidence ledger for an owned run."""
    run = await _owned_run_async(thread_id, current_user)
    try:
        rows = await asyncio.to_thread(run_store.list_evidence, thread_id, run.user_id)
    except Exception as exc:
        raise HTTPException(status_code=503, detail="证据台账暂不可读取") from exc
    return {"thread_id": thread_id, "total": len(rows), "evidence": rows,
            "can_read_raw": getattr(current_user, "role", "user") in {"admin", "auditor"}}


@router.get("/runs/{thread_id}/evidence/{evidence_id}")
async def get_run_evidence_item(thread_id: str, evidence_id: str, current_user: User = Depends(get_current_user)):
    run = await _owned_run_async(thread_id, current_user)
    if not re.fullmatch(r"ev-[A-Za-z0-9]{16,80}", evidence_id):
        raise HTTPException(status_code=400, detail="evidence_id 非法")
    is_auditor = getattr(current_user, "role", "user") in {"admin", "auditor"}
    try:
        row = await asyncio.to_thread(
            run_store.get_evidence, thread_id, evidence_id, run.user_id, include_raw=is_auditor
        )
    except Exception as exc:
        raise HTTPException(status_code=503, detail="证据暂不可读取") from exc
    if not row:
        raise HTTPException(status_code=404, detail="证据不存在")
    # Raw file paths remain hidden from normal operators.  Audit/admin users
    # can use the protected reference through the separately secured store.
    if not is_auditor:
        row.pop("raw_ref", None)
    return row


@router.get("/targets/{target_id}/status")
async def get_probe_target_status(target_id: str, current_user: User = Depends(get_current_user)):
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", target_id):
        raise HTTPException(status_code=400, detail="target_id 非法")
    if target_id != settings.PROBE_TARGET_ID:
        raise HTTPException(status_code=404, detail="目标不存在")
    status = await asyncio.to_thread(run_store.get_probe_target, target_id)
    if not status:
        raise HTTPException(status_code=404, detail="目标尚未注册")
    return status
