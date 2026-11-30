# AIOps 提示词清单与生效条件（2026-11-30）

本文回答两个问题：仓库里到底有多少段内置提示词、它们各自在什么条件下真正被调用。
所有提示词都是 Python 内联字符串，没有独立的提示词文件；除 `cause_contracts.yaml` 外，改提示词就是改代码。

## 一、提示词总表

| # | 位置 | 名称 | 实测长度 | 何时真正生效 |
|---|---|---|---|---|
| 1 | `src/agent/aiops/planner.py:261` | `planner_prompt`（system） | 1323 字符 | 每次诊断的规划阶段，只调 1 次 |
| 2 | `src/agent/aiops/executor.py:42` | `_EXECUTOR_SYSTEM` | 1165 字符 | 每个计划步骤执行时 |
| 3 | `src/agent/aiops/executor.py:71` | `_DIAGNOSTIC_EXECUTION_RULE` | 596 字符 | 同上，追加在 system 末尾 |
| 4 | `src/agent/aiops/executor.py:82` | `_NO_TOOLS_WARNING` | 136 字符 | 该步骤没有可用工具时 |
| 5 | `src/agent/aiops/strategies/investigation.py:138` | `_PROMPT`（system 8090 + user 439） | 8529 字符 | 自主调查循环，每轮决策 |
| 6 | 同上 `:64` | `_PREDICTION_CONTRACT` | 662 字符 | 作为 `{prediction_contract}` 注入 #5 与 #7 |
| 7 | 同上 `:4026` | `cause_prompt` | 独立一套 | 结论核对，最多 1 次 |
| 8 | 同上 `:3846/3947/4115` | `correction_prompt` / `health_prompt` / `check_prompt` | 各复制 #5 的 messages | 三种纠错，各最多 1 次 |
| 9 | `src/agent/aiops/core/evidence_judge.py:97` | `_EVIDENCE_SYSTEM_PROMPT` | 2765 字符 | **仅** `ENABLE_LLM_EVIDENCE_JUDGE=true` 时 |
| 10 | `src/agent/aiops/strategies/default.py:39` | `replanner_prompt` | 222 字符 | **仅**非自主调查路径 |
| 11 | `src/agent/aiops/strategies/default.py:60` | `response_prompt` | 1092 字符 | **仅**非自主调查路径 |
| 12 | `src/agent/aiops/reporting.py:483` | 核心事实排序提示 | ~150 字符 | 报告生成时，只允许返回 `core_fact_order` |
| 13 | `src/agent/aiops/structured.py:205` | `_JSON_SYSTEM_HINT` 拼接 | 231 字符 | 结构化输出降级路径 |

## 二、三条路径的分岔（决定了 9/10/11 是否生效）

`src/agent/aiops/replanner.py:40-44`：

```python
if state.get("autonomous_investigation") and isinstance(
    _strategy, (DefaultReplanStrategy, DynamicClassificationStrategy)
):
    from src.agent.aiops.strategies.investigation import InvestigationStrategy
    update = await InvestigationStrategy().decide(state)
else:
    update = await _strategy.decide(state)
```

- `autonomous_investigation = terminal_enabled or settings.PROBE_ENABLED`（`src/agent/aiops/graph.py:451`）。
- **自主调查路径**（`PROBE_ENABLED=true` 或终端开启）：`InvestigationStrategy` 接管 → 提示词 #5 及其纠错 #7/#8 生效；`DefaultReplanStrategy` 的 #10/#11 不生效。
- **非自主路径**（默认 `PROBE_ENABLED=false` 且不启用终端）：`DefaultReplanStrategy.decide` 真被调用 → #10/#11 生效。
- `DynamicClassificationStrategy`（`ENABLE_DYNAMIC_CLASSIFICATION`）在自主调查路径下同样被替换，其 `decide` 只在非自主路径或测试注入时生效。

结论：**#10/#11 不是死代码**，删掉会破坏默认（非自主）路径与 5 个以上测试文件。

## 三、`ENABLE_LLM_EVIDENCE_JUDGE` 的真实作用面

- 开关只被读取两处：`src/settings.py:83`、`src/agent/aiops/strategies/dynamic_classification.py:531`。
- 关闭时 `_maybe_create_judge_llm()` 返回 `None` → `EvidenceJudge(llm=None)` → `judge_async` 直接走 `judge()` 规则关键词分支。
- 所以关掉的是**LLM 语义裁判分支**，`EvidenceJudge` 类、规则分支、`tests/test_evidence_judge_contract.py` 等测试都仍在用。
- 打开后每次观测判定多一次模型请求（`EVIDENCE_LLM_MODEL`），失败自动降级到规则——不会让诊断失败，但会计入费用。

## 四、本次提示词改造（2026-11-30，提交 d2743f6 / 314c6de / e56fe10 / 8851947）

| 提交 | 改动 | 效果 |
|---|---|---|
| `d2743f6` | `investigation_context()` 改为按证据到达顺序只追加 | 相邻两轮证据索引恢复为真前缀（合成实验 1108→5835 字符逐轮增长） |
| `314c6de` | 仅被引用但不在最近 8 条窗口内的历史证据，只保留 `verified_quote` | 不再每轮附带 2000 字符 `excerpt`；修正依赖旧键序的脆弱断言 |
| `e56fe10` | `decision_agenda` 的 progress 行去掉与 option 重复的三个字段 | 每轮省 300–400 字符；`decision_agenda` 原占 memory 段 47% |
| `8851947` | 八条原因码证据链移入 `src/agent/aiops/cause_contracts.yaml`，按场注入 | 非 Docker 场景 system 模板 9331→8701 字符（省 630）；Docker 场景逐字等价 |

重放门禁：38 轮 `replayed_kind` 逐轮一致，`regressed=[]`；后端全量 2955 passed。

## 五、仍然存在的问题（未在本次修改）

1. **跨轮缓存前缀仍只有 8%–32%**：`{evidence}` 段按到达序稳定了，但 `records[-8:]` 窗口滚动会移出旧键，新键插在末尾之前。实测断点全部落在 `原始证据索引：` 段内。
2. **四条纠错提示各自复制整份 `_PROMPT.messages`**：一次决策最坏追加 3–4 次完整调用，是本项目单场模型调用数偏高的结构性原因。
3. **`_repeated_probe_check_error` 对带参 probe 直接放行**（`investigation.py:3702-3704`）：真实模型若反复声明合法的 repeat 理由，同一检查没有次数上限。
