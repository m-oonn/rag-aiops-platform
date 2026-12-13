"""消息队列（RabbitMQ）证据采集：读管理 API 的队列积压与消费情况。

只读 GET /api/queues，不发布、不清空、不删除队列。管理 API 不可用时如实返回
说明，不伪造队列深度。
"""

from __future__ import annotations

import base64
import json
import time
import urllib.error
import urllib.request
from typing import Any


def _auth_header(username: str, password: str) -> dict[str, str]:
    token = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
    return {"Authorization": f"Basic {token}"}


def _get_json(url: str, headers: dict[str, str], timeout: float) -> Any:
    request = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


_DEAD_LETTER_MARKERS = (".dlq", "_dlq", ".dead", "dead-letter", ".error", "dlx")


def _health(base_url: str, headers: dict[str, str], timeout: float) -> bool | None:
    """Broker 健康：/api/healthchecks/node 返回 ok → True。

    连接层失败 → False（Broker/管理端口不可达）；HTTP 404 等 → None（插件未启用，
    不能据此判宕机）。
    """
    try:
        payload = _get_json(base_url + "/api/healthchecks/node", headers, timeout)
    except urllib.error.HTTPError:
        return None
    except Exception:
        return False
    if not isinstance(payload, dict):
        return None
    return str(payload.get("status") or "").lower() == "ok"


def _node_fields(base_url: str, headers: dict[str, str], timeout: float) -> dict[str, Any]:
    try:
        nodes = _get_json(base_url + "/api/nodes", headers, timeout)
    except Exception:
        return {}
    if not isinstance(nodes, list):
        return {}
    row = next((item for item in nodes if isinstance(item, dict)), None)
    if not row:
        return {}
    values: dict[str, Any] = {}
    mem_used, mem_limit = row.get("mem_used"), row.get("mem_limit")
    if isinstance(mem_used, (int, float)) and isinstance(mem_limit, (int, float)) and mem_limit > 0:
        values["x.mq.mem_used_ratio"] = float(mem_used) / float(mem_limit)
    disk_free, disk_limit = row.get("disk_free"), row.get("disk_free_limit")
    if isinstance(disk_free, (int, float)):
        values["x.mq.disk_free_bytes"] = float(disk_free)
    if isinstance(disk_limit, (int, float)):
        values["x.mq.disk_free_limit_bytes"] = float(disk_limit)
    if isinstance(disk_free, (int, float)) and isinstance(disk_limit, (int, float)):
        values["x.mq.disk_alarm"] = float(disk_free) < float(disk_limit)
    return values


def collect_rabbitmq(base_url: str, username: str = "guest", password: str = "guest",
                     timeout: float = 5.0) -> tuple[dict[str, Any], list[str]]:
    """返回 (字段, 说明)。字段名与规则包 x.mq.* 对齐。"""
    if not base_url:
        return {}, ["未配置消息队列管理地址，未采集队列积压"]
    url = base_url.rstrip("/") + "/api/queues"
    request = urllib.request.Request(url, headers=_auth_header(username, password))
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            queues = json.loads(response.read().decode("utf-8"))
    except Exception as exc:  # 采集失败必须可见
        return {}, [f"RabbitMQ 管理 API 不可用({base_url}): {exc}"]

    if not isinstance(queues, list):
        return {}, ["RabbitMQ 管理 API 返回结构异常，未取得队列数据"]

    lag = 0.0
    rate = 0.0
    consumers = 0.0
    max_depth = 0.0
    publish = 0.0
    deliver = 0.0
    dlq_depth = 0.0
    has_message_stats = False
    for queue in queues:
        if not isinstance(queue, dict):
            continue
        messages = float(queue.get("messages") or 0)
        lag += messages
        max_depth = max(max_depth, messages)
        consumers += float(queue.get("consumers") or 0)
        details = queue.get("messages_details")
        if isinstance(details, dict) and isinstance(details.get("rate"), (int, float)):
            rate += float(details["rate"])
        name = str(queue.get("name") or "").lower()
        if any(marker in name for marker in _DEAD_LETTER_MARKERS):
            dlq_depth += messages
        stats = queue.get("message_stats")
        if isinstance(stats, dict):
            if isinstance(stats.get("publish"), (int, float)):
                publish += float(stats["publish"])
                has_message_stats = True
            delivered = stats.get("deliver_get", stats.get("deliver"))
            if isinstance(delivered, (int, float)):
                deliver += float(delivered)
                has_message_stats = True

    base = base_url.rstrip("/")
    headers = _auth_header(username, password)
    values: dict[str, Any] = {
        "x.mq.consumer_lag": lag,
        "x.mq.lag_growth_rate": rate,
        "x.mq.queue_max_depth": max_depth,
        "x.mq.consumers": consumers,
        "x.mq.dlq_depth": dlq_depth,
    }
    if has_message_stats:
        # deliver_get 含重投递，这里只作为生产/消费缺口的方向性事实
        values["x.mq.consume_minus_produce"] = deliver - publish
        # M27 规则用 agg: last，需要序列形态而不是裸标量
        values["x.mq.produce_minus_consume"] = {
            "samples": [[time.time(), publish - deliver]]}

    broker_up = _health(base, headers, timeout)
    if broker_up is not None:
        values["x.mq.broker_up"] = broker_up
    values.update(_node_fields(base, headers, timeout))
    return values, []
