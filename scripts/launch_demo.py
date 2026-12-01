#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
一键启动 / 停止 / 查看状态 —— 运维诊断 Agent 演示环境

统一控制台（Windows 双击 start_demo.bat 即可，或命令行）：
    python scripts/launch_demo.py up       # 一键：基础服务 → 等待就绪 → 应用栈（推荐）
    python scripts/launch_demo.py down     # 停止全部：应用栈 → 基础服务
    python scripts/launch_demo.py start    # 只启动应用栈
    python scripts/launch_demo.py stop     # 只停止应用栈
    python scripts/launch_demo.py status --all   # 应用栈 + Docker 基础服务状态
    python scripts/launch_demo.py infra up|stop|status   # 只控制 Docker 基础服务
    python scripts/launch_demo.py start --no-frontend --no-browser   # 只起后端（终端演示用）

两层结构：
    基础服务（Docker）：Redis / RabbitMQ / Milvus（数据层）+ Prometheus / Elasticsearch（可观测性）
    应用栈（本机进程）：MCP 指标 8104、MCP 日志 8103、MCP 知识库 8105、MCP 变更 8106、
                       FastAPI 8200（/api/v1/aiops，SSE）、Vue 5273（演示界面）
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import os
import socket
import subprocess
import sys
import time
import tomllib
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent
PYTHON = ROOT / ".venv" / "Scripts" / "python.exe"
PID_FILE = ROOT / "runtime" / "demo" / "pids.json"
LOG_DIR = ROOT / "logs"

# Docker 基础服务（与 docker/docker-compose*.yml 对齐）
COMPOSE_BASE = ROOT / "docker" / "docker-compose.yml"
COMPOSE_OBS = ROOT / "docker" / "docker-compose.observability.yml"
COMPOSE_PROBE_LOCAL = ROOT / "docker" / "docker-compose.probe-local.yml"
PROBE_GATEWAY_PORT = 18767
# (展示名, 端口)：应用栈 MCP 启动时只探活一次，因此必须先等到这些端口就绪
INFRA_PROBES = (("Milvus", 19530), ("Elasticsearch", 9200), ("Prometheus", 19090))

SERVICES = [
    # (键, 名称, 端口, 启动命令, 健康检查 URL, 是否必需)
    ("monitor", "MCP 指标服务", 8104,
     [str(PYTHON), "mcp_servers/monitor_server.py"],
     "http://127.0.0.1:8104/mcp", True),
    ("cls", "MCP 日志服务", 8103,
     [str(PYTHON), "mcp_servers/cls_server.py"],
     "http://127.0.0.1:8103/mcp", True),
    ("rag", "MCP 知识库服务", 8105,
     [str(PYTHON), "mcp_servers/rag_server.py"],
     "http://127.0.0.1:8105/mcp", False),   # 依赖向量库,起不来不阻断诊断
    ("change", "MCP 变更服务", 8106,
     [str(PYTHON), "mcp_servers/change_server.py"],
     "http://127.0.0.1:8106/mcp", False),   # 2026-10-13 补入: Agent 四大证据源之一(变更),依赖 ES,起不来不阻断诊断
    ("api", "FastAPI 后端", 8200,
     [str(PYTHON), "-m", "uvicorn", "src.main:app", "--host", "127.0.0.1", "--port", "8200"],
     "http://127.0.0.1:8200/docs", True),
    # 端口 0 = 不监听端口的进程型服务（用 PID 判活）。2026-12-01 现场问题：
    # 少了它知识库上传会永久停在「待处理 0%」，因为投递成功但没人消费。
    # Windows 上 Celery 默认 prefork 池无法工作，必须 --pool=solo。
    ("worker", "Celery Worker", 0,
     [str(PYTHON), "-m", "celery", "-A", "src.worker.celery_app", "worker",
      "--loglevel=info", "--pool=solo"],
     "", True),
    ("frontend", "Vue 前端", 5273,
     ["npm.cmd", "run", "dev"],
     "http://127.0.0.1:5273/", False),
]

C_OK = "  [OK]  "
C_BAD = "  [!!]  "
C_INFO = "  [..]  "


def port_in_use(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.4)
        return s.connect_ex(("127.0.0.1", port)) == 0


