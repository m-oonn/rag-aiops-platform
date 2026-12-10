"""降级恢复：Milvus 挂了不能整个进程生命周期都走本地库。

2026-12-02 核对出的问题：`MilvusClient._available` 只在 `__init__` 判一次，
Milvus 启动慢或中途重启一次，这个进程就再也不连 Milvus 了；而本地库只写不读
（`search` 只在 `not _available` 时读本地），于是「降级期的写入」在恢复后既不在
Milvus 里、也不会被检索到 —— 双写看着像兜底，实际丢数据。

这里锁住三件事：
1. 降级状态下会按间隔重连，间隔没到不重连；
2. 重连成功后把降级期新增的记录补进 Milvus（且不重复写已存在的）；
3. 重连仍失败时继续降级，不抛异常、不改变调用方行为。
"""
import numpy as np
import pytest

from src.database import vector_db as vdb
from src.models.vector import VectorRecord


class _LocalStore:
    """替身：只保留内存里的记录，不落盘。"""

    def __init__(self):
        self.entries = []
        self.search_calls = 0

    def insert(self, records):
        for record in records:
            self.entries.append({
                "id": record.id,
                "embedding": np.array(record.values, dtype=np.float32),
                "text": record.metadata.get("text", ""),
                "metadata": record.metadata,
            })
        return len(records)

    def search(self, vector, top_k=10, expr=None):
        self.search_calls += 1
        return []

    def delete_by_kb_id(self, kb_id):
        before = len(self.entries)
        self.entries = [e for e in self.entries if e["metadata"].get("kb_id") != kb_id]
        return before - len(self.entries)

    def get_all_chunks(self):
        return [(e["id"], e["text"], e["metadata"]) for e in self.entries]

    def snapshot(self):
        return [dict(entry, embedding=entry["embedding"].copy()) for entry in self.entries]


class _Collection:
    def __init__(self, existing=()):
        self.inserted = []
        self.existing = list(existing)
        self.flushed = 0
        self.searches = []

    def insert(self, data):
        ids = data[0]
        for index, record_id in enumerate(ids):
            self.inserted.append({
                "id": record_id,
                "metadata": data[3][index],
            })

    def flush(self):
        self.flushed += 1

    def search(self, data, anns_field=None, param=None, limit=None, expr=None,
               output_fields=None):
        """复刻 Milvus 2.3.x 的坑：expr 命中 0 行且带 output_fields 时抛异常。"""
        self.searches.append({"expr": expr, "output_fields": output_fields})
        if expr == "kb_id == 404" and output_fields:
            raise RuntimeError("Unsupported field type: 0")
        return [[]]

    def query(self, expr=None, output_fields=None, limit=None):
        return [{"id": record_id} for record_id in self.existing]

    def query_iterator(self, batch_size=1000, expr=None, output_fields=None):
        """对应 pymilvus 的分页查询；补齐时按页取全量 id 用。"""
        rows = [{"id": record_id} for record_id in self.existing]
        return _QueryIterator(rows, batch_size)


class _QueryIterator:
    def __init__(self, rows, batch_size):
        self._rows = rows
        self._batch_size = batch_size
        self._cursor = 0

    def next(self):
        batch = self._rows[self._cursor:self._cursor + self._batch_size]
        self._cursor += len(batch)
        return batch

    def close(self):
        return None


def _client(monkeypatch, *, collection=None, reconnect_seconds=30.0):
    """造一个可控的 MilvusClient 实例（绕开单例与真实连接）。"""
    monkeypatch.setattr(vdb.MilvusClient, "_instance", None)
    monkeypatch.setattr(vdb.MilvusClient, "_initialized", False)
    monkeypatch.setattr(vdb, "LocalVectorStore", _LocalStore)
    monkeypatch.setattr(vdb.settings, "MILVUS_RECONNECT_SECONDS", reconnect_seconds)
    client = vdb.MilvusClient()
    client.collection = collection if collection is not None else _Collection()
    return client


def _record(record_id, kb_id=1):
    return VectorRecord(id=record_id, values=[0.1, 0.2, 0.3],
                        metadata={"text": f"text-{record_id}", "kb_id": kb_id})


def _fail_connect(client, monkeypatch, times=1):
    """让接下来的 connect 连续失败 times 次，之后恢复真实（已被替换的）实现。"""
    calls = {"n": 0}
    original_connect = client._connect
    original_init = client._init_collection

    def connect():
        calls["n"] += 1
        if calls["n"] <= times:
            raise ConnectionError("milvus down")
        return original_connect()

    def init_collection():
        if calls["n"] <= times:
            raise ConnectionError("milvus down")
        return original_init()

    monkeypatch.setattr(client, "_connect", connect)
    monkeypatch.setattr(client, "_init_collection", init_collection)
    return calls


