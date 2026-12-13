"""灰度实测流量比例（可选采集面）。

只在显式配置 `CANARY_TRAFFIC_METRIC` 时启用：模板里的 `{service}` 会替换成变更记录
里的服务名，查询结果应为 0–1 的新版本流量占比。拿不到数值就返回空值，规则按
unknown 处理——不允许用计划比例或平台自报值顶替实测值。
"""

from __future__ import annotations

from typing import Any

from src.agent.aiops.collectors.metrics import query_scalar
from src.settings import settings


def canary_traffic_configured() -> bool:
    return bool(settings.CANARY_TRAFFIC_ENABLED and str(settings.CANARY_TRAFFIC_METRIC).strip())


def collect_canary_traffic(service: str) -> tuple[dict[str, Any], list[str]]:
    """返回 ({字段: 值}, 说明)；没配置或没数据时字段缺席。"""
    values: dict[str, Any] = {}
    notes: list[str] = []
    service = str(service or "").strip()
    if not canary_traffic_configured():
        return values, notes
    if not service:
        return values, ["未取得服务名，灰度实测流量比例未采集"]
    expression = str(settings.CANARY_TRAFFIC_METRIC).replace("{service}", service)
    try:
        ratio = query_scalar(settings.PROMETHEUS_URL, expression,
                             timeout=float(settings.PROMETHEUS_TIMEOUT_SECONDS or 5.0))
    except Exception as exc:
        notes.append(f"灰度实测流量比例采集失败: {exc}")
        return values, notes
    if ratio is None:
        notes.append("灰度实测流量比例无数据（指标缺失），按未知处理")
        return values, notes
    if ratio > 1:
        ratio = ratio / 100.0
    values["x.canary.observed_ratio"] = max(0.0, min(float(ratio), 1.0))
    values["x.canary.observed_source"] = "prometheus"
    return values, notes