def http_ok(url: str, timeout: float = 2.0) -> bool:
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status < 500
    except Exception:
        return False


def mcp_ready(port: int) -> bool:
    """MCP streamable-http 服务就绪探测：POST initialize 握手（需特定 Accept 头）。

    注意：GET /mcp 会返回 406，不能用普通网页探测方式，否则误判为"未就绪"。
    就绪判定 = TCP 可连 + 服务端开始处理（收到任意 HTTP 响应，含 406）。
    """
    if not port_in_use(port):
        return False
    payload = json.dumps({
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                   "clientInfo": {"name": "launcher", "version": "1.0"}},
    }).encode()
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/mcp", method="POST", data=payload,
        headers={"Content-Type": "application/json",
                 "Accept": "application/json, text/event-stream"},
    )
    try:
        with urllib.request.urlopen(req, timeout=3) as resp:
            return resp.status < 500
    except urllib.error.HTTPError as e:
        return e.code < 500          # 400/406 也说明服务在跑
    except Exception:
        return False


def wait_ready(url: str, seconds: float, is_mcp: bool = False, port: int = 0,
               pid: int = 0) -> bool:
    deadline = time.time() + seconds
    while time.time() < deadline:
        if not port and pid:
            # 不监听端口的进程型服务（如 Celery Worker）：进程活着即可，
            # 真正的消费能力由 /health/queues 的 workers 计数体现。
            if _pid_alive(pid):
                return True
        elif port and is_mcp:
            if mcp_ready(port):
                return True
        elif http_ok(url):
            # 未指定 port/pid 的调用方（如 Probe 网关 /health）直接按 URL 判。
            return True
        time.sleep(1.0)
    return False


def probe_config_path() -> Path:
    default_dir = Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData")) / "RagAIOpsProbe"
    return Path(os.environ.get("RAG_AIOPS_PROBE_CONFIG", default_dir / "config.toml"))


def probe_runtime() -> tuple[dict[str, str], str] | None:
    """Read the installed Probe config and prepare local-only app/gateway env."""
    path = probe_config_path()
    if not path.is_file():
        return None
    with path.open("rb") as handle:
        config = tomllib.load(handle)
    target_id = config.get("target_id")
    gateway_url = config.get("gateway_url")
    token_path = Path(config.get("token_file", Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData"))
                             / "RagAIOpsProbe" / "token"))
    if not isinstance(target_id, str) or not target_id or len(target_id) > 128:
        raise ValueError("Probe target_id 配置无效")
    if not isinstance(gateway_url, str):
        raise ValueError("Probe gateway_url 配置无效")
    gateway = urlparse(gateway_url)
    try:
        is_loopback = ipaddress.ip_address(gateway.hostname or "").is_loopback
    except (ValueError, TypeError):
        is_loopback = False
    if (gateway.scheme != "ws" or not is_loopback or gateway.port != PROBE_GATEWAY_PORT
            or gateway.path != "/probe/ws" or gateway.username or gateway.password or gateway.fragment):
        raise ValueError("演示启动器只允许本机 Probe 网关 ws://127.0.0.1:18767/probe/ws")
    if not token_path.is_absolute():
        token_path = ROOT / token_path
    token = token_path.read_text(encoding="utf-8").strip()
    if not token:
        raise ValueError(f"Probe token 文件为空: {token_path}")
    env = {
        "PROBE_ENABLED": "true",
        "PROBE_TARGET_ID": target_id,
        "PROBE_TOKEN": token,
        "MCP_PROBE_URL": f"http://127.0.0.1:{PROBE_GATEWAY_PORT}/mcp",
    }
    return env, token


