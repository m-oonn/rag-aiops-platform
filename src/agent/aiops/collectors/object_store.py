"""对象存储只读核对：健康端点（S04）与小对象校验和（S07）。

健康端点只访问 `/minio/health/live` 与 `/minio/health/cluster`，不列举桶、不读写对象。
校验和按抽样下载最小对象比对 MD5 与 ETag：单段上传的 ETag 就是内容 MD5，
对不上说明存储内容被改坏；分片上传的 ETag 形如 `xxx-3`，无法当 MD5 用，直接跳过。
"""

from __future__ import annotations

import hashlib
import re
import urllib.error
import urllib.request
from typing import Any

from src.settings import settings

_ETAG_MD5 = re.compile(r"^[0-9a-f]{32}$")


def _probe(url: str, timeout: float) -> tuple[int | None, str]:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return response.status, ""
    except urllib.error.HTTPError as exc:
        return exc.code, ""
    except Exception as exc:
        return None, str(exc)


def collect_object_storage() -> tuple[dict[str, Any], list[str]]:
    if not settings.OBJECT_STORAGE_HEALTH_ENABLED:
        return {}, []
    base = str(settings.OBJECT_STORAGE_HEALTH_URL or "").strip().rstrip("/")
    if not base:
        return {}, ["未配置 OBJECT_STORAGE_HEALTH_URL，对象存储健康未采集"]
    timeout = float(settings.CLS_TIMEOUT_SECONDS or 5.0)

    cluster_status, cluster_error = _probe(f"{base}/minio/health/cluster", timeout)
    if cluster_status is None:
        return {}, [f"对象存储健康端点不可达: {cluster_error}"]
    if cluster_status == 200:
        values: dict[str, Any] = {"x.storage.cluster_health": "healthy",
                                  "x.storage.replica_ok": True}
    elif cluster_status == 503:
        values = {"x.storage.cluster_health": "degraded",
                  "x.storage.replica_ok": False}
    else:
        return {}, [f"对象存储健康端点返回异常状态码 {cluster_status}"]

    live_status, live_error = _probe(f"{base}/minio/health/live", timeout)
    if live_status is not None:
        values["x.storage.service_up"] = live_status == 200
    elif live_error:
        values["x.storage.service_up"] = False
    return values, []


def _client():
    """按项目既有的 MINIO_* 配置建客户端；SDK 不可用时返回 None。"""
    try:
        from minio import Minio
    except ImportError:
        return None
    return Minio(str(settings.MINIO_ENDPOINT or ""),
                 access_key=str(settings.MINIO_ACCESS_KEY or ""),
                 secret_key=str(settings.MINIO_SECRET_KEY or ""),
                 secure=bool(settings.MINIO_SECURE))


def _md5_of(client, bucket: str, name: str) -> str:
    response = client.get_object(bucket, name)
    try:
        return hashlib.md5(response.read()).hexdigest()
    finally:
        response.close()
        response.release_conn()


def collect_object_checksum() -> tuple[dict[str, Any], list[str]]:
    """抽样下载小对象比对 ETag 与内容 MD5，返回 (字段, 说明)。

    只读：只 GET 已存在的对象，不写入、不删除；对象超过大小上限或分片上传
    （ETag 不是 MD5）时跳过，一个可校验对象都没有时保持 unknown。
    """
    if not settings.OBJECT_STORAGE_CHECKSUM_ENABLED:
        return {}, []
    bucket = str(settings.MINIO_BUCKET_NAME or "").strip()
    if not bucket:
        return {}, ["未配置 MINIO_BUCKET_NAME，对象校验未采集"]
    client = _client()
    if client is None:
        return {}, ["未安装 minio SDK，对象校验未采集"]

    sample = max(1, int(settings.OBJECT_STORAGE_CHECKSUM_SAMPLE or 1))
    limit = max(1, int(settings.OBJECT_STORAGE_CHECKSUM_MAX_BYTES or 1))
    checked = 0
    mismatched = 0
    skipped = 0
    try:
        for item in client.list_objects(bucket, recursive=True):
            if checked >= sample:
                break
            etag = str(item.etag or "").strip().strip('"').lower()
            if not _ETAG_MD5.match(etag) or int(item.size or 0) > limit:
                skipped += 1
                continue
            checked += 1
            if _md5_of(client, bucket, item.object_name) != etag:
                mismatched += 1
    except Exception as exc:  # 列桶/下载失败只影响校验，不影响其它证据
        return {}, [f"对象校验失败: {exc}"]

    if checked == 0:
        return {}, [f"未找到可校验对象（跳过 {skipped} 个分片上传或超过大小上限的对象）"]
    return {"x.checksum.mismatch": float(mismatched),
            "x.checksum.checked": float(checked)}, []
