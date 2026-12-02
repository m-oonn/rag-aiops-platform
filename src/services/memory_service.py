import asyncio
import redis
import json
from datetime import datetime, timezone
from typing import List, Dict, Any, Optional
from src.settings import settings
from src.utils.logger import logger
from src.database.vector_db import MilvusClient
from src.database.long_term_memory_store import LongTermMemoryStore


_redis_pool: redis.ConnectionPool | None = None


def _get_redis() -> redis.Redis:
    global _redis_pool
    if _redis_pool is None:
        _redis_pool = redis.ConnectionPool.from_url(settings.REDIS_URL)
    return redis.Redis(connection_pool=_redis_pool)

class MemorySystem:
    def __init__(self):
        self.milvus_client = MilvusClient()
        self.ttl = settings.SHORT_TERM_MEMORY_TTL
        self.history_limit = settings.MEMORY_HISTORY_LIMIT

    @property
    def redis_client(self):
        return _get_redis()

    # --- Short Term Memory (Redis) ---
    
    def get_short_term_memory(self, session_id: str, limit: int = 10) -> List[Dict[str, str]]:
        """Retrieve recent conversation history from Redis."""
        key = f"session:{session_id}:history"
        try:
            # Redis lrange: 0 to limit-1 (limit elements)
            # If limit is 0, return empty
            if limit <= 0:
                return []
                
            data = self.redis_client.lrange(key, 0, limit - 1)
            # Redis stores most recent at head (lpush), so we need to reverse to get chronological order
            # Wait, lpush puts new at index 0. So index 0 is newest.
            # If we want context: "User: hi", "Assistant: hello", we want oldest first.
            # lrange(0, -1) gives [newest, ..., oldest] if lpush used.
            # Let's check add_short_term_memory: lpush.
            # So lrange returns [newest, 2nd newest, ...].
            # We should reverse it for context.
            
            messages = [json.loads(d) for d in data]
            messages.reverse() 
            return messages
        except Exception as e:
            logger.error(f"Error getting short term memory: {e}")
            return []

    def add_short_term_memory(self, session_id: str, role: str, content: str):
        """Add a new message to short term memory."""
        key = f"session:{session_id}:history"
        message = {"role": role, "content": content}
        try:
            self.redis_client.lpush(key, json.dumps(message))
            self.redis_client.ltrim(key, 0, self.history_limit - 1)
            self.redis_client.expire(key, self.ttl)
        except Exception as e:
            logger.error(f"Error adding short term memory: {e}")

    def clear_short_term_memory(self, session_id: str):
        """Clear session history."""
        key = f"session:{session_id}:history"
        self.redis_client.delete(key)

    # --- Long Term Memory (本地持久化向量库，按用户隔离) ---

    @property
    def long_term_store(self) -> LongTermMemoryStore:
        """独立存储：不复用知识库的 Milvus collection / data/vectors 落盘文件。"""
        return LongTermMemoryStore()

    def add_long_term_memory(
        self, user_id: str, insight: str, vector: List[float]
    ) -> bool:
        """写入一条长期记忆。向量由调用方提供，避免这里再算一次 embedding。"""
        created_at = datetime.now(timezone.utc).isoformat()
        return self.long_term_store.add(user_id, insight, vector, created_at)

    def retrieve_long_term_memory(
        self, query_vector: List[float], top_k: int = 3,
        user_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """召回与 query_vector 最相近的长期记忆；给出 user_id 时只看该用户。"""
        return self.long_term_store.search(query_vector, top_k=top_k, user_id=user_id)

    async def remember_turn(self, user_id: str, question: str, answer: str) -> bool:
        """把一轮问答沉淀成一条长期记忆（供问答结束后调用）。

        embedding 失败只记日志、返回 False，不影响主流程。
        """
        if not user_id or not question:
            return False
        insight = f"用户问：{question}\n回答：{answer}"[:2000]
        try:
            from src.embedding import get_embedding_service

            vector = await asyncio.to_thread(
                get_embedding_service().embed_query, insight
            )
        except Exception as e:
            logger.warning(f"[LongTermMemory] embedding 生成失败，跳过写入: {e}")
            return False
        if not vector:
            logger.warning("[LongTermMemory] embedding 为空，跳过写入")
            return False
        return self.add_long_term_memory(user_id, insight, vector)

    async def recall(self, user_id: str, query: str, top_k: int = 3) -> str:
        """召回与该 query 相关的长期记忆，拼成可直接塞进提示词的文本。

        embedding 失败或没有命中时返回空串。
        """
        if not user_id or not query:
            return ""
        try:
            from src.embedding import get_embedding_service

            vector = await asyncio.to_thread(
                get_embedding_service().embed_query, query
            )
        except Exception as e:
            logger.warning(f"[LongTermMemory] 召回 embedding 失败，跳过召回: {e}")
            return ""
        if not vector:
            return ""
        hits = self.retrieve_long_term_memory(vector, top_k=top_k, user_id=user_id)
        if not hits:
            return ""
        logger.info(f"[LongTermMemory] 用户 {user_id} 召回 {len(hits)} 条记忆")
        return "\n".join(f"- {hit['text']}" for hit in hits)
