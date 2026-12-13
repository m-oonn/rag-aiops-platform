"""Alertmanager 实机核对（OB05）。

做三件事：
1. 用 Docker 起一个一次性 Alertmanager v0.27（端口 19093）；
2. 通过官方 v2 API 写入 60 条"窗口内"告警 + 3 条"窗口外"旧告警；
3. 调用采集器，确认 `x.alert.count_5m=60`、旧告警不计入、OB05 命中。

默认结束删除容器。镜像默认从国内镜像源拉取，可用 --image 覆盖。
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

CONTAINER = "aiops-fi-am"
PORT = 19093
DEFAULT_IMAGE = "docker.m.daocloud.io/prom/alertmanager:v0.27.0"

CONFIG = """global:
  resolve_timeout: 5m
route:
  receiver: default
  group_by: [alertname]
receivers:
  - name: default
"""


def _run(args, *, check=True, timeout=180):
    completed = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    if check and completed.returncode != 0:
        raise RuntimeError(f"{' '.join(args[:3])} 失败: {(completed.stderr or completed.stdout)[:300]}")
    return completed


def _get(url: str, timeout: float = 5.0):
    with urllib.request.urlopen(url, timeout=timeout) as response:
        return response.status, response.read().decode("utf-8", "replace")


def _post_alerts(url: str, alerts: list[dict]) -> int:
    request = urllib.request.Request(
        url, data=json.dumps(alerts).encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=10) as response:
        return response.status


def _wait_ready(timeout: int = 60) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            status, _ = _get(f"http://127.0.0.1:{PORT}/-/ready")
            if status == 200:
                return
        except Exception:
            pass
        time.sleep(2)
    raise RuntimeError("Alertmanager 未在超时内就绪")


def main() -> int:
    parser = argparse.ArgumentParser(description="Alertmanager 实机核对（OB05）")
    parser.add_argument("--image", default=DEFAULT_IMAGE)
    parser.add_argument("--keep-container", action="store_true")
    args = parser.parse_args()

    config_dir = Path(tempfile.mkdtemp(prefix="aiops-am-"))
    (config_dir / "alertmanager.yml").write_text(CONFIG, encoding="utf-8")
    _run(["docker", "rm", "-f", CONTAINER], check=False)
    _run(["docker", "run", "-d", "--name", CONTAINER,
          "-p", f"{PORT}:9093", "-v", f"{config_dir}:/etc/alertmanager",
          args.image, "--config.file=/etc/alertmanager/alertmanager.yml"])

    result = {"container": CONTAINER, "url": f"http://127.0.0.1:{PORT}"}
    try:
        _wait_ready()
        now = datetime.now(timezone.utc)
        fresh = [{"labels": {"alertname": f"Storm{i}", "severity": "warning"},
                  "annotations": {"summary": f"synthetic alert {i}"},
                  "startsAt": now.isoformat().replace("+00:00", "Z")}
                 for i in range(60)]
        old = [{"labels": {"alertname": f"Old{i}", "severity": "info"},
                "annotations": {"summary": f"stale alert {i}"},
                "startsAt": (now - timedelta(minutes=30)).isoformat().replace("+00:00", "Z")}
               for i in range(3)]
        result["post_status"] = _post_alerts(f"http://127.0.0.1:{PORT}/api/v2/alerts",
                                            fresh + old)
        time.sleep(2)

        from src.agent.aiops.collectors import alerts
        from src.agent.aiops.fault_rules import build_snapshot, diagnose, load_packs
        from src.settings import settings

        settings.ALERT_EVIDENCE_ENABLED = True
        settings.ALERTMANAGER_URL = f"http://127.0.0.1:{PORT}"
        settings.ALERTMANAGER_TOKEN = ""
        settings.ALERT_WINDOW_MINUTES = 5
        values, notes = alerts.collect_alerts()
        result.update({"values": values, "notes": notes})
        snapshot = build_snapshot(metrics=values)
        result["hit_ids"] = sorted(
            {finding.fault_type_id for finding in diagnose(snapshot, load_packs()).findings})
        result["passed"] = (values.get("x.alert.count_5m") == 60.0
                            and "OB05" in result["hit_ids"])
    finally:
        if not args.keep_container:
            _run(["docker", "rm", "-f", CONTAINER], check=False)
        shutil.rmtree(config_dir, ignore_errors=True)

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("passed") else 1


if __name__ == "__main__":
    raise SystemExit(main())
