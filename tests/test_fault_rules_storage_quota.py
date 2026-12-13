"""存储配额（S05）：MinIO 管理接口配额 + ListObjects 已用字节。"""

from unittest.mock import patch

from src.agent.aiops.collectors import storage_quota
from src.agent.aiops.fault_rules import build_snapshot, diagnose, load_packs
from src.settings import settings


class _Item:
    def __init__(self, size):
        self.size = size


class _Client:
    def __init__(self, sizes):
        self._sizes = sizes

    def list_objects(self, bucket, recursive=True):
        return [_Item(size) for size in self._sizes]


def _enable(monkeypatch, buckets="rag-documents", max_objects=10):
    monkeypatch.setattr(settings, "STORAGE_QUOTA_ENABLED", True)
    monkeypatch.setattr(settings, "STORAGE_QUOTA_BUCKETS", buckets)
    monkeypatch.setattr(settings, "STORAGE_QUOTA_MAX_OBJECTS", max_objects)
    monkeypatch.setattr(settings, "MINIO_ENDPOINT", "127.0.0.1:9000")
    monkeypatch.setattr(settings, "MINIO_ACCESS_KEY", "minioadmin")
    monkeypatch.setattr(settings, "MINIO_SECRET_KEY", "minioadmin")


def _ids(values, texts=None):
    snapshot = build_snapshot(metrics=values, texts=texts)
    return {finding.fault_type_id for finding in diagnose(snapshot, load_packs()).findings}


def test_quota_ratio_and_s05_hit(monkeypatch):
    _enable(monkeypatch)
    monkeypatch.setattr(storage_quota, "_client", lambda: _Client([1024, 1024]))
    monkeypatch.setattr(storage_quota, "_bucket_quota",
                        lambda *a, **k: 1024.0)
    values, notes = storage_quota.collect_storage_quota()

    assert notes == []
    assert values["x.storage.quota_used_ratio"] == 2.0
    assert values["x.storage.quota_bucket"] == "rag-documents"
    ids = _ids(values, texts=[("ev-1", "S3 operation failed: Bucket quota exceeded")])
    assert "S05" in ids


def test_no_quota_configured_stays_unknown(monkeypatch):
    _enable(monkeypatch)
    monkeypatch.setattr(storage_quota, "_client", lambda: _Client([10]))
    monkeypatch.setattr(storage_quota, "_bucket_quota", lambda *a, **k: 0.0)
    values, notes = storage_quota.collect_storage_quota()

    assert values == {}
    assert notes and "均未设置字节配额" in notes[0]
    assert "S05" not in _ids({})


def test_quota_query_failure_is_reported(monkeypatch):
    _enable(monkeypatch)
    monkeypatch.setattr(storage_quota, "_client", lambda: _Client([10]))
    monkeypatch.setattr(storage_quota, "_bucket_quota", lambda *a, **k: None)
    values, notes = storage_quota.collect_storage_quota()

    assert values == {}
    assert notes and "配额查询失败" in notes[0]


def test_object_limit_keeps_ratio_unknown(monkeypatch):
    _enable(monkeypatch, max_objects=2)
    monkeypatch.setattr(storage_quota, "_client", lambda: _Client([1, 1, 1]))
    monkeypatch.setattr(storage_quota, "_bucket_quota", lambda *a, **k: 100.0)
    values, notes = storage_quota.collect_storage_quota()

    assert values == {}
    assert notes and "对象数超过" in notes[0]


def test_multiple_buckets_take_highest_ratio(monkeypatch):
    _enable(monkeypatch, buckets="a,b")
    monkeypatch.setattr(storage_quota, "_client", lambda: _Client([50]))
    quotas = {"a": 100.0, "b": 25.0}
    monkeypatch.setattr(storage_quota, "_bucket_quota",
                        lambda endpoint, access, secret, bucket, timeout: quotas[bucket])
    values, notes = storage_quota.collect_storage_quota()

    assert notes == []
    assert values["x.storage.quota_used_ratio"] == 2.0
    assert values["x.storage.quota_bucket"] == "b"
    assert values["x.storage.quota_checked"] == 2.0


def test_quota_disabled_returns_nothing(monkeypatch):
    _enable(monkeypatch)
    monkeypatch.setattr(settings, "STORAGE_QUOTA_ENABLED", False)
    assert storage_quota.collect_storage_quota() == ({}, [])


def test_quota_fields_attributed_to_object_store():
    snapshot = build_snapshot(metrics={"x.storage.quota_used_ratio": 0.9})
    assert snapshot.get("x.storage.quota_used_ratio").source == "object_store"


def test_storage_quota_error_does_not_trigger_cloud_rule():
    """对象存储配额报错不能被误认成云资源配额不足（C04）。"""
    texts = [("ev-1", "S3 operation failed: code: XMinioAdminBucketQuotaExceeded, "
                      "message: Bucket quota exceeded")]
    values = {"x.storage.quota_used_ratio": 2.0}
    ids = _ids(values, texts=texts)
    assert "S05" in ids
    assert "C04" not in ids


def test_cloud_quota_error_still_hits_c04():
    texts = [("ev-1", "Aliyun API error: QuotaExceeded")]
    values = {"x.cloud_api.status": 400.0, "x.quota.exceeded": True}
    assert "C04" in _ids(values, texts=texts)