def probe_compose(action: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    command = ["docker", "compose", "-f", str(COMPOSE_BASE), "-f", str(COMPOSE_PROBE_LOCAL),
               "--profile", "termcp", action]
    if action == "up":
        command.extend(["--build", "-d"])
    command.append("probe-gateway")
    return subprocess.run(command, cwd=str(ROOT), env=env, capture_output=True,
                          text=True, timeout=300, errors="replace")


def ensure_probe(args) -> dict[str, str] | None:
    """Start local gateway and require the installed Windows Probe to connect."""
    runtime = probe_runtime()
    if runtime is None:
        print(f"{C_INFO} Windows Probe: 未找到配置，保持关闭（{probe_config_path()}）")
        return None
    env_values, token = runtime
    query = subprocess.run(["sc.exe", "query", "RagAIOpsProbe"], capture_output=True,
                           text=True, timeout=10, errors="replace")
    if query.returncode != 0:
        raise RuntimeError("Windows Probe 服务未安装；请先按 docs/windows-probe.md 完成一次性安装")
    compose_env = os.environ.copy()
    compose_env.update(env_values)
    gateway_health = f"http://127.0.0.1:{PROBE_GATEWAY_PORT}/health"
    if http_ok(gateway_health):
        # 网关容器已经在跑就直接复用。原来无条件走 compose up，于是「引擎在、
        # 但当前进程无权访问命名管道」时会误报「Probe 网关启动失败」——现场
        # 2026-12-01 就是这种情形（容器一直在，docker 子进程却被拒）。
        print(f"{C_INFO} Windows Probe: 网关已在运行，复用现有容器")
    else:
        result = probe_compose("up", compose_env)
        if result.returncode != 0:
            output = (result.stderr or result.stdout or "").replace(token, "[redacted]").strip()
            state, detail = docker_probe()
            if state in {"denied", "missing"}:
                raise RuntimeError(
                    f"Probe 网关启动失败：{detail}。可先手动执行 "
                    f"docker compose --profile termcp up -d probe-gateway 后重试")
            raise RuntimeError(f"Probe 网关启动失败: {output[-1200:]}")

    if "RUNNING" in (query.stdout or "").upper():
        subprocess.run(["sc.exe", "stop", "RagAIOpsProbe"], capture_output=True,
                       text=True, timeout=15, errors="replace")
        deadline = time.time() + 30
        while time.time() < deadline:
            state = subprocess.run(["sc.exe", "query", "RagAIOpsProbe"], capture_output=True,
                                   text=True, timeout=10, errors="replace")
            if "STOPPED" in (state.stdout or "").upper():
                break
            time.sleep(1)
        else:
            raise RuntimeError("Windows Probe 服务未能在 30 秒内停止")
    start_result = subprocess.run(["sc.exe", "start", "RagAIOpsProbe"], capture_output=True,
                                  text=True, timeout=30, errors="replace")
    if start_result.returncode != 0 and "ALREADY_RUNNING" not in (start_result.stdout or "").upper():
        detail = (start_result.stderr or start_result.stdout or "").strip()
        raise RuntimeError(f"无法启动 Windows Probe 服务: {detail or 'sc.exe start 失败'}")

    if not wait_ready(f"http://127.0.0.1:{PROBE_GATEWAY_PORT}/health", args.timeout):
        probe_compose("stop", compose_env)
        raise RuntimeError("Probe 网关已启动，但 Windows Probe 未连接；请检查服务配置、令牌和 logs")
    print(f"{C_OK} Windows Probe: 网关与采集服务已连接（目标 {env_values['PROBE_TARGET_ID']}）")
    return env_values


# ══════════════════════════════════════════════════════════════
# Docker 基础服务层（Redis/MQ/Milvus + Prometheus/ES）
# ══════════════════════════════════════════════════════════════

def docker_probe() -> tuple[str, str]:
    """探测 Docker 引擎，区分「未安装/未启动」与「有权限问题」。

    直接判断 `docker info` 的退出码会把「命名管道被拒绝」误报成「引擎未运行」：
    在受限沙箱或低完整性进程里，`docker.exe` 本身能跑，但连不上
    \\\\.\\pipe\\dockerDesktopLinuxEngine，退出码同样是 1。这里按输出差异分类，
    只有确实没有引擎时才说没启动。
    """
    try:
        out = subprocess.run(["docker", "info"], capture_output=True, text=True,
                             timeout=20, errors="replace")
    except FileNotFoundError:
        return "missing", "找不到 docker 命令"
    except subprocess.TimeoutExpired:
        return "down", "docker info 超时"
    except Exception as exc:  # noqa: BLE001 - 探测失败原因要原样带给用户
        return "down", f"{type(exc).__name__}: {exc}"
    if out.returncode == 0:
        return "ok", ""
    text = f"{out.stderr or ''}\n{out.stdout or ''}".lower()
    if "permission denied" in text or "access is denied" in text:
        return "denied", "当前进程没有访问 Docker 命名管道的权限"
    if "cannot connect" in text or "is the docker daemon running" in text or "pipe" in text:
        return "down", "Docker 引擎没有响应"
    return "down", (out.stderr or out.stdout or "").strip().splitlines()[:1] or ["docker info 失败"]


def docker_ok() -> bool:
    """Docker 引擎是否可用（只探测，不代启 Docker Desktop）。"""
    return docker_probe()[0] == "ok"


def _report_docker(state: str, detail: str) -> None:
    """把探测结果翻译成可操作提示，避免「引擎未运行」这种错误归因。"""
    if state == "denied":
        print(f"{C_BAD} 检测到 Docker 引擎，但当前进程无权访问它的命名管道（{detail}）。")
        print("        这是权限问题，不是引擎没启动：请在 Docker Desktop 里确认当前账户在")
        print("        docker-users 组，或用与 Docker Desktop 相同权限级别的终端重试。")
    elif state == "missing":
        print(f"{C_BAD} 未找到 docker 命令（{detail}）。")
        print("        请安装 Docker Desktop，或选 [2] 只启动应用层。")
    else:
        print(f"{C_BAD} Docker 引擎未运行（{detail}）。")
        print("        请先启动 Docker Desktop（开始菜单搜索 Docker Desktop），")
        print("        等鲸鱼图标稳定后重试；或选 [2] 只启动应用层（知识库/变更源会标注缺席）。")


def _compose(path: Path, args: list[str]) -> int:
    """执行 docker compose；失败时打印 stderr 尾部帮助定位。"""
    cmd = ["docker", "compose", "-f", str(path), *args]
    try:
        out = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True,
                             timeout=300, errors="replace")
    except Exception as e:
        print(f"{C_BAD} docker compose 执行失败: {e}")
        return 1
    if out.returncode != 0:
        tail = (out.stderr or out.stdout or "").strip().splitlines()[-6:]
        for line in tail:
            print(f"        {line}")
    return out.returncode


