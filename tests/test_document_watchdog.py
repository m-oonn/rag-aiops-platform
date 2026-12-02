"""存量卡住文档的超时回收（`src/services/document_watchdog.py`）。

这里锁住三件事：
1. 判龄口径 —— 只碰 status 0/1，且按 updated_at（回落 created_at）判，
   刚改过状态的不能被当成卡住；
2. 回收动作 —— 真的调用了派发函数，且不会把「处理中」误标成「待处理」；
3. 失败不中断 —— 派发抛异常时这一轮跳过，下一轮还能再试。
"""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from src.database.models import KnowledgeDocument
from src.database.sql_session import Base
from src.services import document_watchdog


@pytest.fixture()
def db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'watchdog.db'}")
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(bind=engine)()
    try:
        yield session
    finally:
        session.close()


def _doc(db, doc_id, status, *, age_seconds, filename="a.pdf"):
    stamp = datetime.now(timezone.utc) - timedelta(seconds=age_seconds)
    doc = KnowledgeDocument(
        id=doc_id,
        doc_uid=f"doc-{doc_id}",
        kb_id=1,
        filename=filename,
        file_path=f"/tmp/{filename}",
        file_type="pdf",
        status=status,
        created_at=stamp,
        updated_at=stamp,
    )
    db.add(doc)
    db.commit()
    return doc


def test_only_stale_unfinished_documents_are_recovered(db):
    _doc(db, 1, 0, age_seconds=3600)    # 待处理且卡了一小时 → 回收
    _doc(db, 2, 1, age_seconds=3600)    # 处理中且卡了一小时 → 回收
    _doc(db, 3, 0, age_seconds=5)       # 刚上传 → 不动
    _doc(db, 4, 2, age_seconds=3600)    # 已完成 → 不动
    _doc(db, 5, 3, age_seconds=3600)    # 已失败 → 不动（失败要人看错误信息）

    picked = document_watchdog.stale_documents(db, stale_after_seconds=900)

    assert [doc.id for doc in picked] == [1, 2]


def test_recovery_requeues_without_rewriting_the_status(db):
    doc = _doc(db, 7, 1, age_seconds=3600)
    seen = []

    def requeue(target):
        seen.append(target.id)
        return "thread"

    result = document_watchdog.sweep_stale_documents(
        db, stale_after_seconds=900, requeue=requeue)

    assert seen == [7]
    assert result["count"] == 1
    assert result["recovered"][0]["status"] == 1
    db.refresh(doc)
    # 处理中的文档不能被退回「待处理」，否则前端进度会往回跳
    assert doc.status == 1


def test_a_failed_dispatch_does_not_stop_the_batch(db):
    _doc(db, 11, 0, age_seconds=3600)
    _doc(db, 12, 0, age_seconds=3600)
    calls = []

    def requeue(target):
        calls.append(target.id)
        if target.id == 11:
            raise RuntimeError("broker down")
        return "celery"

    result = document_watchdog.sweep_stale_documents(
        db, stale_after_seconds=900, requeue=requeue)

    assert calls == [11, 12]
    assert result["count"] == 1
    assert result["recovered"][0]["id"] == 12


def test_batch_limit_caps_one_sweep(db):
    for doc_id in range(20, 30):
        _doc(db, doc_id, 0, age_seconds=3600)

    result = document_watchdog.sweep_stale_documents(
        db, stale_after_seconds=900, limit=3, requeue=lambda doc: "celery")

    assert result["count"] == 3


def test_documents_without_updated_at_fall_back_to_created_at(db):
    stamp = datetime.now(timezone.utc) - timedelta(hours=2)
    doc = KnowledgeDocument(
        id=99, doc_uid="doc-99", kb_id=1, filename="b.pdf",
        file_path="/tmp/b.pdf", file_type="pdf", status=0,
        created_at=stamp,
    )
    db.add(doc)
    db.commit()
    # 迁移前的老行没有 updated_at：直接置 NULL 模拟，构造器做不到
    # （server_default 会把 None 换成 now()）。
    db.execute(text("UPDATE knowledge_documents SET updated_at = NULL WHERE id = 99"))
    db.commit()
    db.expire_all()

    picked = document_watchdog.stale_documents(db, stale_after_seconds=900)

    assert [item.id for item in picked] == [99]


def test_default_threshold_comes_from_settings(db, monkeypatch):
    from src.settings import settings

    monkeypatch.setattr(settings, "DOCUMENT_STALE_AFTER_SECONDS", 60)
    _doc(db, 31, 0, age_seconds=120)

    result = document_watchdog.sweep_stale_documents(
        db, requeue=lambda doc: "celery")

    assert result["checked_after_seconds"] == 60
    assert result["count"] == 1
