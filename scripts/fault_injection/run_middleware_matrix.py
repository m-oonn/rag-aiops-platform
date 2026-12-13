"""本地中间件故障矩阵（可复跑）：MySQL 只读/行锁等待、Redis 内存打满/停机。

只起一次性容器（MySQL、Redis），只读采集器读真实状态，结束后删除容器。
结果输出 JSON，并打印逐例 PASS/FAIL。

示例：
  python scripts/fault_injection/run_middleware_matrix.py
  python scripts/fault_injection/run_middleware_matrix.py --keep-containers
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

MYSQL = "aiops-fi-mysql"
REDIS = "aiops-fi-redis"
MYSQL_IMAGE = "public.ecr.aws/docker/library/mysql:8.0"
REDIS_IMAGE = "redis:7-alpine"
PASSWORD = "fi-testpass"


def _run(args, *, check=True, timeout=180, stdin=None):
    completed = subprocess.run(args, capture_output=True, text=True, timeout=timeout,
                               input=stdin)
    if check and completed.returncode != 0:
        raise RuntimeError(f"{' '.join(args[:3])} 失败: {(completed.stderr or completed.stdout)[:300]}")
    return completed


def _mysql(container: str, sql: str, timeout: int = 60):
    script = f'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysql -uroot -N -B -e "{sql}"'
    return _run(["docker", "exec", container, "sh", "-c", script], check=False, timeout=timeout)


def _mysql_bg(container: str, sql: str):
    script = f'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysql -uroot -N -B -e "{sql}"'
    return subprocess.Popen(["docker", "exec", container, "sh", "-c", script],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _wait_mysql(timeout: int = 120) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        result = _mysql(MYSQL, "SELECT 1")
        if "1" in (result.stdout or ""):
            return
        time.sleep(3)
    raise RuntimeError("MySQL 未在超时内就绪")


def _start_containers():
    _run(["docker", "rm", "-f", MYSQL, REDIS], check=False)
    _run(["docker", "run", "-d", "--name", MYSQL, "-e", f"MYSQL_ROOT_PASSWORD={PASSWORD}",
          MYSQL_IMAGE])
    _run(["docker", "run", "-d", "--name", REDIS, REDIS_IMAGE, "redis-server",
          "--maxmemory", "2mb", "--maxmemory-policy", "allkeys-lru"])
    _wait_mysql()
    _wait_redis()


def _wait_redis(timeout: int = 60) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        ping = _run(["docker", "exec", REDIS, "redis-cli", "ping"], check=False)
        if "PONG" in (ping.stdout or ""):
            return
        time.sleep(2)
    raise RuntimeError("Redis 未在超时内就绪")


def _restart_mysql(extra: list[str]) -> None:
    _run(["docker", "rm", "-f", MYSQL], check=False)
    _run(["docker", "run", "-d", "--name", MYSQL, "-e", f"MYSQL_ROOT_PASSWORD={PASSWORD}",
          MYSQL_IMAGE, *extra])
    _wait_mysql()


def _restart_redis(extra: list[str]) -> None:
    _run(["docker", "rm", "-f", REDIS], check=False)
    _run(["docker", "run", "-d", "--name", REDIS, REDIS_IMAGE, "redis-server", *extra])
    _wait_redis()


def _judge(values, expected_rules):
    from src.agent.aiops.fault_rules import build_snapshot, diagnose, load_packs

    snapshot = build_snapshot(metrics=values)
    ids = {finding.fault_type_id for finding in diagnose(snapshot, load_packs()).findings}
    return ids, {rule: rule in ids for rule in expected_rules}


def case_mysql_read_only() -> dict:
    from src.agent.aiops.collectors.mysql import collect_mysql

    _mysql(MYSQL, "SET GLOBAL read_only=ON")
    try:
        values, notes = collect_mysql(MYSQL)
    finally:
        _mysql(MYSQL, "SET GLOBAL read_only=OFF")
    ids, results = _judge(values, ["M08"])
    return {"case": "MySQL 只读", "values": values, "notes": notes,
            "hit_ids": sorted(ids), "results": results,
            "passed": values.get("x.db.read_only") is True and results["M08"]}


def case_mysql_lock_wait() -> dict:
    from src.agent.aiops.collectors.mysql import collect_mysql

    _mysql(MYSQL, "CREATE DATABASE IF NOT EXISTS fi")
    _mysql(MYSQL, "CREATE TABLE IF NOT EXISTS fi.t (id INT PRIMARY KEY, v INT); "
                  "INSERT IGNORE INTO fi.t VALUES (1, 0)")
    holder = _mysql_bg(MYSQL, "BEGIN; UPDATE fi.t SET v=v+1 WHERE id=1; SELECT SLEEP(25); COMMIT;")
    time.sleep(2)
    waiter = _mysql_bg(MYSQL, "SET SESSION innodb_lock_wait_timeout=30; "
                              "UPDATE fi.t SET v=v+2 WHERE id=1;")
    try:
        time.sleep(7)  # 让锁等待超过阈值 5s
        values, notes = collect_mysql(MYSQL)
        ids, results = _judge(values, ["M03"])
        passed = (values.get("x.db.lock_wait_sec") or 0) >= 5 and results["M03"]
        return {"case": "MySQL 行锁等待", "values": values, "notes": notes,
                "hit_ids": sorted(ids), "results": results, "passed": passed}
    finally:
        holder.kill()
        waiter.kill()


def case_redis_memory_pressure() -> dict:
    from src.agent.aiops.collectors.redis import collect_redis

    filler = ("for i in $(seq 1 6000); do "
              "printf 'SET k%d %s\\r\\n' \"$i\" \"$(head -c 1024 /dev/zero | tr '\\0' a)\"; "
              "done | redis-cli --pipe")
    _run(["docker", "exec", REDIS, "sh", "-c", filler], timeout=180)
    info = _run(["docker", "exec", REDIS, "redis-cli", "info", "stats"], check=False).stdout
    evicted = 0
    for line in info.splitlines():
        if line.startswith("evicted_keys:"):
            evicted = int(line.split(":", 1)[1].strip() or 0)
    values, notes = collect_redis(REDIS)
    ratio = values.get("x.cache.memory_used_ratio") or 0
    return {"case": "Redis 内存打满", "values": values, "notes": notes,
            "evicted_total": evicted,
            "passed": ratio >= 0.9 and evicted > 0}


def case_mysql_connection_full() -> dict:
    from src.agent.aiops.collectors.mysql import collect_mysql

    _restart_mysql(["--max-connections=12"])
    sessions = [_mysql_bg(MYSQL, "SELECT SLEEP(45)") for _ in range(11)]
    try:
        time.sleep(4)
        values, notes = collect_mysql(MYSQL)
        ids, results = _judge(values, ["M07"])
        ratio = values.get("x.db.conn_used_ratio") or 0
        return {"case": "MySQL 连接数打满", "values": values, "notes": notes,
                "hit_ids": sorted(ids), "results": results,
                "passed": ratio >= 0.95 and results["M07"]}
    finally:
        for session in sessions:
            session.kill()


def case_mysql_down() -> dict:
    from src.agent.aiops.collectors.mysql import collect_mysql

    _run(["docker", "stop", MYSQL], check=False, timeout=60)
    values, notes = collect_mysql(MYSQL)
    return {"case": "MySQL 停机降级", "values": values, "notes": notes,
            "passed": values == {} and bool(notes)}


def case_redis_maxclients() -> dict:
    from src.agent.aiops.collectors.redis import collect_redis

    _restart_redis(["--maxclients", "20"])
    for _ in range(18):
        _run(["docker", "exec", "-d", REDIS, "redis-cli", "monitor"], check=False)
    try:
        time.sleep(3)
        values, notes = collect_redis(REDIS)
        ratio = values.get("x.cache.conn_used_ratio") or 0
        ids, results = _judge(values, ["M23"])
        return {"case": "Redis 连接数打满", "values": values, "notes": notes,
                "hit_ids": sorted(ids), "results": results,
                "passed": ratio >= 0.95 and results["M23"]}
    finally:
        pass


def case_redis_down() -> dict:
    from src.agent.aiops.collectors.redis import collect_redis

    _run(["docker", "stop", REDIS], check=False, timeout=60)
    values, notes = collect_redis(REDIS)
    return {"case": "Redis 停机降级", "values": values, "notes": notes,
            "passed": values == {} and bool(notes)}


def main() -> int:
    parser = argparse.ArgumentParser(description="本地中间件故障矩阵")
    parser.add_argument("--keep-containers", action="store_true")
    parser.add_argument("--out", default=str(ROOT / "runtime" / "fault_injection"))
    args = parser.parse_args()

    started = time.time()
    payload = {"environment": "docker mysql 8.0 / redis 7-alpine",
               "started_at": datetime.now(timezone.utc).isoformat(), "cases": []}
    try:
        _start_containers()
        for case in (case_mysql_read_only, case_mysql_lock_wait,
                     case_mysql_connection_full, case_mysql_down,
                     case_redis_memory_pressure, case_redis_maxclients,
                     case_redis_down):
            try:
                payload["cases"].append(case())
            except Exception as exc:  # 单例失败不影响其余用例
                payload["cases"].append({"case": case.__name__, "passed": False,
                                         "error": str(exc)[:300]})
    finally:
        if not args.keep_containers:
            _run(["docker", "rm", "-f", MYSQL, REDIS], check=False)
        payload["elapsed_seconds"] = round(time.time() - started, 1)

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"middleware-{datetime.now().strftime('%Y%m%d-%H%M%S')}.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    failed = [case for case in payload["cases"] if not case.get("passed")]
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    print(f"\n结果已写入: {path}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
