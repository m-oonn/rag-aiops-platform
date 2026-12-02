"""存量卡住文档的超时回收。

2026-12-01 的现场问题是「broker 可达但没有 Worker，消息入队后永不执行」，当时的
修法是**派发前先探活**——只挡住了新上传。已经躺在队列里、或者 Worker 在处理途
中被杀掉的那批文档，仍然永久停在 status=0（待处理）或 status=1（处理中），用户
只能自己找到「重试」按钮。

这里补的就是那一半：按 `updated_at` 判龄，把超过阈值的存量文档重新派发一次。

判定口径：
- 只处理 `status in (0, 1)` 的文档（2=已完成、3=已失败都不动）；
- 年龄用 `updated_at`（模型上加 `onupdate=func.now()`，worker 每次改状态都会刷新），
  没有 `updated_at` 的旧行回落到 `created_at`；
- 每轮最多处理 `limit` 条，避免一次性把队列灌爆。

注意：这里不做「取消正在跑的 Worker」，只保证「没人管的那批会被重新捡起来」。
重复派发的代价是同一文档被处理两次；处理流程开头会清空该文档的 SQL 分块，所以
是可重入的，代价是多一次 embedding 调用。
"""
from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, List, Optional

from sqlalchemy.orm import Session

from src.database.models import KnowledgeDocument
from src.settings import settings
from src.utils.logger import logger

STALE_STATUSES = (0, 1)


def _as_utc(value: Optional[datetime]) -> Optional[datetime]:
    """SQLite 存的是 naive 时间，比较前统一按 UTC 处理。"""
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def stale_documents(db: Session, *, stale_after_seconds: float,
                    now: Optional[datetime] = None,
                    limit: Optional[int] = None) -> List[KnowledgeDocument]:
    """返回超过 `stale_after_seconds` 没有状态变化的未完成文档。"""
    now = _as_utc(now) or datetime.now(timezone.utc)
    cutoff = now - timedelta(seconds=stale_after_seconds)

    query = (db.query(KnowledgeDocument)
             .filter(KnowledgeDocument.status.in_(STALE_STATUSES))
             .order_by(KnowledgeDocument.id))
    if limit:
        # 取一批候选再按时间过滤：SQLite 的 datetime 与 Python 的时区处理不一致，
        # 交给 Python 判龄比在 SQL 里比字符串更可靠。
        query = query.limit(max(limit * 20, 200))

    stale: List[KnowledgeDocument] = []
    for doc in query.all():
        stamp = _as_utc(doc.updated_at) or _as_utc(doc.created_at)
        if stamp is None or stamp > cutoff:
            continue
        stale.append(doc)
        if limit and len(stale) >= limit:
            break
    return stale


def _default_requeue(doc: KnowledgeDocument) -> str:
    """把一条文档重新交给执行者，返回派发方式（celery / thread）。"""
    from src.api.routers.knowledge_base import _is_local_document, _worker_online
    from src.database.sql_session import SessionLocal
    from src.worker.tasks import process_document, process_document_task

    db = SessionLocal()
    try:
        local = _is_local_document(doc, db)
    finally:
        db.close()

    if local or not _worker_online():
        import threading
        threading.Thread(target=process_document, args=(doc.id,), daemon=True).start()
        return "thread"
    process_document_task.delay(doc.id)
    return "celery"


def sweep_stale_documents(db: Session, *, stale_after_seconds: Optional[float] = None,
                          limit: Optional[int] = None,
                          requeue: Optional[Callable[[KnowledgeDocument], str]] = None,
                          now: Optional[datetime] = None) -> Dict[str, object]:
    """回收一轮，返回本轮处理了哪些文档。

    `requeue` 可注入，测试里用它替换真实的派发，避免真的起线程或连 broker。
    """
    stale_after = (settings.DOCUMENT_STALE_AFTER_SECONDS
                   if stale_after_seconds is None else stale_after_seconds)
    batch = settings.DOCUMENT_WATCHDOG_BATCH if limit is None else limit
    dispatch = requeue or _default_requeue

    docs = stale_documents(db, stale_after_seconds=stale_after, now=now, limit=batch)
    recovered: List[Dict[str, object]] = []
    for doc in docs:
        previous = doc.status
        try:
            mode = dispatch(doc)
        except Exception as exc:  # 派发失败也要留痕，下一轮还会再试
            logger.warning("[doc-watchdog] 重新派发文档 %s 失败: %s", doc.id, exc)
            continue
        # 不改 status：交给处理流程自己从 0/1 走到 1/2/3，
        # 这样「处理中」的文档不会被误标成待处理。
        doc.error_msg = None
        db.commit()
        recovered.append({"id": doc.id, "status": previous, "dispatch": mode})
        logger.warning(
            "[doc-watchdog] 文档 %s 在 status=%s 停留超过 %.0f 秒，已重新派发（%s）",
            doc.id, previous, stale_after, mode)

    return {"checked_after_seconds": stale_after,
            "recovered": recovered,
            "count": len(recovered)}


def sweep_once() -> Dict[str, object]:
    """给后台循环用的入口：自己开会话，异常不外抛。"""
    from src.database.sql_session import SessionLocal

    db = SessionLocal()
    try:
        return sweep_stale_documents(db)
    except Exception as exc:
        logger.warning("[doc-watchdog] 本轮回收失败: %s", exc)
        return {"count": 0, "error": str(exc)[:120]}
    finally:
        db.close()