def wait_infra(seconds: int = 150) -> list[str]:
    """等待基础服务端口就绪；返回未就绪的服务名列表（空=全部就绪）。"""
    pending = [name for name, port in INFRA_PROBES if not port_in_use(port)]
    if not pending:
        print(f"{C_OK} 基础服务已就绪（Milvus / Elasticsearch / Prometheus）")
        return []
    print(f"{C_INFO} 等待基础服务就绪: {', '.join(pending)}（最多 {seconds}s）")
    deadline = time.time() + seconds
    while time.time() < deadline:
        time.sleep(2.0)
        pending = [name for name, port in INFRA_PROBES if not port_in_use(port)]
        if not pending:
            print(f"\r{C_OK} 基础服务已就绪（Milvus / Elasticsearch / Prometheus）" + " " * 20)
            return []
        print(f"\r{C_INFO} 仍在等待: {', '.join(pending)} ..." + " " * 20, end="", flush=True)
    print()
    return pending


def infra_up(wait: bool = True, timeout: int = 150) -> bool:
    """启动 Docker 两套栈；wait=True 时等到端口就绪。返回是否全部就绪。"""
    state, detail = docker_probe()
    if state != "ok":
        _report_docker(state, detail)
        return False
    print(f"{C_INFO} 启动基础栈: Redis / RabbitMQ / Milvus ...")
    rc1 = _compose(COMPOSE_BASE, ["up", "-d", "redis", "rabbitmq", "milvus-standalone"])
    print(f"{C_INFO} 启动可观测性栈: Prometheus / Elasticsearch ...")
    rc2 = _compose(COMPOSE_OBS, ["up", "-d"])
    if rc1 != 0 or rc2 != 0:
        print(f"{C_BAD} 基础服务启动命令返回失败（见上方 docker 输出）")
        return False
    if not wait:
        print(f"{C_INFO} 已跳过就绪等待（--no-wait）")
        return True
    missing = wait_infra(timeout)
    if missing:
        print(f"{C_BAD} 基础服务未全部就绪: {', '.join(missing)}")
        print("        应用层仍可启动，但知识库/变更源可能标注缺席；稍后可再跑 status --all 复核。")
        return False
    return True


