"""容器运行时采集（Docker CLI，本地只读）。

为什么走 CLI 而不是 Docker SDK：本项目诊断链路本身就可能跑在容器里，
CLI 在宿主与开发机上都能直接用，且不需要新增 Python 依赖。

只做只读操作（ps/inspect/logs/events），不启动、停止或删除任何容器。
输出统一经过 redact，避免日志里的凭据进入报告。
"""

from __future__ import annotations

import json
import shutil
import subprocess
from typing import Any, Iterable

from src.probe.protocol import redact

DOCKER_TIMEOUT = 20


class DockerUnavailable(RuntimeError):
    """docker CLI 不存在或守护进程不可达。"""


def _run(args: Iterable[str], timeout: int = DOCKER_TIMEOUT) -> str:
    if shutil.which("docker") is None:
        raise DockerUnavailable("未找到 docker 命令")
    try:
        completed = subprocess.run(
            ["docker", *args], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout, check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise DockerUnavailable(f"docker 调用失败: {exc}") from exc
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip()[:300]
        raise DockerUnavailable(f"docker {' '.join(args)} 返回 {completed.returncode}: {detail}")
    return completed.stdout


def available() -> bool:
    try:
        return bool(_run(["version", "--format", "{{.Server.Version}}"], timeout=8).strip())
    except DockerUnavailable:
        return False


def exec_read(container: str, args: list[str], timeout: int = 10) -> str:
    """在容器内执行只读命令（如 redis-cli INFO），用于中间件内部指标采集。"""
    return _run(["exec", container, *args], timeout=timeout)


def _health(state: dict) -> str | None:
    health = state.get("Health")
    if isinstance(health, dict):
        status = health.get("Status")
        return str(status) if status else None
    return None


def collect_containers(*, include_stopped: bool = True) -> tuple[list[dict], str | None]:
    """返回 (容器摘要, 错误说明)。字段名与规则包 k.* 字段对齐。"""
    flag = "-aq" if include_stopped else "-q"
    try:
        ids = _run(["ps", flag]).split()
        if not ids:
            return [], None
        raw = _run(["inspect", *ids], timeout=40)
    except DockerUnavailable as exc:
        return [], str(exc)
    try:
        items = json.loads(raw)
    except ValueError as exc:
        return [], f"docker inspect 输出不是合法 JSON: {exc}"
    rows: list[dict] = []
    for item in items if isinstance(items, list) else []:
        state = item.get("State") or {}
        name = str(item.get("Name") or "").lstrip("/")
        rows.append({
            "name": name,
            "image": str((item.get("Config") or {}).get("Image") or ""),
            "state": state.get("Status"),
            "exit_code": state.get("ExitCode"),
            "oom_killed": bool(state.get("OOMKilled")),
            # RestartCount 在 inspect 顶层，不在 State 内
            "restart_count": item.get("RestartCount"),
            "health": _health(state),
            "started_at": state.get("StartedAt"),
            "finished_at": state.get("FinishedAt"),
        })
    return rows, None


def collect_logs(container: str, tail: int = 200) -> dict[str, Any]:
    """只读容器日志；失败如实返回 error，不伪造内容。"""
    try:
        text = _run(["logs", "--tail", str(max(1, min(int(tail), 2000))), container])
    except DockerUnavailable as exc:
        return {"container": container, "error": str(exc), "lines": []}
    redacted = str(redact(text))
    lines = [line for line in redacted.splitlines() if line.strip()][-2000:]
    return {"container": container, "lines": lines, "truncated": len(lines) >= 2000}


def collect_events(since_minutes: int = 30, limit: int = 200) -> dict[str, Any]:
    """最近容器事件（start/die/oom/kill/restart），供事件类规则使用。"""
    since = f"{max(1, min(int(since_minutes), 24 * 60))}m"
    try:
        raw = _run(["events", "--since", since, "--until", "0s",
                    "--format", "{{json .}}"], timeout=15)
    except DockerUnavailable as exc:
        return {"error": str(exc), "events": []}
    events: list[dict] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        events.append({
            "time": item.get("time"),
            "type": item.get("Type"),
            "action": item.get("Action") or item.get("status"),
            "actor": (item.get("Actor") or {}).get("Attributes", {}).get("name"),
        })
        if len(events) >= limit:
            break
    return {"events": events, "count": len(events)}
