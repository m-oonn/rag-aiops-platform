"""现场问题回归：把「看起来正常、实际没能力」的几处判据改成按能力判。

三个具体现场问题（2026-12-01 真实页面走查）：
1. 演示栈不含 Celery Worker，broker 可达时 `delay()` 仍然成功入队，文档永久停在
   「待处理 0%」，且没有任何错误提示。
2. Milvus 端口通、`/healthz` 200，但 collection 卡在 Loading 无法查询，后端已经
   降级到本地向量库，`/health/dependencies` 却仍报 `milvus: ok`。
3. Docker 探测把「命名管道权限不足」误报成「引擎未运行」，因为只看了退出码。

这三条的共同根因是：判据选了「能连上 / 命令返回 0」，而不是「能力真的可用」。
"""
import asyncio

from scripts import launch_demo
from src.api.routers import health
from src.api.routers import knowledge_base as kb


# ── 1. 文档派发：没有消费者时不能假装派发成功 ────────────────────────


class _Doc:
    id = 42
    kb_id = 1
    chunking_config = None
    celery_task_id = "sentinel"


class _Db:
    def __init__(self):
        self.commits = 0

    def get(self, *args, **kwargs):
        return None

    def commit(self):
        self.commits += 1


class _Tasks:
    def __init__(self):
        self.added = []

    def add_task(self, func, *args):
        self.added.append((func, args))


def _offline(monkeypatch):
    monkeypatch.setattr(kb, "_worker_online", lambda: False)


def test_document_falls_back_to_background_when_no_worker_is_online(monkeypatch):
    _offline(monkeypatch)
    called = {}
    monkeypatch.setattr(kb, "_try_celery_delay", lambda doc_id: called.setdefault("delayed", doc_id))

    doc, db, tasks = _Doc(), _Db(), _Tasks()
    task_id = kb._dispatch_document(doc, db, tasks)

    assert task_id is None
    assert doc.celery_task_id is None
    assert "delayed" not in called, "没有 Worker 时不该再往队列里塞消息"
    assert len(tasks.added) == 1 and tasks.added[0][1] == (doc.id,)


def test_document_still_goes_to_celery_when_a_worker_is_online(monkeypatch):
    monkeypatch.setattr(kb, "_worker_online", lambda: True)
    monkeypatch.setattr(kb, "_try_celery_delay", lambda doc_id: type("T", (), {"id": f"task-{doc_id}"})())

    doc, db, tasks = _Doc(), _Db(), _Tasks()
    task_id = kb._dispatch_document(doc, db, tasks)

    assert task_id == "task-42"
    assert doc.celery_task_id == "task-42"
    assert tasks.added == []


def test_worker_probe_result_is_cached_within_the_ttl(monkeypatch):
    pings = []

    class _Control:
        def ping(self, timeout=1.0):
            pings.append(timeout)
            return []

    class _App:
        control = _Control()

    monkeypatch.setattr("src.worker.celery_app.celery_app", _App())
    monkeypatch.setattr(kb, "_WORKER_PROBE", {"at": 0.0, "online": None})

    assert kb._worker_online() is False
    assert kb._worker_online() is False
    assert len(pings) == 1, "TTL 内不应重复 ping"


# ── 2. Milvus：要按「collection 可查询」判，而不是只看端口 ────────────


def test_milvus_reports_degraded_when_collection_cannot_be_loaded(monkeypatch):
    class _Utility:
        @staticmethod
        def has_collection(name, using=None):
            return True

        @staticmethod
        def load_state(name, using=None):
            return "Loading"

    class _Collection:
        def __init__(self, name, using=None):
            pass

        def load(self, timeout=0):
            raise RuntimeError("Retry timeout: load_collection")

    class _Connections:
        @staticmethod
        def connect(**kwargs):
            return None

        @staticmethod
        def disconnect(alias="default"):
            return None

    import pymilvus
    monkeypatch.setattr(pymilvus, "utility", _Utility, raising=False)
    monkeypatch.setattr(pymilvus, "Collection", _Collection, raising=False)
    monkeypatch.setattr(pymilvus, "connections", _Connections, raising=False)

    result = asyncio.run(health._check_milvus())

    assert result["status"] == "degraded"
    assert "本地向量库" in result["error"]


