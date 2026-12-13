"""数据库（MySQL）证据采集：在容器内执行只读 SQL。

为什么走容器内客户端：项目当前没有 MySQL 驱动依赖，而诊断环境里的数据库
几乎都在容器中；用容器自带的 mysql 客户端既能取到服务端真实状态，又不需要
新增依赖。凭据从容器自身的 MYSQL_ROOT_PASSWORD 环境变量展开，不出现在宿主
命令行参数里。

只读语句：SHOW / SELECT information_schema、performance_schema，不写不删。
"""

from __future__ import annotations

import time
from typing import Any

from src.agent.aiops.collectors.docker import DockerUnavailable, collect_containers, exec_read
from src.settings import settings

_SCALAR_SQL = """
SELECT 'Threads_connected', VARIABLE_VALUE FROM performance_schema.global_status
 WHERE VARIABLE_NAME='Threads_connected'
UNION ALL SELECT 'Slow_queries', VARIABLE_VALUE FROM performance_schema.global_status
 WHERE VARIABLE_NAME='Slow_queries'
UNION ALL SELECT 'Row_lock_waits', VARIABLE_VALUE FROM performance_schema.global_status
 WHERE VARIABLE_NAME='Innodb_row_lock_waits'
UNION ALL SELECT 'Questions', VARIABLE_VALUE FROM performance_schema.global_status
 WHERE VARIABLE_NAME='Questions'
UNION ALL SELECT 'Uptime', VARIABLE_VALUE FROM performance_schema.global_status
 WHERE VARIABLE_NAME='Uptime'
UNION ALL SELECT 'max_connections', @@max_connections
UNION ALL SELECT 'read_only', @@read_only
UNION ALL SELECT 'max_wait_sec', IFNULL(MAX(TIMESTAMPDIFF(SECOND, trx_wait_started, NOW())), 0)
 FROM information_schema.innodb_trx WHERE trx_wait_started IS NOT NULL
UNION ALL SELECT 'max_trx_age_sec', IFNULL(MAX(TIMESTAMPDIFF(SECOND, trx_started, NOW())), 0)
 FROM information_schema.innodb_trx
"""


def _exec_sql(container: str, sql: str) -> str:
    # MYSQL_PWD 在容器内展开，避免密码出现在宿主的进程参数里
    script = ('MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysql -uroot -N -B '
              f'-e "{sql.strip().replace(chr(10), " ")}"')
    return exec_read(container, ["sh", "-c", script], timeout=15)


