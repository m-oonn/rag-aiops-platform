"""Elasticsearch 变更/发布事件后端(change_server 真实链路唯一实现)。

与日志侧(cls_client)同源同纪律:
  - 复用同一 ES 集群(settings.CHANGE_ES_URL 留空时回退 CLS_ES_URL);
  - 探活 / 鉴权(ApiKey 优先 Basic Auth) / TLS / 时间转换逻辑一致;
  - 不设 mock 分支: 后端不可达时如实返回"数据不可用"声明,绝不编造变更记录。

语义映射(变更事件 → ES 概念):
  - 变更事件集中存放于单个索引模式 settings.CHANGE_INDEX_PATTERN(默认
    "change-events-*"),用 service 字段区分服务 —— 与日志"每服务一索引"不同,
    变更事件天然是全局流水(一次发布可能同时影响多个服务)。
  - 服务名先经 service_map.resolve_service(name, "changes") 归一化并展开候选,
    解决"用户说订单服务、变更系统记 order-service"的对不齐问题。
  - 字段用 settings.CHANGE_*_FIELD 映射到语义字段。

设计取舍:
  - 只用 requests 直连 ES REST API,不引入 elasticsearch SDK(少一个重依赖)。
  - 变更事件是根因鉴别的**独立证据源**(与指标/日志正交): 造假同样会污染结论,
    故与日志侧一样只回真实数据或"不可用"声明。

由 change_server.py 在独立进程中 import 使用。
"""

import json
import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import requests

from mcp_servers.service_map import resolve_service
from mcp_servers.es_response import event_timestamp, require_complete_search, search_coverage, source_field
from src.settings import settings

logger = logging.getLogger("Change_Client")

# 集群健康为这三种状态时都认为可查询(yellow=副本未分配,但主分片可读)
_HEALTHY_STATES = ("green", "yellow", "red")


def use_es_backend() -> bool:
    """配了变更事件 ES 地址时才启用真实后端(留空则回退 CLS_ES_URL)。"""
    return bool(settings.RESOLVED_CHANGE_ES_URL.strip())


def _to_iso_utc(ms: Optional[int]) -> str:
    """毫秒时间戳 → ES range 查询用的 ISO8601(UTC)。"""
    if not ms:
        return ""
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _ratio_value(value: Any) -> Optional[float]:
    """比例归一化：0.1 / "10%" / 10 统一转成 0–1；非法或越界返回 None。"""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if text.endswith("%"):
            try:
                return max(0.0, min(float(text[:-1]) / 100.0, 1.0))
            except ValueError:
                return None
        try:
            value = float(text)
        except ValueError:
            return None
    if isinstance(value, (int, float)):
        number = float(value)
        if number > 1:
            number = number / 100.0
        return max(0.0, min(number, 1.0))
    return None


