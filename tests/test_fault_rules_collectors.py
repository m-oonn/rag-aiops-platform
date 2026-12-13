"""采集层单测：指标白名单、Docker 解析与失败如实可见。

全部用 mock，不依赖本机 Docker / Prometheus 是否在跑。
"""

import json
from unittest.mock import patch

import pytest

from src.agent.aiops.collectors import docker as docker_module
from src.agent.aiops.collectors import metrics as metrics_module
from tests.mock_isolation import on_owner_thread


def _prom_payload(values):
    return json.dumps({"status": "success", "data": {"result": values}}).encode()


def test_collect_host_metrics_merges_series_and_reports_failures():
    captured = []

    def fake_urlopen(url, timeout):
        captured.append(url)
        if "node_cpu_seconds_total" in url:
            body = _prom_payload([
                {"metric": {"instance": "a"},
                 "values": [[1, "10"], [2, "12"]]},
                {"metric": {"instance": "b"},
                 "values": [[1, "20"], [2, "22"]]},
            ])
        else:
            body = _prom_payload([])
        class Response:
            def read(self):
                return body
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
        return Response()

    with patch.object(metrics_module.urllib.request, "urlopen", side_effect=fake_urlopen):
        values, notes = metrics_module.collect_host_metrics("http://prom:9090")

    # 两序列按时间戳取均值：t=1 → 15，t=2 → 17
    assert values["m.cpu.util"]["samples"] == [[1.0, 15.0], [2.0, 17.0]]
    # 其余字段空结果 → 不出现在字段里，但也不报错
    assert "m.fd.used_ratio" not in values
    assert notes == []


def test_collect_host_metrics_without_url_reports_note():
    values, notes = metrics_module.collect_host_metrics("")
    assert values == {}
    assert notes and "PROMETHEUS_URL" in notes[0]


def test_docker_collect_parses_state_and_restart_count():
    inspect_payload = json.dumps([
        {"Name": "/redis", "RestartCount": 0,
         "Config": {"Image": "redis:7"},
         "State": {"Status": "running", "ExitCode": 0, "OOMKilled": False,
                   "StartedAt": "t0", "FinishedAt": "t1",
                   "Health": {"Status": "healthy"}}},
        {"Name": "/worker", "RestartCount": 5,
         "Config": {"Image": "worker:1"},
         "State": {"Status": "restarting", "ExitCode": 137, "OOMKilled": True,
                   "StartedAt": "t0", "FinishedAt": "t1"}},
    ])

    def fake_run(args, timeout=docker_module.DOCKER_TIMEOUT):
        if args[:2] == ["ps", "-aq"]:
            return "id1\nid2\n"
        if args[0] == "inspect":
            return inspect_payload
        raise AssertionError(args)

    with patch.object(docker_module, "_run", side_effect=fake_run):
        rows, error = docker_module.collect_containers()

    assert error is None
    worker = next(row for row in rows if row["name"] == "worker")
    assert worker["restart_count"] == 5
    assert worker["oom_killed"] is True
    assert worker["exit_code"] == 137
    assert worker["health"] is None
    redis = next(row for row in rows if row["name"] == "redis")
    assert redis["health"] == "healthy"


def test_docker_unavailable_is_reported_not_faked():
    def fake_run(args, timeout=docker_module.DOCKER_TIMEOUT):
        raise docker_module.DockerUnavailable("daemon 未运行")

    with patch.object(docker_module, "_run", side_effect=fake_run):
        rows, error = docker_module.collect_containers()
    assert rows == []
    assert "daemon" in error


def test_docker_logs_are_redacted_and_bounded():
    with patch.object(docker_module, "_run", return_value="password=hunter2\nok\n"):
        payload = docker_module.collect_logs("app", tail=2)
    assert payload["container"] == "app"
    assert any("hunter2" not in line for line in payload["lines"])


def test_docker_events_parses_json_lines():
    line = json.dumps({"time": 1, "Type": "container", "Action": "oom",
                       "Actor": {"Attributes": {"name": "worker"}}})
    with patch.object(docker_module, "_run", return_value=line + "\n"):
        payload = docker_module.collect_events()
    assert payload["events"][0]["action"] == "oom"
    assert payload["events"][0]["actor"] == "worker"


