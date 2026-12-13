# -*- coding: utf-8 -*-
"""真实后端规模验证：把 12 个服务（9 故障 + 3 健康）的真实日志/变更灌进
Elasticsearch，逐条端到端诊断，统计命中率、结论状态与开销。

不使用场景夹具（AIOPS_SCENARIO_FILE），指标走真实 Prometheus（新服务没有
指标采集时按"数据不可用"如实返回，不伪造）。
"""
from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

PROJECT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT))
os.chdir(PROJECT)
os.environ.pop("AIOPS_SCENARIO_FILE", None)
os.environ["USE_TORCH"] = "0"

import requests
from dotenv import load_dotenv

load_dotenv(PROJECT / ".env")

from mcp_servers.change_client import ChangeClient
from mcp_servers.cls_client import ClsClient
from src.settings import settings

SERVERS = [
    ("mcp_servers/cls_server.py", 8103),
    ("mcp_servers/monitor_server.py", 8104),
    ("mcp_servers/rag_server.py", 8105),
    ("mcp_servers/change_server.py", 8106),
]

# service, expected(ground truth；None 表示健康现场，期望 no_support), logs, change, query
CASES = [
    dict(service="payment-service", expected="外部依赖故障",
         logs=[("ERROR", "HikariPool-1 - Connection is not available, request timed out after 30000ms"),
               ("ERROR", "Lock wait timeout exceeded; try restarting transaction"),
               ("WARN", "slow query detected: select * from t_order_pay took 8.3s")],
         query="payment-service 支付回调大量失败，数据库连接等待严重，请定位根因"),
    dict(service="user-service", expected="配置错误",
         logs=[("WARN", "rate limit threshold=1 loaded from config revision 7 (expected 100)"),
               ("ERROR", "HTTP 429 Too Many Requests for /api/user/profile")],
         query="user-service 用户资料接口大量 429，限流阈值疑似被改过，请定位根因"),
    dict(service="inventory-service", expected="网络/连通性问题",
         logs=[("ERROR", "dial tcp: lookup inventory-db on 10.0.0.2:53: no such host"),
               ("ERROR", "connect: connection refused to 10.0.1.17:3306")],
         query="inventory-service 库存扣减全部失败，下游连不上，请定位根因"),
    dict(service="search-service", expected="应用层异常",
         logs=[("ERROR", 'java.lang.NullPointerException: Cannot invoke "String.length()" because "keyword" is null'),
               ("ERROR", "at com.example.search.SearchIndex.query(SearchIndex.java:142)"),
               ("WARN", "GC pause 1.2s")],
         query="search-service 搜索接口返回 500 并伴随异常堆栈，请定位根因"),
    dict(service="api-gateway", expected="服务接口异常",
         logs=[("ERROR", "upstream connect error or disconnect/reset before headers"),
               ("ERROR", "HTTP 503 for GET /v1/orders (upstream api-gateway -> order-service)")],
         query="api-gateway 对外 5xx 升高，订单接口 503，请定位根因"),
    dict(service="notify-service", expected="变更/发布引入",
         logs=[("WARN", "GC overhead limit exceeded, 单次 GC 停顿 3.1s"),
               ("ERROR", "java.lang.OutOfMemoryError: Java heap space")],
         change=("config", "调整 JVM 堆参数(-Xmx 2g→1g)", 2),
         query="notify-service 消息推送延迟飙升并出现 OOM，请定位根因"),
    dict(service="billing-service", expected="网络/连通性问题",
         logs=[("ERROR", "dial tcp 10.0.2.9:8080: connect: connection refused")],
         change=("config", "调整日志级别 INFO→DEBUG, 无业务逻辑变更", 3),
         query="billing-service 账单查询失败，调用下游被拒绝，请定位根因"),
    dict(service="cart-service", expected="外部依赖故障",
         logs=[("ERROR", "redis cluster: connection timed out after 2000ms"),
               ("ERROR", "cache cluster unreachable, fallback to database")],
         query="cart-service 购物车读写超时，缓存访问异常，请定位根因"),
    dict(service="report-service", expected="应用层异常",
         logs=[("ERROR", "java.util.concurrent.RejectedExecutionException: Task rejected from ThreadPoolExecutor"),
               ("ERROR", "deadlock detected while building report")],
         query="report-service 报表生成任务堆积并大量失败，请定位根因"),
    # 健康基线刻意选**没有 Prometheus 序列**的服务：本机 docker 里的 Prometheus
    # 只把 node-exporter 重标成 data-sync-service / order-service，那两个服务拿到的是
    # **本机** CPU/内存（评测期间真实峰值曾到 80.8%，越过阈值 → 指标摘要判"资源使用率高"）。
    # 那是真实观测而非裁判误判，所以它们不能当"健康现场"基准；这里换成纯日志健康的服务。
    dict(service="task-scheduler", expected=None,
         logs=[("INFO", "调度任务已启动, 队列长度 12"),
               ("INFO", "调度批次 #2048 完成, 耗时 1.1s"),
               ("INFO", "任务位点已提交, offset=931207")],
         query="task-scheduler 调度任务处理变慢，批次耗时升高，请定位根因"),
    dict(service="audit-service", expected=None,
         logs=[("INFO", "审计任务开始执行, 规则数 42"),
               ("INFO", "审计任务完成, 命中 0 条")],
         query="audit-service 昨晚审计任务耗时变长，请定位根因"),
    dict(service="cache-warmer", expected=None,
         logs=[("INFO", "预热任务启动, key 数量 12000"),
               ("INFO", "预热完成, 耗时 3.4s, 成功率 100%")],
         query="cache-warmer 预热耗时升高，请定位根因"),
]


