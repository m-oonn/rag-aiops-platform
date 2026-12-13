"""云 API 只读采集（当前实现：阿里云 RPC 风格接口）。

为什么用标准库签名而不是官方 SDK：本机与容器环境都没有安装阿里云/腾讯云 SDK，
而云 API 的 RPC 签名（HMAC-SHA1）用标准库即可完成，少一个重依赖。

只读范围（白名单）：
- `DescribeDisks`（ECS）：云盘挂载状态 → `x.volume.status/attach_ok`（C03 云侧）
- `ListProductQuotas`（配额中心）：配额余量 → `x.quota.exceeded/used_ratio`（C04）
- `LookupEvents`（操作审计）：6 小时内 RAM 策略变更 → `x.iam.policy_changed`（C08）
- `DescribeKey`（KMS）：只读探测 → `x.kms.call_ok`（C09）

另外把任何一次调用的限流/无权限结果汇总为 `x.cloud_api.status/err/forbidden_count`
（C07/C08），不主动压测、不写任何资源。无凭据、无权限或返回结构不符时字段缺席，
规则保持 unknown；凭据不写入报告与日志。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from src.settings import settings

_THROTTLE_CODES = {"Throttling", "Throttling.User", "Throttling.Api",
                   "RequestLimitExceeded", "TooManyRequests"}
_FORBIDDEN_CODES = {"Forbidden", "AccessDenied", "NoPermission",
                    "InvalidAccessKeyId", "SignatureDoesNotMatch"}
_POLICY_EVENT_KEYWORDS = ("Policy", "Role", "Permission", "Ram")
_ENDPOINT_TEMPLATES = {
    "ecs": "ecs.{region}.aliyuncs.com",
    "quotacenter": "quotacenter.aliyuncs.com",
    "actiontrail": "actiontrail.{region}.aliyuncs.com",
    "kms": "kms.{region}.aliyuncs.com",
}


def _percent_encode(value: Any) -> str:
    return urllib.parse.quote(str(value), safe="~")


def _canonical_query(params: dict[str, Any]) -> str:
    return "&".join(f"{_percent_encode(key)}={_percent_encode(value)}"
                    for key, value in sorted(params.items()))


def _sign(secret: str, canonical: str) -> str:
    string_to_sign = "GET&%2F&" + _percent_encode(canonical)
    digest = hmac.new((secret + "&").encode("utf-8"),
                      string_to_sign.encode("utf-8"), hashlib.sha1).digest()
    return base64.b64encode(digest).decode("ascii")


def _signed_params(action: str, version: str, params: dict[str, Any], *,
                   access_key_id: str, access_key_secret: str,
                   region: str | None = None,
                   nonce: str | None = None, timestamp: str | None = None) -> dict[str, str]:
    merged: dict[str, Any] = {
        "Action": action,
        "Version": version,
        "Format": "JSON",
        "AccessKeyId": access_key_id,
        "SignatureMethod": "HMAC-SHA1",
        "SignatureVersion": "1.0",
        "SignatureNonce": nonce or uuid.uuid4().hex,
        "Timestamp": timestamp or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        **params,
    }
    if region:
        merged["RegionId"] = region
    canonical = _canonical_query(merged)
    merged["Signature"] = _sign(access_key_secret, canonical)
    return {str(key): str(value) for key, value in merged.items()}


def _error_status(http_status: int | None, code: str) -> int | None:
    if code in _THROTTLE_CODES:
        return 429
    if code in _FORBIDDEN_CODES:
        return 403
    return http_status


def _aliyun_call(action: str, version: str, endpoint_key: str,
                 params: dict[str, Any]) -> tuple[dict | None, dict | None]:
    """调用一次只读接口，返回 (数据, 错误)。错误统一成 {status, code, message}。"""
    region = str(settings.CLOUD_REGION or "").strip()
    ak = str(settings.CLOUD_ACCESS_KEY_ID or "").strip()
    secret = str(settings.CLOUD_ACCESS_KEY_SECRET or "").strip()
    endpoint = _ENDPOINT_TEMPLATES[endpoint_key].format(region=region)
    query = _signed_params(action, version, params, access_key_id=ak,
                           access_key_secret=secret,
                           region=region if endpoint_key != "quotacenter" else None)
    url = f"https://{endpoint}/?" + "&".join(
        f"{_percent_encode(key)}={_percent_encode(value)}" for key, value in query.items())
    try:
        with urllib.request.urlopen(
                url, timeout=float(settings.CLOUD_API_TIMEOUT_SECONDS or 8.0)) as response:
            return json.loads(response.read().decode("utf-8")), None
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", "replace")
        except Exception:
            pass
        code, message = "", ""
        try:
            payload = json.loads(body)
            code = str(payload.get("Code") or "")
            message = str(payload.get("Message") or "")
        except ValueError:
            message = body[:200]
        return None, {"status": _error_status(exc.code, code), "code": code or f"HTTP {exc.code}",
                      "message": message[:200]}
    except Exception as exc:
        return None, {"status": None, "code": type(exc).__name__, "message": str(exc)[:200]}


def _ids(value: str) -> list[str]:
    return [item.strip() for item in str(value or "").split(",") if item.strip()]


def _aggregate_volume_status(statuses: list[str]) -> str:
    lowered = [status.lower() for status in statuses]
    for abnormal in ("attaching", "detaching", "detached", "error"):
        if abnormal in lowered:
            return abnormal
    return "in_use" if lowered and all(status == "in_use" for status in lowered) else (lowered[0] if lowered else "")


def collect_cloud() -> tuple[dict[str, Any], list[str]]:
    """返回 (字段, 说明)；未开启/未配置/无权限时字段缺席。"""
    if not settings.CLOUD_EVIDENCE_ENABLED:
        return {}, []
    provider = str(settings.CLOUD_PROVIDER or "").strip().lower()
    if provider not in {"aliyun", ""}:
        return {}, [f"暂不支持云厂商 {provider}，云 API 未采集"]
    if not (str(settings.CLOUD_ACCESS_KEY_ID or "").strip()
            and str(settings.CLOUD_ACCESS_KEY_SECRET or "").strip()):
        return {}, ["未配置云只读 AccessKey，云 API 未采集"]
    if not str(settings.CLOUD_REGION or "").strip():
        return {}, ["未配置 CLOUD_REGION，云 API 未采集"]

    values: dict[str, Any] = {}
    notes: list[str] = []
    errors: list[dict] = []

    instance_ids = _ids(settings.CLOUD_INSTANCE_IDS)
    volume_statuses: list[str] = []
    for instance_id in instance_ids[:5]:
        data, error = _aliyun_call("DescribeDisks", "2014-05-26", "ecs",
                                   {"InstanceId": instance_id, "PageSize": "50"})
        if error:
            errors.append(error)
            continue
        disks = ((data or {}).get("Disks") or {}).get("Disk") or []
        volume_statuses.extend(str(disk.get("Status") or "") for disk in disks
                               if isinstance(disk, dict))
    if volume_statuses:
        status = _aggregate_volume_status(volume_statuses)
        values["x.volume.status"] = status
        values["x.volume.attach_ok"] = status == "in_use"

    quota_codes = _ids(settings.CLOUD_QUOTA_PRODUCT_CODES)
    ratios: list[float] = []
    exceeded = False
    parsed_quota = False
    for code in quota_codes[:5]:
        data, error = _aliyun_call("ListProductQuotas", "2020-05-10", "quotacenter",
                                   {"ProductCode": code, "MaxResults": "50"})
        if error:
            errors.append(error)
            continue
        quotas = (data or {}).get("Quotas") or (data or {}).get("ProductQuotas") or []
        for quota in quotas if isinstance(quotas, list) else []:
            if not isinstance(quota, dict):
                continue
            total = quota.get("TotalQuota")
            used = quota.get("TotalUsage", quota.get("Usage"))
            if not isinstance(total, (int, float)) or not isinstance(used, (int, float)) or total <= 0:
                continue
            parsed_quota = True
            ratios.append(float(used) / float(total))
            exceeded = exceeded or float(used) >= float(total)
    if parsed_quota:
        values["x.quota.used_ratio"] = max(ratios)
        values["x.quota.exceeded"] = exceeded

    now = datetime.now(timezone.utc)
    data, error = _aliyun_call(
        "LookupEvents", "2020-07-06", "actiontrail",
        {"StartTime": (now - timedelta(hours=6)).strftime("%Y-%m-%dT%H:%M:%SZ"),
         "EndTime": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "MaxResults": "50"})
    if error:
        errors.append(error)
    else:
        events = (data or {}).get("Events") or []
        names = [str((event or {}).get("EventName") or "") for event in events
                 if isinstance(event, dict)]
        values["x.iam.policy_changed"] = any(
            any(keyword.lower() in name.lower() for keyword in _POLICY_EVENT_KEYWORDS)
            for name in names)

    kms_keys = _ids(settings.CLOUD_KMS_KEY_IDS)
    kms_results: list[bool] = []
    for key_id in kms_keys[:5]:
        _, error = _aliyun_call("DescribeKey", "2016-01-20", "kms", {"KeyId": key_id})
        if error:
            errors.append(error)
            kms_results.append(False)
        else:
            kms_results.append(True)
    if kms_results:
        values["x.kms.call_ok"] = all(kms_results)

    forbidden = [error for error in errors if error.get("status") == 403]
    throttled = [error for error in errors if error.get("status") == 429]
    if forbidden or throttled:
        values["x.cloud_api.forbidden_count"] = float(len(forbidden))
        values["x.cloud_api.status"] = 429 if throttled else 403
        first = (throttled or forbidden)[0]
        values["x.cloud_api.err"] = str(first.get("code") or "")
    for error in errors:
        notes.append(f"云 API {error.get('code') or '调用失败'}: {error.get('message') or ''}"[:200])
    return values, notes