def infra_down() -> int:
    """停止两套 Docker 栈（stop，不删卷）。"""
    if not docker_ok():
        print(f"{C_INFO} Docker 引擎未运行，无需停止基础服务")
        return 0
    rc1 = _compose(COMPOSE_BASE, ["stop"])
    rc2 = _compose(COMPOSE_OBS, ["stop"])
    if rc1 == 0 and rc2 == 0:
        print(f"{C_OK} 基础服务已停止（数据保留在卷里）")
        return 0
    print(f"{C_BAD} 基础服务停止时出现错误（见上方 docker 输出）")
    return 1


def infra_status() -> int:
    """只读：基础服务端口探测 + compose ps 摘要。"""
    print("  —— Docker 基础服务 ——")
    state, detail = docker_probe()
    if state != "ok":
        _report_docker(state, detail)
        return 1
    for name, port in INFRA_PROBES:
        mark = C_OK if port_in_use(port) else C_BAD
        state = "端口已监听" if port_in_use(port) else "未就绪"
        print(f"{mark} {name}: {state}（127.0.0.1:{port}）")
    for path, label, services in (
        (COMPOSE_BASE, "基础栈", ["redis", "rabbitmq", "milvus-standalone"]),
        (COMPOSE_OBS, "可观测性栈", ["prometheus", "node-exporter", "elasticsearch"]),
    ):
        try:
            # 两个 compose 文件共用项目名，ps 必须限定服务名，避免互相串台
            out = subprocess.run(
                ["docker", "compose", "-f", str(path), "ps", *services, "--format",
                 "{{.Name}} {{.State}}"],
                cwd=str(ROOT), capture_output=True, text=True, timeout=30, errors="replace",
            )
            rows = [r for r in (out.stdout or "").splitlines() if r.strip()]
            if rows:
                print(f"  {label}:")
                for row in rows:
                    print(f"    {row}")
            else:
                print(f"  {label}: 无容器运行")
        except Exception as e:
            print(f"{C_BAD} {label} 状态查询失败: {e}")
    return 0