def _index_name(service: str) -> str:
    pattern = settings.CLS_INDEX_PATTERN.format(service=service)
    return pattern.replace("*", datetime.now(timezone.utc).strftime("%Y.%m.%d"))


def _change_index() -> str:
    return settings.CHANGE_INDEX_PATTERN.replace(
        "*", datetime.now(timezone.utc).strftime("%Y.%m.%d"))


def seed_dataset() -> None:
    """重建日志/变更索引并写入 12 个服务的真实文档。"""
    client = ClsClient()
    if not client.available:
        raise SystemExit(f"ES 不可达: {settings.CLS_ES_URL}")
    common = client._request_kwargs()
    auth_headers = common.pop("headers", {})
    base = client.base_url
    ts_field = settings.CLS_LOG_TIMESTAMP_FIELD
    level_field = settings.CLS_LOG_LEVEL_FIELD
    msg_field = settings.CLS_LOG_MESSAGE_FIELD
    now = datetime.now(timezone.utc)

    # 清掉同族历史索引，保证"最近窗口"只看到本次数据
    family = settings.CLS_INDEX_PATTERN.format(service="*")
    for row in requests.get(f"{base}/_cat/indices", params={"format": "json", "h": "index"},
                            timeout=10, **common).json():
        name = row.get("index", "")
        if name and name.startswith(family.split("*")[0]):
            requests.delete(f"{base}/{name}", timeout=10, **common)

    for case in CASES:
        index = _index_name(case["service"])
        requests.put(f"{base}/{index}", timeout=10, **common)
        body = ""
        lines = case["logs"]
        for i, (level, message) in enumerate(lines):
            ts = (now - timedelta(minutes=len(lines) - i)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
            body += json.dumps({"index": {"_index": index}}) + "\n"
            body += json.dumps({ts_field: ts, level_field: level, msg_field: message},
                               ensure_ascii=False) + "\n"
        resp = requests.post(f"{base}/_bulk", params={"refresh": "true"},
                             data=body.encode("utf-8"),
                             headers={"Content-Type": "application/x-ndjson", **auth_headers},
                             timeout=15, **common)
        if resp.status_code >= 400:
            raise SystemExit(f"写入 {index} 失败: {resp.text[:200]}")

    # 变更数据：只给两个用例写入，其余服务保持"无变更"
    change_client = ChangeClient()
    if not change_client.available:
        raise SystemExit("变更 ES 不可达")
    ccommon = change_client._request_kwargs()
    cauth = ccommon.pop("headers", {})
    cbase = change_client.base_url
    cindex = _change_index()
    requests.delete(f"{cbase}/{cindex}", timeout=10, **ccommon)
    mapping = {"mappings": {"properties": {
        "@timestamp": {"type": "date"}, "service": {"type": "keyword"},
        "change_id": {"type": "keyword"}, "change_type": {"type": "keyword"},
        "operator": {"type": "keyword"}, "version": {"type": "keyword"},
        "status": {"type": "keyword"}, "description": {"type": "text"}}}}
    requests.put(f"{cbase}/{cindex}", json=mapping, timeout=10, **ccommon)
    body = ""
    for case in CASES:
        if not case.get("change"):
            continue
        change_type, description, minutes = case["change"]
        ts = (now - timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        body += json.dumps({"index": {"_index": cindex}}) + "\n"
        body += json.dumps({
            "@timestamp": ts, "service": case["service"],
            "change_id": f"chg-{case['service']}-{minutes:03d}",
            "change_type": change_type, "operator": "release-bot",
            "version": "v1.4.2", "status": "success", "description": description,
        }, ensure_ascii=False) + "\n"
    if body:
        resp = requests.post(f"{cbase}/_bulk", params={"refresh": "true"},
                             data=body.encode("utf-8"),
                             headers={"Content-Type": "application/x-ndjson", **cauth},
                             timeout=15, **ccommon)
        if resp.status_code >= 400:
            raise SystemExit(f"写入变更失败: {resp.text[:200]}")
    print(f"[seed] 日志索引 {len(CASES)} 个，变更 {sum(1 for c in CASES if c.get('change'))} 条")


def _port_ready(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def start_servers() -> list[subprocess.Popen]:
    procs = []
    for script, port in SERVERS:
        if _port_ready(port):
            continue
        procs.append(subprocess.Popen(
            [sys.executable, str(PROJECT / script)], cwd=str(PROJECT),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
    end = time.time() + 90
    while time.time() < end and not all(_port_ready(p) for _, p in SERVERS):
        time.sleep(1)
    return procs


async def diagnose(case: dict) -> dict:
    from src.agent.aiops.graph import AIOpsService, DynamicClassificationStrategy
    from src.utils.token_meter import start_meter, stop_meter

    service = AIOpsService(replan_strategy=DynamicClassificationStrategy())
    started = time.time()
    steps, hyp, report = 0, [], ""
    start_meter()
    try:
        async for event in service.execute(case["query"], session_id=f"real-scale-{case['service']}"):
            if event.get("type") == "step_complete":
                steps += 1
            elif event.get("type") == "complete":
                hyp = event.get("hypothesis_space") or []
                report = event.get("response") or ""
            elif event.get("type") == "report":
                report = event.get("report") or report
    finally:
        usage = (stop_meter() or type("M", (), {"as_dict": dict})()).as_dict()

    meta = {}
    if "diagnostic_meta:" in report:
        try:
            raw = report.split("diagnostic_meta:", 1)[1].split("-->", 1)[0].strip()
            meta = json.loads(raw)
        except (ValueError, TypeError):
            meta = {}
    top = max(hyp, key=lambda row: float(row.get("probability") or 0)) if hyp else {}
    return dict(
        service=case["service"], expected=case["expected"],
        top=str(top.get("name") or ""), probability=round(float(top.get("probability") or 0), 3),
        state=meta.get("conclusion_state", ""), sufficiency=meta.get("evidence_sufficiency", ""),
        missing=meta.get("evidence_sources_missing") or [],
        steps=steps, elapsed=round(time.time() - started, 1),
        tokens=usage.get("total_tokens"), cost=usage.get("cost_cny_estimated"),
    )


def write_report(rows: list[dict]) -> None:
    faults = [r for r in rows if r["expected"]]
    healthy = [r for r in rows if not r["expected"]]
    hit = [r for r in faults if r["top"] == r["expected"]]
    quiet = [r for r in healthy if r["state"] == "no_support"]
    total_cost = sum(float(r["cost"] or 0) for r in rows)
    lines = [
        "# 真实后端规模验证", "",
        f"- 数据: 真实 Elasticsearch 日志/变更 + 真实 Prometheus 指标（无夹具）",
        f"- 用例: {len(rows)} 个服务，{len(faults)} 故障 + {len(healthy)} 健康",
        "", "## 逐用例", "",
        "| 服务 | 期望 | top-1 | 置信度 | 状态 | 步数 | 耗时(s) | 费用(¥) |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for r in rows:
        expect = r["expected"] or "健康(no_support)"
        mark = "√" if (r["top"] == r["expected"] if r["expected"] else r["state"] == "no_support") else "×"
        lines.append(f"| {r['service']} | {expect} | {r['top']} ({mark}) | {r['probability']:.0%} | "
                     f"{r['state']} | {r['steps']} | {r['elapsed']} | {float(r['cost'] or 0):.4f} |")
    lines += [
        "", "## 汇总", "",
        "| 指标 | 值 |", "| --- | --- |",
        f"| 故障 top-1 命中 | {len(hit)}/{len(faults)} ({len(hit) / max(1, len(faults)):.0%}) |",
        f"| 健康现场 no_support | {len(quiet)}/{len(healthy)} |",
        f"| 平均置信度 | {sum(r['probability'] for r in rows) / len(rows):.0%} |",
        f"| 平均步数 | {sum(r['steps'] for r in rows) / len(rows):.1f} |",
        f"| 平均耗时 | {sum(r['elapsed'] for r in rows) / len(rows):.1f}s |",
        f"| 合计费用 | ¥{total_cost:.3f} |",
    ]
    out = PROJECT / "runtime" / "real_scale_report.md"
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    (PROJECT / "runtime" / "real_scale_results.json").write_text(
        json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    print("\n".join(lines[-8:]))
    print(f"[完成] 报告 {out}")


def main() -> int:
    seed_dataset()
    procs = start_servers()
    try:
        rows = [asyncio.run(diagnose(case)) for case in CASES]
    finally:
        for p in procs:
            p.terminate()
            try:
                p.wait(timeout=10)
            except Exception:
                p.kill()
    write_report(rows)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
