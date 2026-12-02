"""长期记忆存储——按用户隔离的本地持久化向量库。

为什么不复用 `MilvusClient` / `LocalVectorStore`：
- `MilvusClient` 是进程级单例，collection 名固定为 `settings.MILVUS_COLLECTION_NAME`
  （rag_documents_v2），长期记忆写进去会污染知识库检索；
- `LocalVectorStore` 也是单例，且固定落盘 `data/vectors`，与知识库降级库共用同一份文件。

所以这里独立一套：`data/memory/long_term.npy` + `long_term_meta.json`，
只做「按 user_id 过滤的余弦相似度检索」，数据量很小（每人几十条），不接受外部写入。
"""

import json
import os
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np

from src.settings import settings
from src.utils.logger import logger

_VECTOR_FILE = "long_term.npy"
_META_FILE = "long_term_meta.json"


def _memory_dir() -> Path:
    # settings.VECTOR_DIR 是 data/vectors，长期记忆放在同级 data/memory
    return Path(settings.VECTOR_DIR).parent / "memory"


class LongTermMemoryStore:
    """线程安全的长期记忆存储，单例，跨进程按 mtime 增量重载。"""

    _instance: Optional["LongTermMemoryStore"] = None
    _instance_lock = threading.Lock()

    def __new__(cls) -> "LongTermMemoryStore":
        with cls._instance_lock:
            if cls._instance is None:
                obj = super().__new__(cls)
                obj._store: List[Dict[str, Any]] = []
                obj._store_lock = threading.Lock()
                obj._data_dir = _memory_dir()
                obj._data_dir.mkdir(parents=True, exist_ok=True)
                obj._disk_stamp: tuple = (0, 0)
                obj._load()
                cls._instance = obj
        return cls._instance

    # ── 磁盘持久化 ────────────────────────────────────
    def _paths(self) -> tuple:
        return self._data_dir / _VECTOR_FILE, self._data_dir / _META_FILE

    def _update_disk_stamp(self) -> None:
        _, meta_file = self._paths()
        try:
            st = meta_file.stat()
            self._disk_stamp = (st.st_mtime_ns, st.st_size)
        except OSError:
            self._disk_stamp = (0, 0)

    def _save(self) -> None:
        """原子落盘：tmp + rename。"""
        vec_file, meta_file = self._paths()
        with self._store_lock:
            records = list(self._store)
        embeddings = (
            np.stack([e["embedding"] for e in records])
            if records
            else np.zeros((0, 0), dtype=np.float32)
        )
        meta = {
            "user_ids": [e["user_id"] for e in records],
            "texts": [e["text"] for e in records],
            "created_ats": [e["created_at"] for e in records],
        }
        tmp_v = vec_file.parent / (vec_file.name + ".tmp.npy")
        tmp_m = meta_file.parent / (meta_file.name + ".tmp")
        np.save(tmp_v, embeddings)
        with open(tmp_m, "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False)
        os.replace(tmp_v, vec_file)
        os.replace(tmp_m, meta_file)
        self._update_disk_stamp()

    def _load(self) -> None:
        vec_file, meta_file = self._paths()
        if not (vec_file.exists() and meta_file.exists()):
            return
        try:
            embeddings = np.load(vec_file, allow_pickle=True)
            with open(meta_file, "r", encoding="utf-8") as f:
                meta = json.load(f)
            user_ids = meta.get("user_ids", [])
            texts = meta.get("texts", [])
            created_ats = meta.get("created_ats", [])
            store: List[Dict[str, Any]] = []
            for i, uid in enumerate(user_ids):
                store.append({
                    "user_id": str(uid),
                    "embedding": np.asarray(embeddings[i], dtype=np.float32),
                    "text": texts[i] if i < len(texts) else "",
                    "created_at": created_ats[i] if i < len(created_ats) else "",
                })
            with self._store_lock:
                self._store = store
            self._update_disk_stamp()
            logger.info(f"[LongTermMemory] 从磁盘加载 {len(store)} 条记忆")
        except Exception as e:
            logger.warning(f"[LongTermMemory] 磁盘加载失败(忽略,保持空): {e}")

    def _reload_if_changed(self) -> None:
        _, meta_file = self._paths()
        try:
            st = meta_file.stat()
            stamp = (st.st_mtime_ns, st.st_size)
        except OSError:
            stamp = (0, 0)
        if stamp != self._disk_stamp:
            self._load()

    # ── 写入 ──────────────────────────────────────────
    def add(self, user_id: str, text: str, vector: List[float], created_at: str = "") -> bool:
        """写入一条记忆并落盘。参数非法时返回 False（不抛异常）。"""
        if not user_id or not text or not vector:
            return False
        with self._store_lock:
            self._store.append({
                "user_id": str(user_id),
                "embedding": np.array(vector, dtype=np.float32),
                "text": text,
                "created_at": created_at,
            })
            count = len(self._store)
        self._save()
        logger.info(f"[LongTermMemory] 用户 {user_id} 新增 1 条记忆，总量 {count}")
        return True

    # ── 检索 ──────────────────────────────────────────
    def search(self, query_vector: List[float], top_k: int = 3,
               user_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """按 user_id 过滤的余弦相似度检索，返回 [{text, score, created_at}]。"""
        self._reload_if_changed()
        if not query_vector or top_k <= 0:
            return []
        q = np.array(query_vector, dtype=np.float32)
        q_norm = float(np.linalg.norm(q))
        if q_norm == 0:
            return []
        q = q / q_norm

        scored = []
        with self._store_lock:
            for entry in self._store:
                if user_id is not None and entry["user_id"] != str(user_id):
                    continue
                emb = entry["embedding"]
                emb_norm = float(np.linalg.norm(emb))
                if emb_norm == 0:
                    continue
                scored.append((float(np.dot(q, emb / emb_norm)), entry))
        scored.sort(key=lambda x: x[0], reverse=True)

        return [
            {"text": entry["text"], "score": score, "created_at": entry["created_at"]}
            for score, entry in scored[:top_k]
        ]

    def size(self, user_id: Optional[str] = None) -> int:
        self._reload_if_changed()
        with self._store_lock:
            if user_id is None:
                return len(self._store)
            return sum(1 for e in self._store if e["user_id"] == str(user_id))
