"""中间件内部指标采集的离线单测（Redis INFO / RabbitMQ 管理 API）。"""

import json
from unittest.mock import patch

from src.agent.aiops.collectors import rabbitmq as rabbit_module
from src.agent.aiops.collectors import redis as redis_module
from tests.mock_isolation import on_owner_thread, per_thread_sequence

REDIS_SAMPLE_1 = """# Server
redis_version:7.4.11
# Clients
connected_clients:95
maxclients:100
# Memory
used_memory:104857600
maxmemory:268435456
# Stats
keyspace_hits:800
keyspace_misses:200
evicted_keys:10
rejected_connections:0
# Replication
role:slave
master_last_io_seconds_ago:12
"""

REDIS_SAMPLE_2 = """# Clients
connected_clients:96
maxclients:100
# Memory
used_memory:209715200
maxmemory:268435456
# Stats
keyspace_hits:900
keyspace_misses:400
evicted_keys:25
rejected_connections:3
# Replication
role:slave
master_last_io_seconds_ago:15
"""


def test_redis_collector_computes_windowed_facts():
    with patch.object(redis_module, "exec_read",
                      side_effect=per_thread_sequence([REDIS_SAMPLE_1, REDIS_SAMPLE_2])), \
         patch.object(redis_module, "_bigkey_bytes", return_value=None), \
         patch.object(redis_module.time, "sleep", return_value=None):
        values, notes = redis_module.collect_redis("rag_redis")

    assert notes == []
    # 第二次采样：命中率 900/(900+400)=0.692，较第一次 0.8 下滑
    assert round(values["x.cache.hit_ratio"], 3) == 0.692
    assert round(values["x.cache.hit_drop"], 3) == 0.108
    assert values["x.cache.evicted_delta"] == 15
    assert round(values["x.cache.conn_used_ratio"], 2) == 0.96
    assert values["x.cache.memory_used_ratio"] == 209715200 / 268435456
    assert values["x.cache.rejected_connections"] == 3
    assert values["x.cache.repl_lag_sec"] == 15


def test_redis_collector_reports_unavailable_without_faking():
    from src.agent.aiops.collectors.docker import DockerUnavailable

    with patch.object(redis_module, "exec_read", side_effect=DockerUnavailable("no daemon")):
        values, notes = redis_module.collect_redis("rag_redis")
    assert values == {}
    assert notes and "no daemon" in notes[0]


def test_redis_collector_reads_cluster_migration_state():
    info = REDIS_SAMPLE_2 + "cluster_enabled:1\ncluster_state:ok\n"
    nodes = ("07c3 node-1 127.0.0.1:6379@16379 myself,master - 0 0 1 connected "
             "0-100 [200->-07c4]\n")
    samples = [REDIS_SAMPLE_1, info, nodes]
    with patch.object(redis_module, "exec_read", side_effect=per_thread_sequence(samples)), \
         patch.object(redis_module, "_bigkey_bytes", return_value=None), \
         patch.object(redis_module.time, "sleep", return_value=None):
        values, _ = redis_module.collect_redis("rag_redis")

    assert values["x.cache.cluster_state"] == "ok"
    assert values["x.cache.migrating"] is True

    from src.agent.aiops.fault_rules import build_snapshot, diagnose, load_packs

    snapshot = build_snapshot(metrics=values,
                              texts=[("ev-log", "MOVED 3999 127.0.0.1:6380")])
    ids = {finding.fault_type_id for finding in diagnose(snapshot, load_packs()).findings}
    assert "M22" in ids


def test_redis_containers_filters_by_image():
    rows = [
        {"name": "rag_redis", "state": "running", "image": "redis:7-alpine"},
        {"name": "app", "state": "running", "image": "docker-app:latest"},
        {"name": "old_redis", "state": "exited", "image": "redis:7-alpine"},
    ]
    with patch.object(redis_module, "collect_containers", return_value=(rows, None)):
        assert redis_module.redis_containers() == ["rag_redis"]


def _response(payload):
    class Response:
        def read(self):
            return json.dumps(payload).encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    return Response()


