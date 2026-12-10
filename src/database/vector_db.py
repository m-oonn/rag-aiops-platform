import time
from typing import List, Dict, Any, Optional
from src.settings import settings
from src.utils.logger import logger
from src.models.vector import VectorRecord, SearchResult
from src.database.local_vector_store import LocalVectorStore


class MilvusClient:
    """Milvus 向量存储客户端—封装 PyMilvus ORM 接口。

    __init__ 时尝试连接 Milvus(host:port),失败则降级为不可用状态。
    之后调用 insert/search 自动跳过,不抛异常。

    进程级单例: 多处 MilvusClient() 复用同一实例,避免 Milvus 不可用时
    每次 new 都等一遍连接超时(本地无 Milvus 时曾拖慢启动 ~1 分钟)。
    """

    _instance: "MilvusClient | None" = None
    _initialized: bool = False

    def __new__(cls) -> "MilvusClient":
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __init__(self) -> None:
        if type(self)._initialized:
            return
        type(self)._initialized = True
        self.host = settings.MILVUS_HOST
        self.port = settings.MILVUS_PORT
        self.collection_name = settings.MILVUS_COLLECTION_NAME
        self.dim = settings.MILVUS_DIMENSION
        self.collection = None
        self._available = False
        self.has_kb_id = False
        self._next_attempt: float | None = None  # None = 不重连；否则是允许重连的 monotonic 时刻
        self._local_store = LocalVectorStore()  # 本地内存降级存储
        try:
            self._connect()
            self._init_collection()
            self._available = True
            logger.info(f"Milvus 已连接 {self.host}:{self.port}")
            # 2026-12-10 修复: 原先只在「降级后恢复」时补齐，正常启动不补。
            # 结果是重启期间走本地降级的写入（如 KB 17 的 2 个分块）永久留在
            # 本地库，Milvus 里查不到，带 kb_id 过滤的检索必然空命中。
            try:
                self._backfill_from_local()
            except Exception:
                logger.exception("启动时补齐本地增量失败（不影响检索）")
        except Exception:
            logger.warning(
                f"Milvus 不可用({self.host}:{self.port}),"
                " 向量检索将降级到本地内存存储"
            )
            self._schedule_reconnect()

    # ── 降级与恢复 ────────────────────────────────────
    def _schedule_reconnect(self) -> None:
        """安排下一次重连时刻。间隔为 0 表示不重连（测试与离线环境用）。"""
        interval = float(getattr(settings, "MILVUS_RECONNECT_SECONDS", 0) or 0)
        self._next_attempt = time.monotonic() + interval if interval > 0 else None

    def _ensure_available(self) -> bool:
        """降级状态下按间隔重试连接；成功则切回 Milvus 并补齐本地增量。

        降级期间的写入会同时进本地库（insert 始终双写），所以恢复时必须把本地
        独有的记录补进 Milvus，否则「写入降级、检索恢复」会丢数据。
        """
        if self._available:
            return True
        if self._next_attempt is None or time.monotonic() < self._next_attempt:
            return False
        try:
            self._connect()
            self._init_collection()
        except Exception:
            self._schedule_reconnect()
            return False
        self._available = True
        logger.info(f"Milvus 已恢复 {self.host}:{self.port}，开始补齐降级期间写入")
        try:
            self._backfill_from_local()
        except Exception:
            logger.exception("Milvus 恢复后补齐本地增量失败（检索已切回 Milvus）")
        return True

    def _backfill_from_local(self) -> int:
        """把本地库里 Milvus 没有的记录补写进去。返回补写条数。

        降级期间 insert 是双写的，所以本地库是「Milvus 里已有 + 降级期新增」的
        超集；这里按 id 过滤掉 Milvus 里已存在的，避免重复写入。
        """
        entries = self._local_store.snapshot()
        if not entries:
            return 0
        existing = self._existing_ids()
        records = [VectorRecord(id=entry["id"], values=list(entry["embedding"]),
                                metadata=dict(entry["metadata"]))
                   for entry in entries
                   if entry["id"] not in existing and len(entry["embedding"])]
        if not records:
            return 0
        self._write_milvus(records)
        logger.info(f"Milvus 恢复后补齐 {len(records)} 条降级期写入")
        return len(records)

    def _existing_ids(self) -> set:
        """Milvus 里已存在的记录 id（用于补齐时去重）。查询失败按空集处理。

        2026-12-10 修复: 原先用 `query(limit=16384)`，而单次 query 有上限且集合
        已达 1.7 万条，取回的 id 只是子集 —— 补齐会把「已存在」误判成「缺失」，
        重复写入同一批 id。改用 query_iterator 分页取全量。
        """
        try:
            ids: set = set()
            iterator = self.collection.query_iterator(
                batch_size=1000, expr="id != ''", output_fields=["id"]
            )
            while True:
                batch = iterator.next()
                if not batch:
                    break
                ids.update(row["id"] for row in batch if row.get("id"))
            iterator.close()
            return ids
        except Exception:
            logger.warning("Milvus 已有 id 查询失败，补齐可能重复写入")
            return set()

    def _write_milvus(self, records: List[VectorRecord], flush: bool = False) -> bool:
        """只写 Milvus，不碰本地库。insert 与补齐共用这一处写入逻辑。"""
        ids = [r.id for r in records]
        embeddings = [r.values for r in records]
        texts = [r.metadata.get("text", "") for r in records]
        metadatas = [r.metadata for r in records]
        data = [ids, embeddings, texts, metadatas]
        if self.has_kb_id:
            data.append([int(r.metadata.get("kb_id", 0)) for r in records])
        self.collection.insert(data)
        if flush:
            self.collection.flush()
        return True

    # ── 连接 ──────────────────────────────────────────
    def _connect(self) -> None:
        from pymilvus import connections

        # 快速连一次——不重试
        connections.connect(
            "default",
            host=self.host,
            port=self.port,
            timeout=5,
        )

    def _init_collection(self) -> None:
        from pymilvus import (
            Collection,
            CollectionSchema,
            DataType,
            FieldSchema,
            utility,
        )

        if not utility.has_collection(self.collection_name):
            logger.info(f"创建 Milvus collection: {self.collection_name}")
            fields = [
                FieldSchema(
                    name="id", dtype=DataType.VARCHAR,
                    max_length=512, is_primary=True,
                ),
                FieldSchema(
                    name="embedding", dtype=DataType.FLOAT_VECTOR,
                    dim=self.dim,
                ),
                FieldSchema(
                    name="text", dtype=DataType.VARCHAR, max_length=65535,
                ),
                FieldSchema(name="metadata", dtype=DataType.JSON),
                FieldSchema(name="kb_id", dtype=DataType.INT64),
            ]
            schema = CollectionSchema(fields, "RAG Document Collection")
            self.collection = Collection(self.collection_name, schema)
            self.collection.create_index(
                field_name="embedding",
                index_params={
                    "metric_type": "L2",
                    "index_type": "IVF_FLAT",
                    "params": {"nlist": 1024},
                },
            )
            self.collection.create_index(field_name="kb_id",
                                         index_name="kb_id_index")
        else:
            self.collection = Collection(self.collection_name)

        self.collection.load(timeout=15)
        self.has_kb_id = any(
            field.name == "kb_id" for field in self.collection.schema.fields
        )

    # ── 插入 ──────────────────────────────────────────
    def insert(self, records: List[VectorRecord], flush: bool = False) -> bool:
        """批量插入向量记录。

        2026-10-14 修复(去除逐批 flush 反模式): 原实现每次 insert 都执行
        collection.flush(), 批量灌库时产生海量微小段与逐段索引 —— 实测 1.7 万条
        即膨胀出 ~19GB 段/索引文件, 且崩溃恢复后频繁触发 flush 状态异常。
        Milvus 2.x 下未 flush 的增量数据对检索同样可见; 持久化由后台 WAL/自动封段
        机制保障。批量任务请在收尾时调用 flush_now() 显式落盘一次。

        Args:
            records: 待插入的向量记录列表。
            flush: 是否立即持久化(默认 False, 仅少量且需即时落盘的写入传 True)。

        Returns:
            True = 已成功写入 Milvus; False = Milvus 不可用或写入失败(已降级本地存储)。
        """
        if not records:
            return True

        # 始终写入本地存储作为降级备份（Milvus 重启后数据仍在本地）
        self._local_store.insert(records)

        if not self._ensure_available():
            return False

        try:
            self._write_milvus(records, flush=flush)
            if flush:
                logger.info(f"Milvus 插入 {len(records)} 条（已 flush）")
            else:
                logger.debug(f"Milvus 插入 {len(records)} 条（未 flush, 收尾统一持久化）")
            return True
        except Exception:
            logger.exception("Milvus insert 失败，数据已存入本地降级存储")
            return False

    def flush_now(self) -> bool:
        """显式持久化: 封存当前增量段(批量灌库收尾调用一次即可)。"""
        if not self._ensure_available():
            return False
        try:
            self.collection.flush()
            logger.info("Milvus flush 完成(收尾持久化)")
            return True
        except Exception:
            logger.exception("Milvus flush 失败")
            return False

    # ── 检索 ──────────────────────────────────────────
    def search(
        self,
        vector: List[float],
        top_k: int = 10,
        expr: Optional[str] = None,
    ) -> List[SearchResult]:
        if not self._ensure_available():
            # Milvus 不可用，降级到本地内存存储
            return self._local_store.search(vector, top_k=top_k, expr=expr)

        try:
            output_fields = ["text", "metadata"]
            if self.has_kb_id:
                output_fields.append("kb_id")
            if not self.has_kb_id and expr and "kb_id" in expr:
                logger.warning("kb_id 过滤不可用(collection 无此字段)")
                expr = None
            results = self.collection.search(
                data=[vector],
                anns_field="embedding",
                param={"metric_type": "L2", "params": {"nprobe": 10}},
                limit=top_k,
                expr=expr,
                output_fields=output_fields,
            )
            search_results: List[SearchResult] = []
            for hits in results:
                for hit in hits:
                    search_results.append(SearchResult(
                        id=hit.id,
                        score=hit.score,
                        text=hit.entity.get("text"),
                        metadata=hit.entity.get("metadata"),
                    ))
            return search_results
        except Exception:
            # 2026-12-10 修复: Milvus 2.3.x 在「expr 过滤命中 0 行 + 带 output_fields」
            # 时会返回 code=Unsupported field type: 0，pymilvus 直接抛异常。
            # 这属于「查询合法但无结果」，不是故障；原先一律降级到本地存储，
            # 既掩盖了真实故障，又让空 KB 的查询走了一条完全不同的检索路径。
            # 这里先重试一次不带 output_fields 的检索：能成功即确认只是零命中，
            # 失败才是 Milvus 真的不可用，那时仍按原逻辑降级。
            try:
                probe = self.collection.search(
                    data=[vector],
                    anns_field="embedding",
                    param={"metric_type": "L2", "params": {"nprobe": 10}},
                    limit=top_k,
                    expr=expr,
                )
                if not probe or not probe[0]:
                    logger.info(f"Milvus 检索零命中（expr={expr}），返回空结果")
                    return []
            except Exception:
                logger.exception("Milvus search 失败，降级到本地存储")
                return self._local_store.search(vector, top_k=top_k, expr=expr)
            logger.warning("Milvus search 返回数据但解析失败，降级到本地存储")
            return self._local_store.search(vector, top_k=top_k, expr=expr)

    # ── 按 KB 删除 ─────────────────────────────────────
    def delete_by_kb_id(self, kb_id: int) -> None:
        """删除指定 KB 在 Milvus 和本地存储中的所有向量。"""
        # 始终清理本地存储
        self._local_store.delete_by_kb_id(kb_id)

        if not self._ensure_available() or not self.has_kb_id:
            return
        try:
            expr = f"kb_id == {int(kb_id)}"
            self.collection.delete(expr)
            logger.info(f"Milvus 已删除 KB {kb_id} 的向量")
        except Exception:
            logger.exception(f"Milvus 删除 KB {kb_id} 向量失败")
