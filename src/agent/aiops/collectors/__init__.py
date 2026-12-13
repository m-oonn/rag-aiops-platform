"""采集层：把"证据从哪来"与"证据怎么判"分开。

- metrics：Prometheus 直连，白名单表达式 → 台账字段；
- docker：本机 Docker CLI，只读容器状态/日志/事件。
"""

from src.agent.aiops.collectors.docker import (
    DockerUnavailable,
    available as docker_available,
    collect_containers,
    collect_events,
    collect_logs,
    exec_read,
)
from src.agent.aiops.collectors.metrics import (
    HOST_METRIC_QUERIES,
    LOAD_RATIO_QUERY,
    collect_host_metrics,
    query_scalar,
    query_series,
)
from src.agent.aiops.collectors.jvm import (
    collect_thread_dump,
    jvm_containers,
    thread_dump_texts,
)
from src.agent.aiops.collectors.mysql import collect_mysql, mysql_containers
from src.agent.aiops.collectors.observability import (
    collect_prometheus_targets,
    collect_search_cluster,
)
from src.agent.aiops.collectors.rabbitmq import collect_rabbitmq
from src.agent.aiops.collectors.redis import collect_redis, redis_containers
from src.agent.aiops.collectors.tls import collect_tls, tls_targets

__all__ = [
    "DockerUnavailable", "HOST_METRIC_QUERIES", "LOAD_RATIO_QUERY",
    "collect_containers", "collect_events", "collect_host_metrics", "collect_logs",
    "collect_mysql", "collect_prometheus_targets", "collect_rabbitmq", "collect_redis",
    "collect_search_cluster", "collect_thread_dump", "collect_tls", "docker_available",
    "exec_read", "jvm_containers", "mysql_containers", "query_scalar", "query_series",
    "redis_containers", "thread_dump_texts", "tls_targets",
]
