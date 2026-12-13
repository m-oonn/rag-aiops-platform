"""对象存储校验和（S07）与配置中心健康（M36）。"""

import hashlib
import urllib.error
from unittest.mock import patch

from src.agent.aiops.collectors import object_store, observability
from src.agent.aiops.fault_rules import build_snapshot, diagnose, load_packs
from src.settings import settings


def _ids(metrics, texts=None):
    snapshot = build_snapshot(metrics=metrics, texts=texts)
    return {finding.fault_type_id for finding in diagnose(snapshot, load_packs()).findings}


class _Item:
    def __init__(self, name, body, etag=None, size=None):
        self.object_name = name
        self.etag = etag if etag is not None else hashlib.md5(body).hexdigest()
        self.size = len(body) if size is None else size
        self._body = body


class _Response:
    def __init__(self, body):
        self._body = body

    def read(self):
        return self._body

    def close(self):
        return None

    def release_conn(self):
        return None


class _Client:
    def __init__(self, items):
        self._items = {item.object_name: item for item in items}

    def list_objects(self, bucket, recursive=True):
        return list(self._items.values())

    def get_object(self, bucket, name):
        return _Response(self._items[name]._body)


def _enable_checksum(monkeypatch, sample=3, limit=8388608):
    monkeypatch.setattr(settings, "OBJECT_STORAGE_CHECKSUM_ENABLED", True)
    monkeypatch.setattr(settings, "OBJECT_STORAGE_CHECKSUM_SAMPLE", sample)
    monkeypatch.setattr(settings, "OBJECT_STORAGE_CHECKSUM_MAX_BYTES", limit)
    monkeypatch.setattr(settings, "MINIO_BUCKET_NAME", "rag-documents")


def test_matching_checksum_does_not_hit_s07(monkeypatch):
    _enable_checksum(monkeypatch)
    client = _Client([_Item("a.txt", b"hello")])
    monkeypatch.setattr(object_store, "_client", lambda: client)
    values, notes = object_store.collect_object_checksum()

    assert notes == []
    assert values["x.checksum.mismatch"] == 0.0
    assert values["x.checksum.checked"] == 1.0
    assert "S07" not in _ids(values)


def test_mismatched_content_hits_s07(monkeypatch):
    _enable_checksum(monkeypatch)
    item = _Item("a.txt", b"tampered", etag=hashlib.md5(b"original").hexdigest())
    monkeypatch.setattr(object_store, "_client", lambda: _Client([item]))
    values, notes = object_store.collect_object_checksum()

    assert notes == []
    assert values["x.checksum.mismatch"] == 1.0
    assert "S07" in _ids(values)


def test_multipart_etag_is_skipped_and_stays_unknown(monkeypatch):
    _enable_checksum(monkeypatch)
    item = _Item("big.bin", b"x" * 16, etag="d41d8cd98f00b204e9800998ecf8427e-3")
    monkeypatch.setattr(object_store, "_client", lambda: _Client([item]))
    values, notes = object_store.collect_object_checksum()

    assert values == {}
    assert notes and "未找到可校验对象" in notes[0]


def test_oversized_object_is_skipped(monkeypatch):
    _enable_checksum(monkeypatch, limit=4)
    monkeypatch.setattr(object_store, "_client", lambda: _Client([_Item("a.txt", b"hello world")]))
    values, notes = object_store.collect_object_checksum()

    assert values == {}
    assert notes and "未找到可校验对象" in notes[0]


def test_checksum_disabled_returns_nothing(monkeypatch):
    monkeypatch.setattr(settings, "OBJECT_STORAGE_CHECKSUM_ENABLED", False)
    assert object_store.collect_object_checksum() == ({}, [])


class _HttpResponse:
    def __init__(self, status, body):
        self.status = status
        self._body = body

    def read(self, limit=None):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_config_center_healthy(monkeypatch):
    with patch.object(observability.urllib.request, "urlopen",
                      return_value=_HttpResponse(200, b'{"health":"true"}')):
        values, notes = observability.collect_config_center_health("http://etcd:2379/health")
    assert notes == []
    assert values["x.config_center.healthy"] is True
    assert "M36" not in _ids(values)


def test_config_center_http_error_is_unhealthy(monkeypatch):
    error = urllib.error.HTTPError("http://etcd:2379/health", 503, "down", {}, None)
    with patch.object(observability.urllib.request, "urlopen", side_effect=error):
        values, notes = observability.collect_config_center_health("http://etcd:2379/health")
    assert notes == []
    assert values["x.config_center.healthy"] is False
    assert "M36" in _ids(values, texts=[("ev-1", "app config fetch failed: connection refused")])


def test_config_center_unreachable_counts_as_unhealthy(monkeypatch):
    with patch.object(observability.urllib.request, "urlopen", side_effect=OSError("refused")):
        values, notes = observability.collect_config_center_health("http://etcd:2379/health")
    assert values["x.config_center.healthy"] is False
    assert notes and "不可达" in notes[0]


def test_config_center_needs_log_witness_for_m36(monkeypatch):
    error = urllib.error.HTTPError("http://etcd:2379/health", 503, "down", {}, None)
    with patch.object(observability.urllib.request, "urlopen", side_effect=error):
        values, _ = observability.collect_config_center_health("http://etcd:2379/health")
    # 只有健康端点失败、没有应用侧配置拉取失败日志时，不确认 M36
    assert "M36" not in _ids(values)


def test_new_fields_have_their_own_source(monkeypatch):
    monkeypatch.setattr(settings, "OBJECT_STORAGE_CHECKSUM_ENABLED", True)
    snapshot = build_snapshot(metrics={"x.checksum.mismatch": 0.0,
                                       "x.config_center.healthy": True})
    assert snapshot.get("x.checksum.mismatch").source == "object_store"
    assert snapshot.get("x.config_center.healthy").source == "config_center"
