"""JVM 应用运行态采集：线程转储（jstack/jcmd），只读。

用途：把"线程死锁/阻塞"这类只能从应用内部看到的事实变成可判定证据。
输出是线程转储原文，交给规则做正则判定（A05 死锁等），不做二次解释。

安全边界：只对显式配置或镜像名含 java/jdk/jre 的运行中容器执行 jstack，
不 attach 到非 Java 进程，不修改应用状态。
"""

from __future__ import annotations

from typing import Any

from src.agent.aiops.collectors.docker import DockerUnavailable, collect_containers, exec_read

JAVA_IMAGE_HINTS = ("java", "jdk", "jre", "openjdk", "tomcat", "spring")


def jvm_containers(names: str = "") -> list[str]:
    """显式配置优先；未配置时按镜像名挑选运行中的 Java 容器（最多 2 个）。"""
    explicit = [item.strip() for item in (names or "").split(",") if item.strip()]
    if explicit:
        return explicit[:3]
    rows, error = collect_containers()
    if error:
        return []
    found = [row["name"] for row in rows
             if row.get("state") == "running"
             and any(hint in str(row.get("image", "")).lower() for hint in JAVA_IMAGE_HINTS)]
    return found[:2]


def _java_pid(container: str) -> str | None:
    script = "jps -q 2>/dev/null | head -n1"
    try:
        pid = exec_read(container, ["sh", "-c", script], timeout=10).strip()
    except DockerUnavailable:
        return None
    return pid if pid.isdigit() else None


def collect_thread_dump(container: str, *, max_lines: int = 400) -> dict[str, Any]:
    """返回 {container, lines, error}；线程转储按行截断，避免证据过大。"""
    pid = _java_pid(container)
    if not pid:
        return {"container": container, "lines": [],
                "error": "未找到 Java 进程（jps 无输出）"}
    script = f"jstack {pid} 2>/dev/null || jcmd {pid} Thread.print 2>/dev/null"
    try:
        text = exec_read(container, ["sh", "-c", script], timeout=20)
    except DockerUnavailable as exc:
        return {"container": container, "lines": [], "error": str(exc)}
    lines = [line.rstrip() for line in text.splitlines() if line.strip()]
    if not lines:
        return {"container": container, "lines": [], "error": "线程转储为空"}
    return {"container": container, "lines": lines[:max_lines], "error": None,
            "truncated": len(lines) > max_lines}


def thread_dump_texts(names: str = "") -> list[tuple[str, str]]:
    """把线程转储包装成证据文本（带容器头），供规则正则使用。"""
    texts: list[tuple[str, str]] = []
    for name in jvm_containers(names):
        payload = collect_thread_dump(name)
        if payload.get("error") or not payload.get("lines"):
            continue
        header = f"=== JVM 线程转储 {name} ==="
        texts.append(("", header + "\n" + "\n".join(payload["lines"])))
    return texts
