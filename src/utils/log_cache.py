"""Bounded snapshots of real log queries shared by the MCP writer and fallback reader."""

import hashlib
import json
import math
import os
import tempfile
import time
from pathlib import Path

_MAX_AGE_SECONDS = 15 * 60


def _request(value: dict) -> dict | None:
    topic = value.get("topic_id")
    start, end = value.get("start_time"), value.get("end_time")
    limit = value.get("limit", 100)
    query = value.get("query") or None
    if (not isinstance(topic, str) or not topic.strip()
            or type(start) is not int or type(end) is not int or not 0 <= start < end
            or type(limit) is not int or limit <= 0
            or (query is not None and not isinstance(query, str))):
        return None
    return {"topic_id": topic, "start_time": start, "end_time": end, "query": query, "limit": limit}


def _cache_path(directory, topic: str) -> Path:
    # A topic is an ES identifier, never a filesystem path.
    return Path(directory) / (hashlib.sha256(topic.encode("utf-8")).hexdigest() + ".json")


def write_log_cache(directory, result: dict) -> None:
    request = _request(result)
    logs = result.get("logs")
    if (request is None or result.get("data_source") != "elasticsearch" or result.get("error")
            or not isinstance(logs, list) or any(not isinstance(row, dict) for row in logs)):
        return
    total = result.get("total")
    if type(total) is not int or total < len(logs):
        return
    path = _cache_path(directory, request["topic_id"])
    path.parent.mkdir(parents=True, exist_ok=True)
    snapshot = {"version": 1, "request": request, "cached_at": time.time(), "result": result}
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(snapshot, stream, ensure_ascii=False)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def read_log_cache(directory, arguments: dict) -> dict | None:
    request = _request(arguments)
    if request is None:
        return None
    try:
        path = _cache_path(directory, request["topic_id"])
        if path.resolve().parent != Path(directory).resolve():
            return None
        snapshot = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(snapshot, dict) or snapshot.get("version") != 1 or snapshot.get("request") != request:
            return None
        cached_at = snapshot.get("cached_at")
        if (type(cached_at) not in (int, float) or not math.isfinite(cached_at)
                or not 0 <= time.time() - cached_at <= _MAX_AGE_SECONDS):
            return None
        result = snapshot.get("result")
        if not isinstance(result, dict) or _request(result) != request:
            return None
        logs, total = result.get("logs"), result.get("total")
        if (result.get("data_source") != "elasticsearch" or result.get("error")
                or not isinstance(logs, list) or any(not isinstance(row, dict) for row in logs)
                or type(total) is not int or total < len(logs)):
            return None
        return {**result, "data_source": "local_cache", "cached_at": cached_at,
                "cache_age_seconds": round(time.time() - cached_at, 3),
                "source": "local_cache(日志服务不可达,同查询本地副本降级)",
                "data_source_note": "本地快照只证明原查询时的结果，不代表当前实时日志。"}
    except (OSError, ValueError, TypeError, OverflowError):
        return None