def test_milvus_reports_ok_when_collection_is_loaded(monkeypatch):
    class _Utility:
        @staticmethod
        def has_collection(name, using=None):
            return True

        @staticmethod
        def load_state(name, using=None):
            return "Loaded"

    class _Connections:
        @staticmethod
        def connect(**kwargs):
            return None

        @staticmethod
        def disconnect(alias="default"):
            return None

    import pymilvus
    monkeypatch.setattr(pymilvus, "utility", _Utility, raising=False)
    monkeypatch.setattr(pymilvus, "connections", _Connections, raising=False)

    result = asyncio.run(health._check_milvus())

    assert result["status"] == "ok"


# ── 3. Docker 探测：权限不足 ≠ 引擎未启动 ────────────────────────────


def _docker_run(monkeypatch, stdout="", stderr="", returncode=1):
    def fake_run(command, **kwargs):
        return launch_demo.subprocess.CompletedProcess(command, returncode, stdout, stderr)

    monkeypatch.setattr(launch_demo.subprocess, "run", fake_run)


def test_docker_permission_denied_is_not_reported_as_engine_down(monkeypatch):
    _docker_run(
        monkeypatch,
        stdout="Client: Docker Engine\n",
        stderr="permission denied while trying to connect to the docker API at "
               "npipe:////./pipe/dockerDesktopLinuxEngine",
    )

    state, detail = launch_demo.docker_probe()

    assert state == "denied"
    assert "权限" in detail


def test_docker_unreachable_pipe_is_reported_as_engine_down(monkeypatch):
    _docker_run(
        monkeypatch,
        stderr="Cannot connect to the Docker daemon at npipe:////./pipe/dockerDesktopLinuxEngine. "
               "Is the docker daemon running?",
    )

    state, _ = launch_demo.docker_probe()

    assert state == "down"


def test_docker_ok_only_when_docker_info_succeeds(monkeypatch):
    _docker_run(monkeypatch, stdout="Server Version: 29.8.2\n", returncode=0)
    assert launch_demo.docker_ok() is True

    _docker_run(monkeypatch, stderr="permission denied", returncode=1)
    assert launch_demo.docker_ok() is False


# ── 4. 能力声明：开关关闭要在点击之前说清楚，而不是提交后 503 ─────────


async def _stub_checks(monkeypatch):
    async def ok(*args, **kwargs):
        return {"status": "ok", "error": None}

    for name in ("_check_http", "_check_rabbitmq", "_check_redis", "_check_milvus",
                 "_check_minio", "_check_llm", "_check_probe"):
        monkeypatch.setattr(health, name, ok)
    monkeypatch.setattr(health, "_DEPS_CACHE", {"at": 0.0, "payload": None})


def test_dependencies_declare_terminal_capability_when_disabled(monkeypatch):
    """受控终端关着时必须显式声明，前端才能在勾选前解释原因。"""
    import asyncio
    asyncio.run(_stub_checks(monkeypatch))
    monkeypatch.setattr(health.settings, "TERMCP_ENABLED", False)
    monkeypatch.setattr(health.settings, "PROBE_ENABLED", False)

    data = asyncio.run(health.check_dependencies(current_user=object()))

    assert data["capabilities"]["terminal"]["enabled"] is False
    assert "TERMCP_ENABLED" in data["capabilities"]["terminal"]["reason"]
    assert data["capabilities"]["probe"]["enabled"] is False


def test_dependencies_declare_terminal_capability_when_enabled(monkeypatch):
    import asyncio
    asyncio.run(_stub_checks(monkeypatch))
    monkeypatch.setattr(health.settings, "TERMCP_ENABLED", True)
    monkeypatch.setattr(health.settings, "PROBE_ENABLED", True)

    data = asyncio.run(health.check_dependencies(current_user=object()))

    assert data["capabilities"]["terminal"] == {"enabled": True, "reason": ""}
