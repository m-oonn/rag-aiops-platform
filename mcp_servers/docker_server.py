"""容器运行时证据 MCP 服务（只读）。

工具：
  - docker_containers：容器状态摘要（状态/退出码/OOMKilled/重启次数/健康）
  - docker_container_logs：容器日志尾部（已脱敏）
  - docker_events：最近事件（start/die/oom/kill/restart）

只读：不启动、停止、删除任何容器。docker CLI 不可达时如实返回 unavailable，
不编造容器状态。

独立运行：python mcp_servers/docker_server.py（默认 127.0.0.1:8108）
"""

import logging
import os
import sys
from pathlib import Path
from typing import Any, Dict

from fastmcp import FastMCP

_project_root = str(Path(__file__).resolve().parent.parent)
if _project_root not in sys.path:
    sys.path.insert(0, _project_root)

from src.agent.aiops.collectors.docker import (
    DockerUnavailable,
    collect_containers,
    collect_events,
    collect_logs,
)

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
logger = logging.getLogger("Docker_MCP_Server")

mcp = FastMCP("DockerEvidence")


@mcp.tool()
def docker_containers(include_stopped: bool = True) -> Dict[str, Any]:
    """列出本机容器状态，供容器层故障判定（OOMKilled、崩溃重启、退出码）。

    Args:
        include_stopped: 是否包含已停止容器（可选，默认 True；False 只看运行中）

    Returns:
        data_source("docker" / "unavailable")、containers 列表与 count；
        docker 不可达时 error 给出原因，不返回编造状态。
    """
    rows, error = collect_containers(include_stopped=include_stopped)
    if error:
        return {"data_source": "unavailable", "error": error, "containers": [], "count": 0}
    return {"data_source": "docker", "containers": rows, "count": len(rows)}


@mcp.tool()
def docker_container_logs(container: str, tail: int = 200) -> Dict[str, Any]:
    """读取指定容器的日志尾部（已脱敏），用于进程退出、异常堆栈类判定。

    Args:
        container: 容器名或 ID（必填）
        tail: 末尾行数（可选，默认 200，上限 2000）
    """
    return collect_logs(container, tail=tail)


@mcp.tool()
def docker_events(since_minutes: int = 30) -> Dict[str, Any]:
    """查询最近的容器事件（start/die/oom/kill/restart），用于重启与 OOM 时间线。

    Args:
        since_minutes: 回看分钟数（可选，默认 30，上限 1440）
    """
    return collect_events(since_minutes=since_minutes)


if __name__ == "__main__":
    mcp.run(transport="streamable-http",
            host=os.environ.get("MCP_HOST", "127.0.0.1"), port=8108, path="/mcp")
