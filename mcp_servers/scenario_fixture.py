"""消融/盲测场景夹具：让 MCP 服务按 `runtime/ablation_scenario.json` 返回数据。

背景（2026-12-12）：
  `scripts/blind_fault_gen.write_scenario()` 一直把场景写到
  `runtime/ablation_scenario.json`，但没有任何 MCP 服务读取它。评测时 Agent 查
  `blind-svc` 只能拿到 Prometheus/ES 的 "unavailable"，于是 12 个场景的
  ground_truth 与 Agent 实际看到的数据完全脱节——消融/盲测的 top-1 数字不可用。

本模块把场景文件接到 monitor / cls 两个服务上，且只对场景文件里声明的
`scenario.service` 生效（当前固定为 `blind-svc`），不会影响其它真实服务名。

启用方式：
  默认读取 `runtime/ablation_scenario.json`；可用环境变量 `AIOPS_SCENARIO_FILE`
  指向其它场景文件。文件不存在时返回 None，服务行为完全不变。
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

_DEFAULT_PATH = Path("runtime") / "ablation_scenario.json"

# 场景里的指标形态是 "normal"/"moderate"/"rising"，mock_scenario 的曲线名是
# "network"/"complex_overload"/"infra_cpu"。这里做一层映射，复用已有的曲线生成。
_SHAPE_TO_CURVE = {
    "normal": "network",
    "moderate": "complex_overload",
    "rising": "infra_cpu",
}


def scenario_path() -> Path:
    override = os.environ.get("AIOPS_SCENARIO_FILE")
    return Path(override) if override else _DEFAULT_PATH


def load_scenario() -> Optional[Dict[str, Any]]:
    """读取并校验场景文件；不存在或格式不对时返回 None。"""
    path = scenario_path()
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    scenario = data.get("scenario") or {}
    if not scenario.get("service"):
        return None
    return data


def match_service(service_name: str) -> Optional[Dict[str, Any]]:
    """仅当查询的服务名与场景声明的服务名一致时返回场景，避免污染真实服务。"""
    data = load_scenario()
    if not data:
        return None
    target = str((data.get("scenario") or {}).get("service") or "").strip().lower()
    asked = str(service_name or "").strip().lower()
    if not target or asked != target:
        return None
    return data


def scenario_active() -> bool:
    """当前是否处于消融/盲测夹具模式。

    必须显式设置 `AIOPS_SCENARIO_FILE` 才算启用：`runtime/ablation_scenario.json`
    会留在工作区，如果只看文件是否存在，开发机上的真实探测/测试会被整体关掉。
    评测脚本启动 MCP 服务时会显式注入这个环境变量。
    """
    return bool(os.environ.get("AIOPS_SCENARIO_FILE")) and load_scenario() is not None


def _parse_local_timestamp(value: Any) -> Optional[datetime]:
    try:
        stamp = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    # 场景生成器写的是本地时间（无 tzinfo）；按本机时区解释后转 UTC，
    # 与真实日志的 event_timestamp 口径一致。
    if stamp.tzinfo is None:
        stamp = stamp.astimezone()
    return stamp.astimezone(timezone.utc)


def scenario_logs(data: Dict[str, Any], query: Optional[str] = None,
                  limit: int = 100) -> List[Dict[str, Any]]:
    """把场景日志转成 CLS 工具契约 {timestamp(UTC Z), level, message}。"""
    raw_logs = list((data.get("scenario") or {}).get("logs") or [])
    wanted_levels = {
        match.group(1).upper()
        for match in re.finditer(r"level\s*:\s*([A-Za-z]+)", str(query or ""), re.I)
    }
    text = str(query or "").strip()

    rows: List[Dict[str, Any]] = []
    for item in raw_logs:
        if not isinstance(item, dict):
            continue
        level = str(item.get("level") or "INFO").upper()
        # `level:ERROR OR level:WARN` 这类多级别查询要全部保留；
        # 只取第一个级别会漏掉 WARN 主治日志（1010 接口场景曾因此拿不到接口证据）。
        if wanted_levels and level not in wanted_levels:
            continue
        stamp = _parse_local_timestamp(item.get("timestamp"))
        rows.append({
            "timestamp": (stamp.isoformat().replace("+00:00", "Z")
                          if stamp else ""),
            "level": level,
            "message": str(item.get("message") or ""),
        })
    rows.sort(key=lambda row: row.get("timestamp") or "", reverse=True)
    return rows[: max(1, int(limit or 100))]


def scenario_topics(data: Dict[str, Any]) -> List[Dict[str, Any]]:
    service = str((data.get("scenario") or {}).get("service") or "").strip()
    return [{
        "topic_id": f"{service}-logs",
        "topic_name": f"{service}-logs",
        "service_name": service,
        "description": "本地消融场景夹具（ablation_scenario.json）",
    }]


def scenario_metric_points(data: Dict[str, Any], metric: str,
                           start: datetime, end: datetime,
                           interval_min: int) -> List[Dict[str, Any]]:
    """按场景的指标形态生成数据点，复用 mock_scenario 的曲线生成器。"""
    from mcp_servers.mock_scenario import build_points

    metrics = (data.get("scenario") or {}).get("metrics") or {}
    raw_shape = metrics.get("mem" if metric == "memory" else metric, "normal")
    curve = _SHAPE_TO_CURVE.get(str(raw_shape).strip().lower(), "network")
    try:
        return build_points(curve, metric, start, end, max(1, int(interval_min)))
    except Exception:
        return []


def metric_result(data: Dict[str, Any], service_name: str, metric: str,
                  start: datetime, end: datetime, interval_min: int,
                  metric_name: str, interval: str,
                  threshold: float) -> Dict[str, Any]:
    """组装与 monitor_server 其它分支同形的指标返回。"""
    from mcp_servers.prometheus_client import _summarize

    points = scenario_metric_points(data, metric, start, end, interval_min)
    shape = ((data.get("scenario") or {}).get("metrics") or {}).get(
        "mem" if metric == "memory" else metric, "normal")
    return {
        "service_name": service_name,
        "metric_name": metric_name,
        "scenario": f"ablation_fixture:{shape}",
        "interval": interval,
        "data_source": "scenario_fixture",
        "data_source_note": (
            "[数据来源: 本地消融场景夹具(ablation_scenario.json)，"
            "仅用于离线评测，不是生产 Prometheus 实时数据]"
        ),
        "data_points": points,
        **_summarize(points, threshold, metric_name),
    }