def test_client_starts_degraded_when_milvus_is_down(monkeypatch):
    client = _client(monkeypatch)
    calls = _fail_connect(client, monkeypatch, times=99)
    client._available = False
    client._next_attempt = 0.0  # 视为间隔已到，允许尝试一次

    assert client._ensure_available() is False
    assert client._available is False
    assert calls["n"] == 1, "一次调用只应尝试一次重连"
    assert client._next_attempt is not None and client._next_attempt > 0, "失败后要重新排期"


def test_reconnect_is_skipped_before_the_interval_elapses(monkeypatch):
    client = _client(monkeypatch, reconnect_seconds=30.0)
    client._available = False
    client._next_attempt = 10 ** 9  # 远未到点

    assert client._ensure_available() is False


def test_zero_interval_disables_reconnect(monkeypatch):
    client = _client(monkeypatch, reconnect_seconds=0.0)
    client._available = False
    client._schedule_reconnect()

    assert client._next_attempt is None, "关掉重连时不留待办时刻"
    assert client._ensure_available() is False, "关掉重连时保持降级，不偷偷连"


def test_reconnect_switches_back_and_backfills_only_new_records(monkeypatch):
    collection = _Collection(existing=["kept"])
    client = _client(monkeypatch, collection=collection)
    client._available = False
    client._schedule_reconnect()

    # 降级期写入两条：kept 在 Milvus 里已有，fresh 是新增
    client.insert([_record("kept"), _record("fresh")])
    assert client._available is False, "降级期不应写 Milvus"

    monkeypatch.setattr(client, "_connect", lambda: None)
    monkeypatch.setattr(client, "_init_collection", lambda: None)
    client._next_attempt = 0.0

    assert client._ensure_available() is True
    assert client._available is True
    backfilled = [item["id"] for item in collection.inserted]
    assert backfilled == ["fresh"], "只补 Milvus 里没有的记录，避免重复写入"
def test_backfill_keeps_vectors_not_just_text(monkeypatch):
    collection = _Collection()
    client = _client(monkeypatch, collection=collection)
    client._available = False
    client.insert([_record("a")])

    monkeypatch.setattr(client, "_connect", lambda: None)
    monkeypatch.setattr(client, "_init_collection", lambda: None)
    client._next_attempt = 0.0
    client._ensure_available()

    stored = client._local_store.snapshot()[0]["embedding"]
    assert list(stored) == pytest.approx([0.1, 0.2, 0.3]), "本地库必须能给出向量本身"


def test_failed_reconnect_keeps_serving_from_the_local_store(monkeypatch):
    client = _client(monkeypatch)
    client._available = False
    client._schedule_reconnect()
    monkeypatch.setattr(client, "_connect", lambda: (_ for _ in ()).throw(ConnectionError("down")))
    monkeypatch.setattr(client, "_init_collection", lambda: None)
    client._next_attempt = 0.0

    assert client.search([0.1, 0.2, 0.3]) == []
    assert client._available is False
    assert client._next_attempt is not None and client._next_attempt > 0, "失败后要重新排下一次尝试"


def test_insert_failure_marks_nothing_but_keeps_local_copy(monkeypatch):
    """写 Milvus 抛异常时不能把整条链路炸掉，本地副本必须留下。"""
    collection = _Collection()
    client = _client(monkeypatch, collection=collection)
    client._available = True

    def boom(data):
        raise RuntimeError("milvus insert failed")

    monkeypatch.setattr(collection, "insert", boom)

    assert client.insert([_record("x")]) is False
    assert [entry["id"] for entry in client._local_store.snapshot()] == ["x"]


def test_search_zero_hits_is_not_treated_as_failure(monkeypatch):
    """零命中是合法结果：不能因为 Milvus 的报错就降级去读本地库。

    2026-12-10 定位：Milvus 2.3.x 在「expr 命中 0 行 + 带 output_fields」时返回
    code=Unsupported field type: 0，pymilvus 直接抛异常。原实现一律 except 降级
    本地库，导致空 KB 的查询走的是完全不同的检索路径。
    """
    collection = _Collection()
    client = _client(monkeypatch, collection=collection)
    client._available = True
    client.has_kb_id = True

    results = client.search([0.1, 0.2, 0.3], top_k=3, expr="kb_id == 404")

    assert results == [], "零命中要返回空结果"
    assert client._local_store.search_calls == 0, "零命中不该降级到本地库"
    assert [s["output_fields"] for s in collection.searches][-1] is None, (
        "应重试一次不带 output_fields 的检索来区分「零命中」和「真故障」"
    )


def test_search_falls_back_when_milvus_really_fails(monkeypatch):
    """重试也失败才是真故障，此时仍要降级本地库。"""
    collection = _Collection()
    client = _client(monkeypatch, collection=collection)
    client._available = True

    def boom(**kwargs):
        raise ConnectionError("milvus down")

    monkeypatch.setattr(collection, "search", boom)

    assert client.search([0.1, 0.2, 0.3], top_k=3) == []
    assert client._local_store.search_calls == 1, "真故障要继续兜底到本地库"
