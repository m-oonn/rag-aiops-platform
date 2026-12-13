"""汇总多轮消融实验：逐场景 top-1/top-3 命中率、置信度均值与波动。

用法：
    python scripts/summarize_repeats.py --tags repeat_1 repeat_2 repeat_3

输出：
    runtime/ablation_repeat_summary.md
    runtime/ablation_repeat_summary.json
"""

from __future__ import annotations

import argparse
import json
import statistics
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / "runtime"


def load(tag: str) -> dict:
    path = RUNTIME / f"ablation_results_{tag}.json"
    if not path.exists():
        raise SystemExit(f"结果文件不存在: {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def _seed(key: str) -> int:
    return int(key.split("-", 1)[0])


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--tags", nargs="+", required=True, help="结果 tag 列表")
    args = ap.parse_args()

    runs = {tag: load(tag) for tag in args.tags}
    keys = sorted(runs[args.tags[0]], key=_seed)

    rows = []
    total_top1 = total_top3 = total_ok = total_runs = 0
    all_probs: list[float] = []
    all_steps: list[int] = []
    total_cost = 0.0

    for key in keys:
        recs = [runs[t][key] for t in args.tags if key in runs[t]]
        n = len(recs)
        if not n:
            continue
        gt = recs[0].get("ground_truth", "?")
        top1 = sum(bool(r.get("hit")) for r in recs)
        top3 = sum(bool(r.get("top3_hit")) for r in recs)
        ok = sum(r.get("evidence_sufficiency") == "ok" for r in recs)
        probs = [float(r.get("top_prob") or 0.0) for r in recs]
        steps = [int(r.get("steps") or 0) for r in recs]
        states = Counter(str(r.get("conclusion_state") or "?") for r in recs)
        names = Counter(str(r.get("top_name") or "?") for r in recs)
        cost = sum(float(r.get("cost_cny_estimated") or 0.0) for r in recs)

        rows.append({
            "key": key,
            "ground_truth": gt,
            "n": n,
            "top1_hits": top1,
            "top3_hits": top3,
            "ok_count": ok,
            "mean_prob": round(statistics.mean(probs), 4) if probs else 0.0,
            "std_prob": round(statistics.pstdev(probs), 4) if len(probs) > 1 else 0.0,
            "mean_steps": round(statistics.mean(steps), 2) if steps else 0.0,
            "top_name_distribution": dict(names),
            "state_distribution": dict(states),
        })

        total_top1 += top1
        total_top3 += top3
        total_ok += ok
        total_runs += n
        all_probs.extend(probs)
        all_steps.extend(steps)
        total_cost += cost

    macro_top1 = statistics.mean(r["top1_hits"] / r["n"] for r in rows) if rows else 0.0
    macro_top3 = statistics.mean(r["top3_hits"] / r["n"] for r in rows) if rows else 0.0
    macro_ok = statistics.mean(r["ok_count"] / r["n"] for r in rows) if rows else 0.0

    summary = {
        "tags": args.tags,
        "scenario_count": len(rows),
        "total_runs": total_runs,
        "micro_top1": total_top1 / total_runs if total_runs else 0.0,
        "micro_top3": total_top3 / total_runs if total_runs else 0.0,
        "micro_ok": total_ok / total_runs if total_runs else 0.0,
        "macro_top1": macro_top1,
        "macro_top3": macro_top3,
        "macro_ok": macro_ok,
        "mean_prob": statistics.mean(all_probs) if all_probs else 0.0,
        "std_prob": statistics.pstdev(all_probs) if len(all_probs) > 1 else 0.0,
        "mean_steps": statistics.mean(all_steps) if all_steps else 0.0,
        "total_cost_cny": round(total_cost, 4),
        "rows": rows,
    }

    RUNTIME.mkdir(parents=True, exist_ok=True)
    (RUNTIME / "ablation_repeat_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    lines = [
        "# 多轮重复实验结果",
        "",
        f"- 轮次: {', '.join(args.tags)}",
        f"- 每轮: {len(rows)} 场 full，总运行 {total_runs} 次",
        "",
        "## 逐场景",
        "",
        "| 场景 | ground truth | top-1 | top-3 | 证据 ok | 置信度(均值±总体标准差) | 平均步数 | top-1 分布 | 状态分布 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for r in rows:
        conf = f"{r['mean_prob']:.0%} ± {r['std_prob']:.0%}"
        names = ", ".join(f"{k}:{v}" for k, v in r["top_name_distribution"].items())
        states = ", ".join(f"{k}:{v}" for k, v in r["state_distribution"].items())
        lines.append(
            f"| {r['key']} | {r['ground_truth']} | {r['top1_hits']}/{r['n']} | "
            f"{r['top3_hits']}/{r['n']} | {r['ok_count']}/{r['n']} | {conf} | "
            f"{r['mean_steps']:.1f} | {names} | {states} |"
        )

    lines += [
        "",
        "## 汇总",
        "",
        "| 指标 | 值 |",
        "| --- | --- |",
        f"| micro top-1 | {total_top1}/{total_runs} ({summary['micro_top1']:.0%}) |",
        f"| macro top-1 | {macro_top1:.0%} |",
        f"| micro top-3 | {total_top3}/{total_runs} ({summary['micro_top3']:.0%}) |",
        f"| macro top-3 | {macro_top3:.0%} |",
        f"| 证据 ok | {total_ok}/{total_runs} ({summary['micro_ok']:.0%}) |",
        f"| 平均置信度 | {summary['mean_prob']:.0%} ± {summary['std_prob']:.0%} |",
        f"| 平均步数 | {summary['mean_steps']:.1f} |",
        f"| 估算总费用 | ¥{summary['total_cost_cny']:.4f} |",
    ]

    unstable = [r for r in rows if r["top1_hits"] < r["n"] or r["std_prob"] >= 0.15]
    lines += ["", "## 波动提示", ""]
    if unstable:
        for r in unstable:
            lines.append(
                f"- **{r['key']}**：top-1 {r['top1_hits']}/{r['n']}，"
                f"置信度波动 {r['std_prob']:.0%}，top-1 分布 {r['top_name_distribution']}"
            )
    else:
        lines.append("- 本轮所有场景 top-1 全中，且置信度总体标准差均低于 15%。")

    (RUNTIME / "ablation_repeat_summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"[完成] {RUNTIME / 'ablation_repeat_summary.md'}")
    print(
        f"micro top-1 {summary['micro_top1']:.0%} / top-3 {summary['micro_top3']:.0%} / "
        f"ok {summary['micro_ok']:.0%}，平均置信度 {summary['mean_prob']:.0%} ± {summary['std_prob']:.0%}"
    )


if __name__ == "__main__":
    main()
