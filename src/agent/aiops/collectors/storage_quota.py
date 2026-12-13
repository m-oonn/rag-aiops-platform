"""存储配额（S05）：MinIO 管理接口读桶配额 + S3 列举累加已用字节。

只读：管理接口只调 `get-bucket-quota`；已用字节用 ListObjects 累加对象大小，
不下载内容。配额为 0 表示没有设上限，此时不产出比例（unknown），
避免把"无限制"写成 0%；多个桶取最高的使用率。

管理接口与 S3 共用一套 SigV4 签名（service=s3、region=us-east-1），
这里用标准库实现，不引入额外依赖。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Any

from src.settings import settings

_REGION = "us-east-1"
_SERVICE = "s3"


def _sign(key: bytes, message: str) -> bytes:
    return hmac.new(key, message.encode(), hashlib.sha256).digest()


def _signature_key(secret: str, date_stamp: str) -> bytes:
    key = _sign(("AWS4" + secret).encode(), date_stamp)
    key = _sign(key, _REGION)
    key = _sign(key, _SERVICE)
    return _sign(key, "aws4_request")


def _admin_get(endpoint: str, access: str, secret: str, path: str, query: str,
               timeout: float) -> tuple[int, bytes]:
    now = datetime.now(timezone.utc)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = now.strftime("%Y%m%d")
    payload_hash = hashlib.sha256(b"").hexdigest()
    canonical_headers = (f"host:{endpoint}\nx-amz-content-sha256:{payload_hash}"
                         f"\nx-amz-date:{amz_date}\n")
    signed_headers = "host;x-amz-content-sha256;x-amz-date"
    canonical_request = "\n".join(
        ["GET", path, query, canonical_headers, signed_headers, payload_hash])
    scope = f"{date_stamp}/{_REGION}/{_SERVICE}/aws4_request"
    string_to_sign = "\n".join([
        "AWS4-HMAC-SHA256", amz_date, scope,
        hashlib.sha256(canonical_request.encode()).hexdigest()])
    signature = hmac.new(_signature_key(secret, date_stamp),
                         string_to_sign.encode(), hashlib.sha256).hexdigest()
    authorization = (f"AWS4-HMAC-SHA256 Credential={access}/{scope}, "
                     f"SignedHeaders={signed_headers}, Signature={signature}")
    url = f"http://{endpoint}{path}" + (f"?{query}" if query else "")
    request = urllib.request.Request(url, headers={
        "x-amz-date": amz_date, "x-amz-content-sha256": payload_hash,
        "Authorization": authorization})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read(4096)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(512)


def _bucket_quota(endpoint: str, access: str, secret: str, bucket: str,
                  timeout: float) -> float | None:
    """桶的字节配额；没设配额返回 0，查询失败返回 None。"""
    status, body = _admin_get(endpoint, access, secret, "/minio/admin/v3/get-bucket-quota",
                             f"bucket={bucket}", timeout)
    if status != 200:
        return None
    try:
        payload = json.loads(body.decode("utf-8", "replace"))
        return float(payload.get("quota") or 0)
    except (ValueError, TypeError, AttributeError):
        return None


def _client():
    try:
        from minio import Minio
    except ImportError:
        return None
    return Minio(str(settings.MINIO_ENDPOINT or ""),
                 access_key=str(settings.MINIO_ACCESS_KEY or ""),
                 secret_key=str(settings.MINIO_SECRET_KEY or ""),
                 secure=bool(settings.MINIO_SECURE))


def _bucket_used(client, bucket: str, max_objects: int) -> tuple[float | None, str]:
    """累加对象大小；超过对象数上限时放弃（返回 None），避免大桶拖垮诊断。"""
    total = 0.0
    count = 0
    try:
        for item in client.list_objects(bucket, recursive=True):
            count += 1
            if count > max_objects:
                return None, f"{bucket} 对象数超过 {max_objects}，已用容量未统计"
            total += float(item.size or 0)
    except Exception as exc:
        return None, f"{bucket} 对象列举失败: {exc}"
    return total, ""


def collect_storage_quota() -> tuple[dict[str, Any], list[str]]:
    """返回 (字段, 说明)。多桶取最高使用率。"""
    if not settings.STORAGE_QUOTA_ENABLED:
        return {}, []
    endpoint = str(settings.MINIO_ENDPOINT or "").strip()
    access = str(settings.MINIO_ACCESS_KEY or "").strip()
    secret = str(settings.MINIO_SECRET_KEY or "").strip()
    if not (endpoint and access and secret):
        return {}, ["未配置 MINIO_ENDPOINT/凭据，存储配额未采集"]
    raw = str(settings.STORAGE_QUOTA_BUCKETS or "").strip()
    buckets = [item.strip() for item in raw.split(",") if item.strip()] or \
              [str(settings.MINIO_BUCKET_NAME or "").strip()]
    buckets = [item for item in buckets if item]
    if not buckets:
        return {}, ["未配置 STORAGE_QUOTA_BUCKETS / MINIO_BUCKET_NAME，存储配额未采集"]
    client = _client()
    if client is None:
        return {}, ["未安装 minio SDK，存储配额未采集"]

    timeout = 5.0
    max_objects = max(1, int(settings.STORAGE_QUOTA_MAX_OBJECTS or 1))
    notes: list[str] = []
    ratios: list[tuple[float, str]] = []
    for bucket in buckets:
        quota = _bucket_quota(endpoint, access, secret, bucket, timeout)
        if quota is None:
            notes.append(f"{bucket} 配额查询失败（检查管理接口与凭据权限）")
            continue
        if quota <= 0:
            continue  # 未设字节配额
        used, note = _bucket_used(client, bucket, max_objects)
        if note:
            notes.append(note)
        if used is None:
            continue
        ratios.append((used / quota, bucket))
    if not ratios:
        return {}, notes or ["配置的桶均未设置字节配额，配额水位未采集"]
    ratio, bucket = max(ratios)
    return {"x.storage.quota_used_ratio": ratio,
            "x.storage.quota_bucket": bucket,
            "x.storage.quota_checked": float(len(ratios))}, notes
