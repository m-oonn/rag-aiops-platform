"""向量 + BM25 混合检索，RRF 融合。

用 Reciprocal Rank Fusion 合并两种检索结果：
  1. 向量检索（语义匹配）
  2. BM25 检索（关键词精确匹配）

RRF 得分 = Σ 1 / (k + rank_i)，k 默认 60（标准值）。
两边都命中的 chunk 会被提升排序。
"""

from typing import Any, Optional

from src.retrieval.base_retriever import BaseRetriever
from src.retrieval.vector_retriever import VectorRetriever
from src.retrieval.bm25_retriever import BM25Retriever
from src.database.vector_db import MilvusClient
from src.embedding import get_embedding_service
from src.models.vector import SearchResult
from src.utils.logger import logger


_RRF_K = 60  # RRF 融合常数


def expand_parent_context(results: list[SearchResult]) -> list[SearchResult]:
    """父子块策略：子块命中后，用父块原文替换返回文本。

    子块（~200 tokens）负责精确匹配，父块（~1000 tokens）提供完整上下文。
    metadata 里带 parent_text 才算父子块，普通切分的块原样返回。
    原始子块文本保留到 metadata["child_text"]，方便前端定位引用。

    注意：必须在**重排之后**调用——重排要用细粒度子块文本打分，
    提前替换会让父块文本污染相关度评分。
    """
    for r in results:
        parent_text = (r.metadata or {}).get("parent_text")
        if parent_text and parent_text != r.text:
            r.metadata = {**r.metadata, "child_text": r.text}
            r.text = parent_text
    return results


def _rrf_fusion(
    vector_results: list[SearchResult],
    bm25_results: list[SearchResult],
    top_k: int,
) -> list[SearchResult]:
    """Reciprocal Rank Fusion 融合两组检索结果。"""
    # 用 id 做 key 聚合得分
    scores: dict[str, float] = {}
    meta: dict[str, dict] = {}

    for rank, r in enumerate(vector_results, 1):
        scores[r.id] = scores.get(r.id, 0) + 1.0 / (_RRF_K + rank)
        # 向量检索的 text 和 metadata 更完整，优先保留
        if r.id not in meta:
            meta[r.id] = {"text": r.text, "metadata": r.metadata, "score": r.score}

    for rank, r in enumerate(bm25_results, 1):
        scores[r.id] = scores.get(r.id, 0) + 1.0 / (_RRF_K + rank)
        if r.id not in meta:
            meta[r.id] = {"text": r.text, "metadata": r.metadata, "score": r.score}
        # 如果向量也有，保留向量得分用于参考
        elif meta[r.id]["score"] is None or meta[r.id]["score"] == 0:
            meta[r.id]["score"] = r.score

    # 按 RRF 得分降序
    ranked = sorted(scores.items(), key=lambda x: x[1], reverse=True)
    ranked = ranked[:top_k]

    return [
        SearchResult(
            id=rid,
            score=meta[rid]["score"],
            text=meta[rid].get("text", ""),
            metadata=meta[rid].get("metadata", {}),
        )
        for rid, _ in ranked
    ]


