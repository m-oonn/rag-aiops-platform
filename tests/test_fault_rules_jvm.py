"""JVM 线程转储采集单测。"""

from unittest.mock import patch

from src.agent.aiops.collectors import jvm as jvm_module


def test_jvm_containers_prefers_explicit_targets():
    assert jvm_module.jvm_containers("app-a, app-b") == ["app-a", "app-b"]


def test_jvm_containers_discovers_java_images():
    rows = [
        {"name": "shop", "state": "running", "image": "mcr.microsoft.com/openjdk/jdk:17-ubuntu"},
        {"name": "redis", "state": "running", "image": "redis:7-alpine"},
        {"name": "old", "state": "exited", "image": "openjdk:17"},
    ]
    with patch.object(jvm_module, "collect_containers", return_value=(rows, None)):
        assert jvm_module.jvm_containers("") == ["shop"]


def test_thread_dump_parses_jstack_output():
    calls = []

    def fake_exec(container, args, timeout=10):
        calls.append(args)
        if args[-1].endswith("head -n1"):
            return "1234\n"
        return ('Full thread dump\n"Thread-1" #10 BLOCKED\n'
                '\t- waiting to lock <0x01> (a java.lang.Object)\n'
                "Found one Java-level deadlock:\n")

    with patch.object(jvm_module, "exec_read", side_effect=fake_exec):
        payload = jvm_module.collect_thread_dump("shop")
    assert payload["error"] is None
    assert any("Found one Java-level deadlock" in line for line in payload["lines"])
    assert "1234" in " ".join(str(item) for item in calls)


def test_thread_dump_reports_missing_java_process():
    with patch.object(jvm_module, "exec_read", return_value=""):
        payload = jvm_module.collect_thread_dump("shop")
    assert payload["lines"] == []
    assert "Java 进程" in payload["error"]
