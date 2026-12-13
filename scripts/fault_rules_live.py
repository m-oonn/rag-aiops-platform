"""规则引擎实机自检：把本机 Prometheus 与 Docker 的真实状态喂给规则包。

用途：验证"字段 → 规则 → 故障定位"整条链在真实数据上能跑通，而不是只跑单测。

用法：
    python scripts/fault_rules_live.py                    # 指标 + 容器
    python scripts/fault_rules_live.py --skip-docker      # 只看指标
    python scripts/fault_rules_live.py --json             # 输出结构化结果

默认读 http://127.0.0.1:19090（docker/prometheus 的本地实例），可用 PROMETHEUS_URL 覆盖。
注意：node-exporter 跑在容器里，指标反映的是 Docker 虚拟机，不是 Windows 宿主；
宿主层事实仍以 probe 证据为准。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.agent.aiops.collectors.docker import collect_containers  # noqa: E402
from src.agent.aiops.collectors.metrics import collect_host_metrics  # noqa: E402
from src.agent.aiops.fault_rules import (  # noqa: E402
    build_snapshot, describe, diagnose, load_packs, summary_markdown,
)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--prometheus", default=os.environ.get("PROMETHEUS_URL")
                        or "http://127.0.0.1:19090")
    parser.add_argument("--skip-docker", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    metrics, notes = collect_host_metrics(args.prometheus)
    containers: list[dict] = []
    if not args.skip_docker:
        containers, docker_error = collect_containers()
        if docker_error:
            notes.append(f"容器状态采集失败: {docker_error}")

    snapshot = build_snapshot(metrics=metrics, containers=containers, evidence_id="metrics-live")
    rules = load_packs()
    result = diagnose(snapshot, rules)

    if args.json:
        print(json.dumps({
            "packs": describe(rules),
            "facts": len(snapshot.facts),
            "containers": len(containers),
            "collection_notes": notes,
            "diagnosis": result.as_dict(),
        }, ensure_ascii=False, indent=2))
        return 0

    print(f"规则包：{describe(rules)}")
    print(f"字段：{len(snapshot.facts)} 个；容器：{len(containers)} 个")
    if notes:
        print("采集说明（失败字段按缺失处理）：" + "；".join(notes))
    print()
    print(summary_markdown(result) or "本轮没有任何规则命中，也没有字段缺失。")
    print(f"命中 {len(result.findings)} 类；未能判定 {len(result.unknowns)} 类；"
          f"缺少字段 {len(result.missing_fields)} 个。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