def load_pids() -> dict:
    if PID_FILE.exists():
        try:
            return json.loads(PID_FILE.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def save_pids(data: dict) -> None:
    PID_FILE.parent.mkdir(parents=True, exist_ok=True)
    PID_FILE.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def preflight() -> bool:
    ok = True
    if not PYTHON.exists():
        print(f"{C_BAD} 缺虚拟环境: {PYTHON}")
        print("        请先建 .venv（见 README 安装步骤）")
        ok = False
    if not (ROOT / ".env").exists():
        print(f"{C_BAD} 缺 .env 文件（需要 DASHSCOPE_API_KEY / SECRET_KEY）")
        ok = False
    if not (ROOT / "frontend" / "node_modules").exists():
        print(f"{C_INFO} 前端依赖未装（frontend/node_modules 缺失）—— 将跳过前端")
    return ok


def start(args) -> int:
    print("=" * 60)
    print("  运维诊断 Agent · 演示环境 一键启动")
    print("=" * 60)
    if not preflight():
        return 1

    LOG_DIR.mkdir(exist_ok=True)
    existing = load_pids()
    # "已运行"必须同时满足：记录的端口仍被监听 + PID 存活。
    # 只信 PID 会被操作系统复用，导致上次的过期记录误拦本次启动。
    running = {
        k: v for k, v in existing.items()
        if v.get("port") and port_in_use(v["port"]) and v.get("pid") and _pid_alive(v["pid"])
    }
    if running:
        print(f"{C_INFO} 检测到已运行的服务: {', '.join(running)}")
        print("        如需重启，请先执行:  python scripts/launch_demo.py stop")
        return 1
    if existing:
        print(f"{C_INFO} 清理过期 PID 记录（上次未正常退出或 PID 已被复用）")
        save_pids({})

    try:
        probe_env = ensure_probe(args)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"{C_BAD} Windows Probe 启动失败: {exc}")
        return 1

    pids: dict = {}
    failures: list[str] = []
    optional_down: list[str] = []

    for key, name, port, cmd, url, required in SERVICES:
        if key == "frontend":
            if args.no_frontend:
                print(f"{C_INFO} {name}: 已跳过（--no-frontend）")
                continue
            if not (ROOT / "frontend" / "node_modules").exists():
                print(f"{C_INFO} {name}: 已跳过（依赖未装）")
                continue

        if port and port_in_use(port):
            print(f"{C_BAD} {name}: 端口 {port} 已被占用（可能上次没关干净）")
            print(f"        可执行: python scripts/launch_demo.py stop")
            failures.append(name)
            continue
        if not port and key in (pids or {}) and _pid_alive(pids[key].get("pid", 0)):
            print(f"{C_INFO} {name}: 已在运行（PID {pids[key]['pid']}）")
            continue

        print(f"{C_INFO} {name}: 启动中 ...", end="", flush=True)
        cwd = ROOT / "frontend" if key == "frontend" else ROOT
        log = open(LOG_DIR / f"demo_{key}.log", "ab")
        try:
            # DETACHED_PROCESS + NEW_PROCESS_GROUP + NO_WINDOW：
            # 服务完全脱离本控制台，关掉启动窗口 / 启动器退出后服务继续跑。
            service_env = None
            if key == "api" and probe_env:
                service_env = os.environ.copy()
                service_env.update(probe_env)
            proc = subprocess.Popen(
                cmd, cwd=str(cwd), stdout=log, stderr=subprocess.STDOUT,
                env=service_env,
                creationflags=0x00000008 | 0x00000200 | 0x08000000,
            )
        except Exception as e:
            print(f"\r{C_BAD} {name}: 启动失败 {e}")
            failures.append(name)
            continue

        # 等待就绪（四个 MCP 服务都用协议握手探测，其余用 HTTP；无端口的进程型服务按 PID）
        is_mcp = key in ("monitor", "cls", "rag", "change")
        ready = wait_ready(url, args.timeout if required else min(args.timeout, 25),
                           is_mcp=is_mcp, port=port, pid=proc.pid)
        if ready:
            print(f"\r{C_OK} {name}: 已就绪  ({url.replace('/docs','').replace('/mcp','')})")
            pids[key] = {"pid": proc.pid, "port": port, "name": name}
        else:
            alive = _pid_alive(proc.pid)
            status = "进程在但未就绪" if alive else "进程已退出"
            print(f"\r{C_BAD} {name}: {status}（日志: logs/demo_{key}.log）")
            if required:
                failures.append(name)
            else:
                optional_down.append(name)
            if alive:
                pids[key] = {"pid": proc.pid, "port": port, "name": name}

    save_pids(pids)

    print("-" * 60)
    if failures:
        print(f"{C_BAD} 有 {len(failures)} 个必需服务未起来: {', '.join(failures)}")
        print("        请查看 logs/demo_*.log 定位原因；可先 stop 再 start 重试")
    elif optional_down:
        print(f"{C_OK} 必需服务已就绪（可选证据源未就绪: {', '.join(optional_down)}，"
              f"诊断可跑，报告中会标注缺席）")
    else:
        print(f"{C_OK} 全部就绪！")

    if pids.get("api"):
        print()
        print("  演示入口")
        if pids.get("frontend"):
            print("    ① 打开界面   http://127.0.0.1:5273   →  「AIOps 诊断」页")
        print("    ② 接口文档   http://127.0.0.1:8200/docs")
        print("    ③ 诊断端点   POST http://127.0.0.1:8200/api/v1/aiops  (SSE 流式)")
        print()
        print("  停止服务:  python scripts/launch_demo.py stop")

    if pids.get("frontend") and not args.no_browser:
        url = "http://127.0.0.1:5273"
        print(f"\n  正在打开浏览器: {url}")
        try:
            os.startfile(url)  # Windows
        except Exception:
            pass

    return 0 if not failures else 1


def _pid_alive(pid: int) -> bool:
    try:
        out = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
            capture_output=True, text=True, timeout=5,
            errors="replace",
        )
        return str(pid) in (out.stdout or "")
    except Exception:
        return False


def _listener_pid(port: int) -> int | None:
    """找到监听指定端口的进程 PID（Windows netstat + tasklist 解析）。"""
    try:
        out = subprocess.run(["netstat", "-ano"], capture_output=True, text=True,
                             timeout=8, errors="replace")
        for line in (out.stdout or "").splitlines():
            parts = line.split()
            if len(parts) >= 5 and parts[1].endswith(f":{port}") and parts[3].upper() == "LISTENING":
                return int(parts[4])
    except Exception:
        pass
    return None