class HybridRetriever(BaseRetriever):
    """向量 + BM25 混合检索，RRF 融合。

    初始化时可选传 vector_retriever 和 bm25_retriever，不传则新建默认实例。
    """

    def __init__(
        self,
        vector_retriever: Optional[VectorRetriever] = None,
        bm25_retriever: Optional[BM25Retriever] = None,
    ):
        self.vector = vector_retriever or VectorRetriever()
        self.bm25 = bm25_retriever or BM25Retriever()
        self._bm25_populated = False

    def _ensure_bm25_indexed(self, kb_ids: Any = None) -> None:
        """懒加载 BM25 索引：首次检索时从 SQLite 全量拉取 chunks。

        优先从 SQLite document_chunks + knowledge_documents 加载，
        LocalVectorStore 已持久化到磁盘(重启不丢)，作为 SQLite 不可用时的兜底。
        """
        if self._bm25_populated or self.bm25.is_indexed:
            return
        try:
            indexed = []

            # 优先从 SQLite 加载（持久化存储，重启后仍可用）
            try:
                from src.database.sql_session import SessionLocal
                from sqlalchemy import text as sql_text

                db = SessionLocal()
                try:
                    rows = db.execute(sql_text(
                        "SELECT dc.chunk_uid, dc.content, kd.kb_id, kd.filename, dc.page_num, kd.id, kd.source_url, "
                        "dc.parent_uid, dc.parent_text "
                        "FROM document_chunks dc "
                        "JOIN knowledge_documents kd ON dc.doc_id = kd.id WHERE kd.status = 2"
                    )).fetchall()
                    for row in rows:
                        chunk_uid, content, kb_id = row[0], row[1], row[2]
                        if content:
                            indexed.append((str(chunk_uid), str(content), {"kb_id": kb_id,
                                "filename": row[3], "source": row[3], "page": row[4], "doc_id": row[5], "source_url": row[6],
                                "parent_uid": row[7], "parent_text": row[8]}))
                    if indexed:
                        logger.info("[hybrid_retriever] 从 SQLite 加载 %d chunks 建 BM25 索引", len(indexed))
                finally:
                    db.close()
            except Exception as e:
                logger.warning("[hybrid_retriever] SQLite 加载 chunks 失败: %s, 尝试 LocalVectorStore", e)

            # 合并外部 runbook；SQL 管理的文档以 SQL 状态和元数据为准。
            try:
                from src.database.local_vector_store import LocalVectorStore
                local = LocalVectorStore()
                chunks = local.get_all_chunks()
                if chunks:
                    known_ids = {item[0] for item in indexed}
                    for cid, text, metadata in chunks:
                        if text and str(cid) not in known_ids and (not indexed or not metadata.get("doc_id")):
                            indexed.append((str(cid), str(text), metadata))
                            known_ids.add(str(cid))
                    logger.info("[hybrid_retriever] 从 LocalVectorStore 加载 %d chunks", len(indexed))
            except Exception as error:
                logger.warning("[hybrid_retriever] 本地语料加载失败: %s", type(error).__name__)

            if not indexed:
                logger.info("[hybrid_retriever] 无 chunks 可建 BM25 索引")
                self._bm25_populated = True
                return

            self.bm25.index_chunks(indexed)
            logger.info("[hybrid_retriever] BM25 索引完成: %d chunks", len(indexed))
            self._bm25_populated = True
        except Exception as e:
            logger.warning("[hybrid_retriever] BM25 索引懒加载失败: %s", e)
            self._bm25_populated = True  # 避免反复尝试

    def index_bm25_chunks(self, chunks: list[tuple[str, str, dict]]) -> None:
        """外部调用：文档处理完成后调用此方法同步 BM25 索引。

        Args:
            chunks: [(id, text, metadata), ...]
        """
        if chunks:
            self.bm25.index_chunks(chunks)
            logger.info("[hybrid_retriever] BM25 增量索引: %d chunks", len(chunks))

    def retrieve(
        self,
        query: str,
        top_k: int = 10,
        kb_ids: Optional[list[int]] = None,
        min_score: float = 0.0,
        **kwargs,
    ) -> list[SearchResult]:
        """混合检索：向量 + BM25 → RRF 融合。

        向量和 BM25 各自检索 top_k * 2，RRF 融合后取 top_k。
        这样两边都命中的 chunk 获得更高的融合排名。

        min_score: 相关性阈值(余弦相似度), 过滤低于阈值的弱相关 chunk。
            (2026-09-16 知识噪声修复: 阈值仅对"向量来源的 score"语义稳定,
            BM25-only chunk 的 score 是相对归一化值, 阈值弱约束; 主过滤靠 kb_ids 白名单)
        """
        if not query:
            return []

        # 懒加载 BM25 索引
        self._ensure_bm25_indexed(kb_ids)

        # embedding 不可用时仍允许关键词检索返回可追溯的资料。
        try:
            vector_results = self.vector.retrieve(query, top_k=top_k * 2, kb_ids=kb_ids, **kwargs)
        except Exception as error:
            logger.warning("[hybrid_retriever] 向量检索失败，使用 BM25: %s", type(error).__name__)
            vector_results = []
        bm25_results = self.bm25.retrieve(query, top_k=top_k * 2, kb_ids=kb_ids)

        if not bm25_results:
            # BM25 无结果或未就绪，降级为纯向量检索
            results = vector_results[:top_k]
        elif not vector_results:
            # 向量无结果但 BM25 有（罕见，文档已索引但向量库空）
            results = bm25_results[:top_k]
        else:
            results = _rrf_fusion(vector_results, bm25_results, top_k)

        if min_score > 0:
            results = [r for r in results if r.score is not None and r.score >= min_score]
        from src.agent.aiops.experience import filter_published_results
        return filter_published_results(results)