def test_rabbitmq_collector_sums_queues():
    queues = [
        {"messages": 900, "consumers": 1, "messages_details": {"rate": 12.5}},
        {"messages": 250, "consumers": 0, "messages_details": {"rate": -1.0}},
        {"messages": 0, "consumers": 2},
    ]
    with patch.object(rabbit_module.urllib.request, "urlopen", return_value=_response(queues)):
        values, notes = rabbit_module.collect_rabbitmq("http://127.0.0.1:15672")
    assert notes == []
    assert values["x.mq.consumer_lag"] == 1150
    assert values["x.mq.queue_max_depth"] == 900
    assert values["x.mq.consumers"] == 3
    assert values["x.mq.lag_growth_rate"] == 11.5


def test_rabbitmq_collector_reports_unavailable():
    with patch.object(rabbit_module.urllib.request, "urlopen", side_effect=OSError("refused")):
        values, notes = rabbit_module.collect_rabbitmq("http://127.0.0.1:15672")
    assert values == {}
    assert notes and "refused" in notes[0]


def test_rabbitmq_collector_reads_dlq_stats_and_health():
    queues = [
        {"name": "orders", "messages": 10, "consumers": 1,
         "message_stats": {"publish": 500, "deliver_get": 100}},
        {"name": "orders.dlq", "messages": 3, "consumers": 0},
    ]
    responses = [
        _response(queues),
        _response({"status": "ok"}),
        _response([{"mem_used": 50, "mem_limit": 100,
                    "disk_free": 10, "disk_free_limit": 20}]),
    ]
    with patch.object(rabbit_module.urllib.request, "urlopen",
                      side_effect=per_thread_sequence(responses)):
        values, notes = rabbit_module.collect_rabbitmq("http://127.0.0.1:15672")

    assert notes == []
    assert values["x.mq.dlq_depth"] == 3
    assert values["x.mq.produce_minus_consume"]["samples"][-1][1] == 400
    assert values["x.mq.broker_up"] is True
    assert values["x.mq.mem_used_ratio"] == 0.5
    assert values["x.mq.disk_alarm"] is True

    from src.agent.aiops.fault_rules import build_snapshot, diagnose, load_packs

    snapshot = build_snapshot(metrics=values)
    ids = {finding.fault_type_id for finding in diagnose(snapshot, load_packs()).findings}
    assert {"M25", "M27"} <= ids


def test_rabbitmq_broker_unreachable_sets_broker_down():
    def fake(url, *args, **kwargs):
        target = getattr(url, "full_url", str(url))
        if "healthchecks" in target or "nodes" in target:
            raise OSError("connection refused")
        return _response([])

    with patch.object(rabbit_module.urllib.request, "urlopen", side_effect=fake):
        values, _ = rabbit_module.collect_rabbitmq("http://127.0.0.1:15672")

    assert values["x.mq.broker_up"] is False

    from src.agent.aiops.fault_rules import build_snapshot, diagnose, load_packs

    snapshot = build_snapshot(metrics=values)
    ids = {finding.fault_type_id for finding in diagnose(snapshot, load_packs()).findings}
    assert "M29" in ids


def test_search_cluster_master_count_detects_split_brain():
    from src.agent.aiops.collectors import observability

    def fake_get(url, timeout):
        if "_cluster/health" in url:
            return {"status": "green"}
        if "_cat/shards" in url:
            return []
        if "_cat/nodes" in url:
            return [{"name": "a", "master": "*"}, {"name": "b", "master": "*"}]
        if "_nodes/stats" in url:
            return {"nodes": {"n1": {"indices": {"search": {
                "query_total": 10, "query_time_in_millis": 5}}}}}
        raise AssertionError(url)

    with patch.object(observability, "_get_json", side_effect=on_owner_thread(fake_get)):
        values, notes = observability.collect_search_cluster("http://es:9200")

    assert notes == []
    assert values["x.search.master_count"] == 2.0

    from src.agent.aiops.fault_rules import build_snapshot, diagnose, load_packs

    snapshot = build_snapshot(metrics=values)
    ids = {finding.fault_type_id for finding in diagnose(snapshot, load_packs()).findings}
    assert "M34" in ids


def test_metric_sources_follow_field_prefix():
    from src.agent.aiops.fault_rules import build_snapshot

    snapshot = build_snapshot(metrics={
        "m.cpu.util": 1.0, "x.cache.hit_ratio": 0.9, "x.mq.consumer_lag": 10,
    })
    assert snapshot.get("m.cpu.util").source == "prometheus"
    assert snapshot.get("x.cache.hit_ratio").source == "redis"
    assert snapshot.get("x.mq.consumer_lag").source == "rabbitmq"