def _kill_port(port: int) -> bool:
    """按端口终止监听进程（含子进程树）。返回端口是否真的释放了。

    2026-12-01 现场问题：旧实现只要找到 PID 就返回 True，taskkill 失败
    （权限不足、进程已被别的会话托管）也照样打印「已停止」，于是 stop
    之后 start 仍报「端口已被占用」。终止结果必须用端口是否释放来验证。
    """
    pid = _listener_pid(port)
    if pid is None:
        return not port_in_use(port)
    out = subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                         capture_output=True, text=True, errors="replace")
    deadline = time.time() + 5.0
    while time.time() < deadline:
        if not port_in_use(port):
            return True
        time.sleep(0.2)
    detail = (out.stderr or out.stdout or "").strip()
    if detail:
        print(f"{C_INFO} 端口 {port} 未能释放: {detail[-300:]}")
    return False


def stop(_args) -> int:
    print("=" * 60)
    print("  停止演示环境")
    print("=" * 60)
    stopped = 0
    # 以端口为准（进程树里的孙进程也能清干净），PID 记录作兜底
    for key, name, port, cmd, url, required in SERVICES:
        if port and port_in_use(port):
            if _kill_port(port):
                print(f"{C_OK} {name}: 已停止（端口 {port}）")
                stopped += 1
            else:
                print(f"{C_BAD} {name}: 端口 {port} 仍被占用，未能停止")
        elif not port:
            continue
        else:
            print(f"{C_INFO} {name}: 未在运行")
    # 兜底：PID 记录里还有存活的（非端口监听类）
    for key, info in load_pids().items():
        pid = info.get("pid")
        if pid and _pid_alive(pid):
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                           capture_output=True, text=True, errors="replace")
            print(f"{C_OK} {info.get('name', key)} (PID {pid}) 已停止")
            stopped += 1
    if docker_ok():
        try:
            result = probe_compose("stop")
            if result.returncode == 0:
                print(f"{C_OK} Windows Probe 网关: 已停止（Windows Probe 服务保持安装状态）")
            elif "No such service" not in (result.stderr or ""):
                detail = (result.stderr or result.stdout or "").strip()
                print(f"{C_INFO} Windows Probe 网关未运行{': ' + detail[-500:] if detail else ''}")
        except (OSError, subprocess.SubprocessError) as exc:
            print(f"{C_INFO} Windows Probe 网关状态未改变: {exc}")
    if PID_FILE.exists():
        PID_FILE.unlink()
    print("-" * 60)
    print(f"{C_OK} 已停止 {stopped} 个服务" if stopped else f"{C_INFO} 没有需要停止的服务")
    return 0


def status(args=None) -> int:
    print("=" * 60)
    print("  演示环境状态")
    print("=" * 60)
    pids = load_pids()
    n_run = 0
    for key, name, port, cmd, url, required in SERVICES:
        if port:
            if port_in_use(port):
                pid = _listener_pid(port)
                print(f"{C_OK} {name}: 运行中（端口 {port}，PID {pid}）")
                n_run += 1
            else:
                print(f"{C_BAD} {name}: 未运行")
            continue
        # 不监听端口的进程型服务：只能按 PID 判活
        pid = (pids.get(key) or {}).get("pid") or 0
        if pid and _pid_alive(pid):
            print(f"{C_OK} {name}: 运行中（PID {pid}）")
            n_run += 1
        else:
            print(f"{C_BAD} {name}: 未运行（上传文档会停在待处理）")
    if probe_config_path().is_file():
        if http_ok(f"http://127.0.0.1:{PROBE_GATEWAY_PORT}/health"):
            print(f"{C_OK} Windows Probe: 网关和采集服务在线（端口 {PROBE_GATEWAY_PORT}）")
        else:
            print(f"{C_BAD} Windows Probe: 未连接（端口 {PROBE_GATEWAY_PORT}）")
    else:
        print(f"{C_INFO} Windows Probe: 未配置（{probe_config_path()}）")
    print("-" * 60)
    if n_run:
        print(f"  共 {n_run} 个服务在运行")
        if port_in_use(5273):
            print("  界面入口: http://127.0.0.1:5273")
        if port_in_use(8200):
            print("  接口文档: http://127.0.0.1:8200/docs")
    if getattr(args, "all", False):
        print()
        infra_status()
        print("-" * 60)
    print("  启动: python scripts/launch_demo.py up      （基础服务 + 应用栈）")
    print("  启动: python scripts/launch_demo.py start   （只应用栈）")
    print("  停止: python scripts/launch_demo.py down    （全部）")
    return 0