class ChangeClient:
    """Elasticsearch 变更事件客户端(单例由 change_server 持有)。"""

    def __init__(self) -> None:
        self.base_url = settings.RESOLVED_CHANGE_ES_URL.rstrip("/")
        self.timeout = settings.CHANGE_TIMEOUT_SECONDS
        self.index_pattern = settings.CHANGE_INDEX_PATTERN
        self.ts_field = settings.CHANGE_TIMESTAMP_FIELD
        self.service_field = settings.CHANGE_SERVICE_FIELD
        self.id_field = settings.CHANGE_ID_FIELD
        self.type_field = settings.CHANGE_TYPE_FIELD
        self.operator_field = settings.CHANGE_OPERATOR_FIELD
        self.version_field = settings.CHANGE_VERSION_FIELD
        self.desc_field = settings.CHANGE_DESCRIPTION_FIELD
        self.status_field = settings.CHANGE_STATUS_FIELD
        self.batch_field = settings.CHANGE_BATCH_FIELD
        self.step_field = settings.CHANGE_STEP_FIELD
        self.depends_on_field = settings.CHANGE_DEPENDS_ON_FIELD
        self.canary_field = settings.CHANGE_CANARY_FIELD
        self.strategy_field = settings.CHANGE_STRATEGY_FIELD
        self.available = self._probe()

    def _request_kwargs(self) -> Dict[str, Any]:
        """鉴权 / TLS 参数(未配置时不带鉴权头)。

        ES ApiKey 优先于 Basic Auth(与日志侧一致);两者都未配则匿名直连。
        """
        kwargs: Dict[str, Any] = {"verify": settings.CLS_ES_VERIFY_SSL}
        if settings.CLS_ES_API_KEY:
            kwargs["headers"] = {"Authorization": f"ApiKey {settings.CLS_ES_API_KEY}"}
        elif settings.CLS_ES_USERNAME:
            kwargs["auth"] = (settings.CLS_ES_USERNAME, settings.CLS_ES_PASSWORD)
        return kwargs

    def _probe(self) -> bool:
        try:
            resp = requests.get(f"{self.base_url}/_cluster/health", timeout=self.timeout,
                                **self._request_kwargs())
            if resp.status_code != 200:
                logger.warning("ES 探活异常: HTTP %s", resp.status_code)
                return False
            return resp.json().get("status") in _HEALTHY_STATES
        except Exception as e:
            logger.warning("ES 探活失败(%s): %s", self.base_url, e)
            return False

    # —— 服务名归一化(经 service_map,让口头名/监控名也能落到变更 service 字段) ——

    def _service_candidates(self, service_name: str) -> List[str]:
        return resolve_service(service_name, "changes")

    def search_changes(self, service_name: str, start_time: int, end_time: int,
                       change_type: Optional[str] = None, limit: int = 50) -> Dict[str, Any]:
        """查某服务在 [start_time, end_time] 内的变更事件(按时间倒序)。

        返回结构与日志侧对齐: 带 data_source / total / changes,查询失败返回
        data_source=unavailable + error,不伪造记录。
        """
        base = {"service_name": service_name, "start_time": start_time, "end_time": end_time,
                "change_type": change_type, "limit": limit}
        must: List[Dict[str, Any]] = []
        window = {"gte": _to_iso_utc(start_time), "lte": _to_iso_utc(end_time)}
        if window["gte"] and window["lte"]:
            must.append({"range": {self.ts_field: window}})

        candidates = self._service_candidates(service_name)
        if candidates:
            # match_phrase 在 text 与 keyword 字段上都可用(term 只对 keyword 生效),
            # 避免真实集群 mapping 未知时因字段类型不符而检索落空。
            must.append({"bool": {
                "should": [query for c in candidates for query in (
                    {"term": {self.service_field: c}},
                    {"term": {self.service_field + '.keyword': c}},
                )],
                "minimum_should_match": 1,
            }})
        if change_type:
            must.append({"match_phrase": {self.type_field: change_type}})

        try:
            resp = requests.post(
                f"{self.base_url}/{self.index_pattern}/_search",
                json={"query": {"bool": {"must": must}},
                      "size": limit,
                      "sort": [{self.ts_field: {"order": "desc"}}]},
                timeout=self.timeout,
                **self._request_kwargs(),
            )
            resp.raise_for_status()
            body = resp.json()
            require_complete_search(body)
            for hit in body['hits']['hits']:
                services = source_field(hit['_source'], self.service_field)
                services = services if isinstance(services, list) else [services]
                if not any(service in candidates for service in services):
                    raise ValueError('Returned change service does not match the requested identity; verify field mapping and retry')
        except Exception as e:
            logger.warning("ES 变更事件查询失败(service=%s): %s", service_name, e)
            return {**base, "total": 0, "changes": [], "took_ms": 0,
                    "data_source": "unavailable",
                    "data_source_note": f"[数据来源: 真实变更数据不可用 —— 查询失败({e}); 无有效变更记录]",
                    "error": f"ES 查询失败: {e}", "message": "ES 变更事件查询失败"}

        hits = body.get("hits", {})
        raw_total = hits.get("total")
        total = raw_total.get("value", 0) if isinstance(raw_total, dict) else (raw_total or 0)
        changes = [self._to_change(h.get("_source", {}), h.get("_id"))
                   for h in hits.get("hits", [])]
        return {**base, "total": total, "changes": changes, **search_coverage(hits),
                "took_ms": body.get("took", 0),
                "data_source": "elasticsearch",
                "message": f"成功查询 {len(changes)} 条变更记录"}

    def search_batch_changes(self, batch_id: str, limit: int = 100) -> Dict[str, Any]:
        """查同一发布批次内的全部变更（跨服务），用于核对发布先后。

        与 search_changes 的区别：按批次号而不是服务名过滤，返回的是"一批发布里
        各服务各自的步骤"。批次号为空时直接返回不可用声明，不猜测。
        """
        base = {"batch_id": batch_id, "limit": limit}
        if not str(batch_id or "").strip():
            return {**base, "total": 0, "changes": [], "took_ms": 0,
                    "data_source": "unavailable",
                    "data_source_note": "[数据来源: 批次号为空, 无法查询批次变更]",
                    "message": "批次号为空"}
        batch_id = str(batch_id).strip()
        try:
            resp = requests.post(
                f"{self.base_url}/{self.index_pattern}/_search",
                json={"query": {"bool": {"should": [
                          {"term": {self.batch_field: batch_id}},
                          {"term": {self.batch_field + ".keyword": batch_id}},
                      ], "minimum_should_match": 1}},
                      "size": limit,
                      "sort": [{self.ts_field: {"order": "asc"}}]},
                timeout=self.timeout,
                **self._request_kwargs(),
            )
            resp.raise_for_status()
            body = resp.json()
            require_complete_search(body)
            for hit in body["hits"]["hits"]:
                stored = str(source_field(hit["_source"], self.batch_field) or "").strip()
                if stored != batch_id:
                    raise ValueError(
                        "Returned change batch does not match the requested batch; "
                        "verify field mapping and retry")
        except Exception as e:
            logger.warning("ES 批次变更查询失败(batch=%s): %s", batch_id, e)
            return {**base, "total": 0, "changes": [], "took_ms": 0,
                    "data_source": "unavailable",
                    "data_source_note": f"[数据来源: 批次变更数据不可用 —— 查询失败({e}); 无有效批次记录]",
                    "error": f"ES 查询失败: {e}", "message": "ES 批次变更查询失败"}

        hits = body.get("hits", {})
        raw_total = hits.get("total")
        total = raw_total.get("value", 0) if isinstance(raw_total, dict) else (raw_total or 0)
        changes = [self._to_change(h.get("_source", {}), h.get("_id"))
                   for h in hits.get("hits", [])]
        changes.sort(key=lambda item: (item.get("release_step") is None,
                                       item.get("release_step") or 0,
                                       str(item.get("timestamp") or "")))
        return {**base, "total": total, "changes": changes, **search_coverage(hits),
                "took_ms": body.get("took", 0),
                "data_source": "elasticsearch",
                "message": f"成功查询批次 {batch_id} 的 {len(changes)} 条变更记录"}

    def get_change_detail(self, change_id: str) -> Dict[str, Any]:
        """按 change_id 取单条变更的完整详情。

        按天滚动索引下，同一条变更可能被重复写入多个日索引（重灌/重放/回填），
        甚至同一 id 的记录内容被后续回填改写。这里统一按时间倒序取**最新一份**，
        内容不一致时只加 `conflict_note` 提示，不再整条判不可用——旧索引残留
        不应该把真实链路的变更详情打断。
        """
        base = {"change_id": change_id}
        try:
            resp = requests.post(
                f"{self.base_url}/{self.index_pattern}/_search",
                json={"query": {"bool": {"should": [
                          {"term": {self.id_field: change_id}},
                          {"term": {self.id_field + '.keyword': change_id}},
                          {"term": {"_id": change_id}},
                      ], "minimum_should_match": 1}},
                      "size": 5,
                      "sort": [{self.ts_field: {"order": "desc"}}]},
                timeout=self.timeout,
                **self._request_kwargs(),
            )
            resp.raise_for_status()
            body = resp.json()
            require_complete_search(body)
            hits = body['hits']['hits']
            if hits and change_id not in (source_field(hits[0]['_source'], self.id_field), hits[0].get('_id')):
                raise ValueError('Returned change identifier does not match the request; verify field mapping and retry')
        except Exception as e:
            logger.warning("ES 变更详情查询失败(change_id=%s): %s", change_id, e)
            return {**base, "found": False, "change": None,
                    "data_source": "unavailable",
                    "data_source_note": f"[数据来源: 真实变更数据不可用 —— 查询失败({e}); 无有效变更记录]",
                    "error": f"ES 查询失败: {e}", "message": "ES 变更详情查询失败"}

        hits = body.get("hits", {}).get("hits", [])
        if not hits:
            return {**base, "found": False, "change": None,
                    "data_source": "elasticsearch",
                    "message": f"未找到 change_id={change_id} 的变更记录"}
        hit = hits[0]
        result = {**base, "found": True,
                  "change": self._to_change(hit.get("_source", {}), hit.get("_id")),
                  "data_source": "elasticsearch",
                  "message": "找到变更记录"}
        if len({self._change_signature(self._to_change(h.get("_source", {}), h.get("_id")))
                for h in hits}) > 1:
            result["conflict_note"] = (
                f"同一 change_id 命中 {len(hits)} 条内容不同的记录，已按时间取最新一条")
        return result

    def _to_change(self, src: Dict[str, Any], doc_id: Optional[str] = None) -> Dict[str, Any]:
        """把一条 ES 文档按配置字段映射成变更事件语义结构。

        批次 / 灰度 / 依赖字段是阶段 1 的透传项：平台没给就返回空值，
        由下游规则按 unknown 处理，不用默认值编造。
        """
        canary_raw = source_field(src, self.canary_field)
        canary = None
        if isinstance(canary_raw, dict):
            canary = {
                "plan_ratio": _ratio_value(canary_raw.get("plan_ratio")),
                "actual_ratio": _ratio_value(canary_raw.get("actual_ratio")),
                "stage": canary_raw.get("stage"),
            }
        depends_raw = source_field(src, self.depends_on_field)
        if isinstance(depends_raw, str):
            depends = [item.strip() for item in depends_raw.split(",") if item.strip()]
        elif isinstance(depends_raw, list):
            depends = [str(item) for item in depends_raw if str(item).strip()]
        else:
            depends = []
        step_raw = source_field(src, self.step_field)
        try:
            release_step = int(step_raw) if step_raw is not None and str(step_raw).strip() != "" else None
        except (TypeError, ValueError):
            release_step = None
        return {
            "change_id": str(source_field(src, self.id_field) or doc_id or ""),
            **event_timestamp(source_field(src, self.ts_field)),
            "service": str(source_field(src, self.service_field) or ""),
            "change_type": str(source_field(src, self.type_field) or ""),
            "operator": str(source_field(src, self.operator_field) or ""),
            "version": str(source_field(src, self.version_field) or ""),
            "description": str(source_field(src, self.desc_field) or ""),
            "status": str(source_field(src, self.status_field) or ""),
            "release_batch_id": str(source_field(src, self.batch_field) or ""),
            "release_step": release_step,
            "depends_on": depends,
            "rollout_strategy": str(source_field(src, self.strategy_field) or ""),
            "canary": canary,
        }

    @staticmethod
    def _change_signature(change: Dict[str, Any]) -> str:
        """同一 change_id 的多份文档是否描述同一事件：比对身份与内容字段。

        只忽略 `_id` 与时间戳的原始写法（`timestamp_raw`/`timestamp_note`），
        其余字段（时间点、服务、类型、版本、描述、状态）任一不同都算内容冲突。
        """
        identity = {
            key: change.get(key)
            for key in ("timestamp", "service", "change_type", "operator", "version",
                        "description", "status", "release_batch_id", "release_step",
                        "depends_on", "rollout_strategy", "canary")
        }
        return json.dumps(identity, ensure_ascii=False, sort_keys=True, default=str)

    @staticmethod
    def _format_ts(raw: Any) -> str:
        return event_timestamp(raw)['timestamp']
