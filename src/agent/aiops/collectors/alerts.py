"""告警风暴采集（OB05）：Alertmanager v2 优先，未配置时回退 Prometheus 告警接口。

只读 GET，不创建、不静默、不触发任何告警。计数口径：窗口内开始的活动告警条数，
即"最近 5 分钟新出现的告警"，避免把长期挂着的告警也算成风暴。
"""

from __future__ import annotations

import json
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any

from src.settings import settings


def _get_json(url: str, headers: dict[str, str], timeout: float) -> Any:
    request = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def _timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _count_recent(items: list, field_name: str, since: datetime) -> int:
    count = 0
    for item in items:
        if not isinstance(item, dict):
            continue
        moment = _timestamp(item.get(field_name))
        if moment is not None and moment >= since:
            count += 1
    return count


def collect_alerts() -> tuple[dict[str, Any], list[str]]:
    if not settings.ALERT_EVIDENCE_ENABLED:
        return {}, []
    window = timedelta(minutes=max(1, int(settings.ALERT_WINDOW_MINUTES or 5)))
    since = datetime.now(timezone.utc) - window
    timeout = float(settings.CLS_TIMEOUT_SECONDS or 5.0)

    alertmanager = str(settings.ALERTMANAGER_URL or "").strip().rstrip("/")
    prometheus = str(settings.PROMETHEUS_URL or "").strip().rstrip("/")
    headers = {"Accept": "application/json"}
    token = str(settings.ALERTMANAGER_TOKEN or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"

    if alertmanager:
        url = f"{alertmanager}/api/v2/alerts?active=true&silenced=false&inhibited=false"
        try:
            payload = _get_json(url, headers, timeout)
        except Exception as exc:
            return {}, [f"Alertmanager 查询失败: {exc}"]
        if not isinstance(payload, list):
            return {}, ["Alertmanager 返回结构异常"]
        return {"x.alert.count_5m": float(_count_recent(payload, "startsAt", since)),
                "x.alert.active_count": float(len(payload))}, []

    if prometheus:
        try:
            payload = _get_json(f"{prometheus}/api/v1/alerts", headers, timeout)
        except Exception as exc:
            return {}, [f"Prometheus 告警查询失败: {exc}"]
        alerts = ((payload or {}).get("data") or {}).get("alerts")
        if not isinstance(alerts, list):
            return {}, ["Prometheus 告警接口返回结构异常"]
        return {"x.alert.count_5m": float(_count_recent(alerts, "activeAt", since)),
                "x.alert.active_count": float(len(alerts))}, []

    return {}, ["未配置 Alertmanager 或 Prometheus，告警条数未采集"]