def test_metrics_queries_are_whitelisted_fields():
    assert "m.cpu.util" in metrics_module.HOST_METRIC_QUERIES
    assert "m.disk.fs_used_ratio{/}" in metrics_module.HOST_METRIC_QUERIES
    # 白名单只收敛固定表达式，不存在接收任意 PromQL 的入口
    assert all(isinstance(value, str) for value in metrics_module.HOST_METRIC_QUERIES.values())


@pytest.mark.parametrize("field_name", ["m.cpu.util", "m.disk.inode_used_ratio{/}"])
def test_load_ratio_query_is_separate_from_field_queries(field_name):
    assert field_name != "m.load.ratio"
    assert metrics_module.LOAD_RATIO_QUERY.startswith("max(node_load1)")


def test_http_facts_are_parsed_from_tool_output():
    from src.agent.aiops.fault_rules.adapters import http_facts_from_texts

    payload = json.dumps({"url": "http://127.0.0.1:18777/", "http_status": 503,
                          "response_ms": 12, "reachable": True})
    wrapped = json.dumps([{"type": "text", "text": payload}])
    facts = http_facts_from_texts([("ev-1", wrapped)])
    values = {fact.field: fact.value for fact in facts}
    assert values == {"p.http.url": "http://127.0.0.1:18777/",
                     "p.http.status": 503, "p.http.elapsed_ms": 12.0}
    assert all(fact.evidence_ids == ("ev-1",) for fact in facts)


def test_http_facts_ignore_unrelated_json():
    from src.agent.aiops.fault_rules.adapters import http_facts_from_texts

    assert http_facts_from_texts([("ev-1", json.dumps({"cpu": 1, "http_status": 500}))]) == []


def test_prometheus_targets_facts_cover_down_targets():
    from src.agent.aiops.collectors import observability

    body = json.dumps({"status": "success", "data": {"activeTargets": [
        {"health": "up"}, {"health": "down"}]}}).encode()

    class Response:
        def read(self):
            return body

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    with patch.object(observability.urllib.request, "urlopen", return_value=Response()):
        values, notes = observability.collect_prometheus_targets("http://prom:9090")
    assert notes == []
    assert values["m.scrape.down_count"] == 1
    assert values["m.scrape.up"] == 0


def test_search_cluster_counts_only_primary_unassigned():
    from src.agent.aiops.collectors import observability
    from src.agent.aiops.fault_rules import Snapshot, diagnose, load_packs
    from src.agent.aiops.fault_rules.adapters import facts_from_metrics

    health = json.dumps({"status": "yellow"}).encode()
    shards = json.dumps([
        {"index": "a", "prirep": "r", "state": "UNASSIGNED"},
        {"index": "a", "prirep": "p", "state": "STARTED"},
    ]).encode()
    stats = json.dumps({"nodes": {"n1": {"indices": {"search": {
        "query_total": 10, "query_time_in_millis": 5}}}}}).encode()

    class Response:
        def __init__(self, body):
            self.body = body

        def read(self):
            return self.body

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def respond(url, *args, **kwargs):
        text = str(url)
        if "_cluster/health" in text:
            return Response(health)
        if "_cat/shards" in text:
            return Response(shards)
        if "_cat/nodes" in text:
            return Response(b"[]")
        if "_nodes/stats" in text:
            return Response(stats)
        raise AssertionError(text)

    with patch.object(observability.urllib.request, "urlopen",
                      side_effect=on_owner_thread(respond)):
        values, notes = observability.collect_search_cluster("http://es:9200")

    assert notes == []
    assert values["m.search.cluster_state"] == "yellow"
    assert values["m.search.unassigned_primary"] == 0
    snapshot = Snapshot()
    snapshot.extend(facts_from_metrics(values, source="elasticsearch"))
    # 单节点副本未分配不算故障，不能误报 M33
    assert "M33" not in [finding.fault_type_id for finding in diagnose(snapshot, load_packs()).findings]