def _scalars(container: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in _exec_sql(container, _SCALAR_SQL).splitlines():
        name, _, value = line.partition("\t")
        if name and value != "":
            values[name.strip()] = value.strip()
    return values


def _number(values: dict[str, str], key: str) -> float | None:
    try:
        return float(values[key])
    except (KeyError, TypeError, ValueError):
        return None


def _one(container: str, sql: str) -> str | None:
    """单值查询；语句或权限不支持时返回 None，不影响其余字段。"""
    try:
        text = _exec_sql(container, sql).strip()
    except DockerUnavailable:
        return None
    if not text:
        return None
    return text.splitlines()[0].split("\t")[-1].strip()


def _mdl_wait(container: str) -> float | None:
    value = _one(container, "SELECT COUNT(*) FROM performance_schema.metadata_locks "
                           "WHERE LOCK_STATUS='PENDING'")
    try:
        return float(value) if value not in {None, ""} else None
    except ValueError:
        return None


def _blocking_pid(container: str) -> str | None:
    """MySQL 8 优先用 data_lock_waits；5.7 回退 innodb_lock_waits。"""
    value = _one(container, "SELECT IFNULL((SELECT t.PROCESSLIST_ID FROM "
                            "performance_schema.data_lock_waits w JOIN performance_schema.threads t "
                            "ON t.THREAD_ID = w.BLOCKING_THREAD_ID LIMIT 1), '')")
    if not value:
        value = _one(container, "SELECT IFNULL((SELECT trx_mysql_thread_id "
                                "FROM information_schema.innodb_trx WHERE trx_id = "
                                "(SELECT blocking_trx_id FROM information_schema.innodb_lock_waits "
                                "LIMIT 1)), '')")
    return value or None


def _disk_used_ratio(container: str) -> float | None:
    try:
        text = exec_read(container, ["sh", "-c", "df -P /var/lib/mysql | tail -1"], timeout=10)
    except DockerUnavailable:
        return None
    parts = text.split()
    if len(parts) < 5 or not parts[4].endswith("%"):
        return None
    try:
        return float(parts[4].rstrip("%")) / 100.0
    except ValueError:
        return None


def _history_list_len(container: str) -> float | None:
    """undo 历史链长度：优先 INNODB_METRICS（只认已启用计数器），回退 InnoDB 状态文本。

    0 是有效读数（purge 已追平），不能当成"没采到"；计数器被关闭时 COUNT 同样是 0，
    因此查询里限定 STATUS='enabled'，避免把未启用误报成 0。
    """
    value = _one(container, "SELECT COUNT FROM information_schema.INNODB_METRICS "
                           "WHERE NAME='trx_rseg_history_len' AND STATUS='enabled'")
    if value not in {None, ""}:
        try:
            return float(value)
        except ValueError:
            pass
    try:
        text = exec_read(container, ["sh", "-c",
            'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysql -uroot -e "SHOW ENGINE INNODB STATUS" '
            '2>/dev/null'], timeout=15)
    except DockerUnavailable:
        return None
    # mysql -e 把整段状态压成一行、换行输出成字面 \n，先还原再逐行找
    for line in text.replace("\\n", "\n").splitlines():
        if "History list length" in line:
            try:
                return float(line.split()[-1])
            except ValueError:
                return None
    return None


def _digests(container: str) -> dict[str, dict[str, Any]]:
    """按 SQL digest 取语句级累计统计，用于算窗口平均耗时与同 digest 劣化比。

    只读 performance_schema；MariaDB 或计数器关闭时该表不可用，直接返回空，
    让字段保持 unknown，不影响其余字段。
    """
    sql = ("SELECT DIGEST, LEFT(REPLACE(REPLACE(DIGEST_TEXT, CHAR(9), ' '), CHAR(10), ' '), 120), "
           "COUNT_STAR, SUM_TIMER_WAIT, SUM_NO_INDEX_USED, SUM_NO_GOOD_INDEX_USED "
           "FROM performance_schema.events_statements_summary_by_digest "
           "WHERE DIGEST IS NOT NULL AND SCHEMA_NAME IS NOT NULL "
           "ORDER BY SUM_TIMER_WAIT DESC LIMIT 20")
    try:
        text = _exec_sql(container, sql)
    except DockerUnavailable:
        return {}
    rows: dict[str, dict[str, Any]] = {}
    for line in text.splitlines():
        parts = line.split("\t")
        if len(parts) < 6:
            continue
        try:
            rows[parts[0]] = {
                "text": parts[1],
                "count": float(parts[2]),
                "time_ps": float(parts[3]),
                "no_index": float(parts[4]) + float(parts[5]),
            }
        except ValueError:
            continue
    return rows


def _digest_deltas(first: dict[str, dict[str, Any]],
                   second: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """两次 digest 快照的增量 → 窗口平均耗时、同 digest 劣化比、无索引扫描标记。

    劣化比取"本窗口均值 / 同一 digest 的历史均值"。MySQL 不暴露执行计划哈希，
    这里把"该窗口确实出现了无索引/无合适索引扫描"当作计划劣化的直接事实；
    窗口内没有新查询时返回空字典（空闲不是 0ms）。
    """
    queries = 0.0
    millis = 0.0
    no_index = False
    worst_ratio = 0.0
    worst_text = ""
    for digest, now in second.items():
        before = first.get(digest)
        if not before:
            continue
        new_queries = now["count"] - before["count"]
        new_time = now["time_ps"] - before["time_ps"]
        if new_queries <= 0 or new_time < 0:
            continue
        queries += new_queries
        millis += new_time / 1e9  # SUM_TIMER_WAIT 单位是皮秒
        if now["no_index"] > before["no_index"]:
            no_index = True
        baseline = before["time_ps"] / before["count"] if before["count"] > 0 else 0.0
        if baseline > 0:
            ratio = (new_time / new_queries) / baseline
            if ratio > worst_ratio:
                worst_ratio = ratio
                worst_text = str(now["text"])
    if queries <= 0:
        return {}
    result: dict[str, Any] = {"plan_changed": no_index, "query_avg_ms": millis / queries}
    if worst_ratio > 0:
        result["same_digest_slowup_ratio"] = worst_ratio
        result["slow_digest"] = worst_text
    return result


def _deletion_audit(container: str, window_minutes: int) -> tuple[int | None, int, list[str]]:
    """近 N 分钟 binlog 里的删除行数与涉及表数（ROW 模式）。

    返回 (删除行数, 涉及表数, 说明)；未开启 binlog 时行数未知。
    row 模式只能逐行看到 `### DELETE FROM`，数不出语句条数，
    因此审计侧记"涉及几张表（文件内去重）"，与行数一起构成本次删除的证据。
    """
    try:
        logs = _exec_sql(container, "SHOW BINARY LOGS")
    except DockerUnavailable:
        return None, 0, ["binlog 列表查询失败，删除审计未采集"]
    names = [line.split("\t")[0].strip() for line in logs.splitlines()
             if line.strip() and not line.lower().startswith("log_name")]
    if not names:
        return None, 0, ["未开启 binlog，删除审计未采集（M13 需要 binlog）"]
    datadir = (_one(container, "SELECT @@datadir") or "/var/lib/mysql/").rstrip("/")
    start = _one(container, "SELECT DATE_FORMAT(NOW() - INTERVAL "
                           f"{max(1, int(window_minutes))} MINUTE, '%Y-%m-%d %H:%i:%s')")
    if not start:
        return None, 0, ["binlog 时间窗口计算失败，删除审计未采集"]

    total_rows = 0
    tables_touched = 0
    awk = ("awk '/^### DELETE FROM/ {rows++; if (!($0 in seen)) "
           "{seen[$0]=1; n++}} END {printf \"%d %d\", rows+0, n+0}'")
    for name in names[-2:]:
        script = ('mysqlbinlog --base64-output=DECODE-ROWS -vv '
                  f'--start-datetime="{start}" "{datadir}/{name}" 2>/dev/null | ' + awk)
        try:
            text = exec_read(container, ["sh", "-c", script], timeout=20).strip()
        except DockerUnavailable as exc:
            return None, 0, [f"binlog 解析失败({name}): {exc}"]
        parts = text.split()
        if len(parts) < 2:
            continue
        try:
            total_rows += int(parts[0])
            tables_touched += int(parts[1])
        except ValueError:
            continue
    return total_rows, tables_touched, []


def _replica(container: str) -> dict[str, str]:
    """SHOW SLAVE STATUS 带表头解析；非从库返回空。"""
    script = ('MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysql -uroot -B '
              '-e "SHOW SLAVE STATUS" 2>/dev/null')
    try:
        text = exec_read(container, ["sh", "-c", script], timeout=15)
    except DockerUnavailable:
        return {}
    lines = [line for line in text.splitlines() if line.strip()]
    if len(lines) < 2:
        return {}
    header = lines[0].split("\t")
    values = lines[1].split("\t")
    return dict(zip(header, values))


def mysql_containers() -> list[str]:
    rows, error = collect_containers()
    if error:
        return []
    return [row["name"] for row in rows
            if row.get("state") == "running" and "mysql" in str(row.get("image", "")).lower()]


def collect_mysql(container: str, *, interval_seconds: float = 0.5) -> tuple[dict[str, Any], list[str]]:
    """返回 (字段, 说明)。字段名与规则包 x.db.* 对齐。"""
    try:
        first = _scalars(container)
        first_digests = _digests(container)
        interval = max(0.2, min(interval_seconds, 5.0))
        time.sleep(interval)
        second = _scalars(container)
        second_digests = _digests(container)
    except DockerUnavailable as exc:
        return {}, [f"MySQL 采集失败({container}): {exc}"]

    values: dict[str, Any] = {}
    notes: list[str] = []
    connected = _number(second, "Threads_connected")
    maximum = _number(second, "max_connections")
    if connected is not None and maximum:
        values["x.db.conn_used_ratio"] = connected / maximum

    slow1, slow2 = _number(first, "Slow_queries"), _number(second, "Slow_queries")
    if slow1 is not None and slow2 is not None:
        values["x.db.slow_query_delta"] = slow2 - slow1
    waits1, waits2 = _number(first, "Row_lock_waits"), _number(second, "Row_lock_waits")
    if waits1 is not None and waits2 is not None:
        values["x.db.lock_waits_delta"] = waits2 - waits1

    # 当前窗口 QPS 相对进程生命周期的平均 QPS：缓存穿透/雪崩时 DB 压力会突然抬升。
    # 窗口里语句太少时比值噪声大，直接不出字段；刚启动实例的基线也不稳，60 秒内不判。
    questions1, questions2 = _number(first, "Questions"), _number(second, "Questions")
    uptime = _number(second, "Uptime")
    if questions1 is not None and questions2 is not None and uptime and uptime >= 60:
        delta_questions = questions2 - questions1
        lifetime_qps = questions2 / uptime
        if delta_questions >= 10 and lifetime_qps > 0:
            values["x.db.qps_spike_ratio"] = (delta_questions / interval) / lifetime_qps

    wait = _number(second, "max_wait_sec")
    if wait is not None:
        values["x.db.lock_wait_sec"] = wait
    age = _number(second, "max_trx_age_sec")
    if age is not None:
        values["x.db.long_txn_sec"] = age
    history = _history_list_len(container)
    if history is not None:
        values["x.db.history_list_len"] = history
    digest_values = _digest_deltas(first_digests, second_digests)
    if digest_values:
        values["x.db.plan_changed"] = digest_values["plan_changed"]
        values["x.db.query_avg_ms"] = digest_values["query_avg_ms"]
        if "same_digest_slowup_ratio" in digest_values:
            values["x.db.same_digest_slowup_ratio"] = digest_values["same_digest_slowup_ratio"]
        if digest_values.get("slow_digest"):
            values["x.db.slow_digest"] = digest_values["slow_digest"]

    if settings.DB_AUDIT_ENABLED:
        deleted, tables_touched, audit_notes = _deletion_audit(
            container, int(settings.DB_AUDIT_WINDOW_MINUTES or 15))
        notes.extend(audit_notes)
        if deleted is not None:
            values["x.db.rows_delta"] = -float(deleted)
            values["x.audit.delete_ops"] = float(tables_touched)
    read_only = second.get("read_only")
    if read_only in {"0", "1"}:
        values["x.db.read_only"] = read_only == "1"

    replica = _replica(container)
    if replica:
        lag = replica.get("Seconds_Behind_Master", "")
        if lag not in {"", "NULL", None}:
            try:
                values["x.db.repl_lag_sec"] = float(lag)
            except ValueError:
                pass
        io_state = replica.get("Slave_IO_Running") or replica.get("Replica_IO_Running")
        sql_state = replica.get("Slave_SQL_Running") or replica.get("Replica_SQL_Running")
        if io_state:
            values["x.db.repl_io_stopped"] = io_state != "Yes"
        if sql_state:
            values["x.db.repl_sql_stopped"] = sql_state != "Yes"
        if io_state or sql_state:
            values["x.db.repl_broken"] = (io_state not in {None, "", "Yes"}
                                          or sql_state not in {None, "", "Yes"})

    mdl = _mdl_wait(container)
    if mdl is not None:
        values["x.db.mdl_wait"] = mdl
    blocking = _blocking_pid(container)
    if blocking:
        values["x.db.blocking_pid"] = blocking
    fs_ratio = _disk_used_ratio(container)
    if fs_ratio is not None:
        values["x.db.fs_used_ratio"] = fs_ratio

    if not values:
        return {}, [f"MySQL 未返回可解析的状态字段({container})"]
    return values, notes