def up(args) -> int:
    """一键启动：基础服务 → 等待就绪 → 应用栈。"""
    print("=" * 60)
    print("  运维诊断 Agent · 统一启动（基础服务 → 应用栈）")
    print("=" * 60)
    infra_ready = infra_up(wait=not args.no_wait, timeout=args.infra_timeout)
    print("-" * 60)
    if not infra_ready:
        print(f"{C_INFO} 基础服务未全部就绪，继续启动应用层（相关证据源会标注缺席）")
    if port_in_use(8200):
        print(f"{C_OK} 应用层已在运行（API 8200 占用），跳过启动")
        if probe_config_path().is_file() and not http_ok(f"http://127.0.0.1:{PROBE_GATEWAY_PORT}/health"):
            print(f"{C_INFO} Probe 配置已存在；执行 stop 后重新 up，才能让后端加载 Probe 设置")
        if port_in_use(5273):
            print("  界面入口: http://127.0.0.1:5273")
        return 0
    ns = argparse.Namespace(no_frontend=args.no_frontend, no_browser=args.no_browser,
                            timeout=args.timeout)
    return start(ns)


def down(_args=None) -> int:
    """停止全部：应用栈 → 基础服务（反序，数据保留）。"""
    print("=" * 60)
    print("  停止全部（应用栈 → 基础服务）")
    print("=" * 60)
    rc_app = stop(None)
    print("-" * 60)
    rc_infra = infra_down()
    return rc_app or rc_infra


def infra_cmd(args) -> int:
    if args.action == "stop":
        return infra_down()
    if args.action == "status":
        return infra_status()
    return 0 if infra_up(wait=not args.no_wait, timeout=args.infra_timeout) else 1



def main() -> int:
    ap = argparse.ArgumentParser(description="演示环境一键启停（基础服务 + 应用栈）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_up = sub.add_parser("up", help="一键启动：基础服务→等待就绪→应用栈")
    p_up.add_argument("--no-frontend", action="store_true", help="不起前端（终端演示用）")
    p_up.add_argument("--no-browser", action="store_true", help="不自动开浏览器")
    p_up.add_argument("--timeout", type=int, default=90, help="每个应用服务的就绪等待秒数")
    p_up.add_argument("--infra-timeout", type=int, default=150, help="基础服务就绪等待秒数")
    p_up.add_argument("--no-wait", action="store_true", help="不等待基础服务就绪，直接起应用栈")

    sub.add_parser("down", help="停止全部：应用栈→基础服务")

    p_start = sub.add_parser("start", help="只启动应用栈")
    p_start.add_argument("--no-frontend", action="store_true", help="只启动后端（终端演示用）")
    p_start.add_argument("--no-browser", action="store_true", help="启动后不自动开浏览器")
    p_start.add_argument("--timeout", type=int, default=90, help="每个服务的就绪等待秒数")

    sub.add_parser("stop", help="只停止应用栈")

    p_status = sub.add_parser("status", help="查看运行状态")
    p_status.add_argument("--all", action="store_true", help="同时显示 Docker 基础服务状态")

    p_infra = sub.add_parser("infra", help="只控制 Docker 基础服务")
    p_infra.add_argument("action", choices=["up", "stop", "status"], nargs="?", default="up")
    p_infra.add_argument("--no-wait", action="store_true", help="不等待就绪")
    p_infra.add_argument("--infra-timeout", type=int, default=150, help="就绪等待秒数")

    args = ap.parse_args()
    # 统一用系统 python 运行本脚本没问题（只需标准库）；子进程用 .venv 的 python
    if args.cmd == "start":
        return start(args)
    if args.cmd == "stop":
        return stop(args)
    if args.cmd == "up":
        return up(args)
    if args.cmd == "down":
        return down(args)
    if args.cmd == "infra":
        return infra_cmd(args)
    return status(args)


if __name__ == "__main__":
    sys.exit(main())
