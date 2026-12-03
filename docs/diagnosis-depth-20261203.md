# 把配置类与延迟类做到「原因已确认」：阶段 0 与阶段 1（2026-12-03）

目标：三类故障各 5 场，配置类与延迟类从「定位到部件」推进到「原因已确认」。
约束：不放宽守卫、不改场景期望值、不把模型推断当证据。

## 一、阶段 0：两个卡点（零模型调用）

### 1. 延迟类：数据一直在，没人做这个减法

两个真实场次（`runtime/windows-local-faults-3f6f8bc54dee4fa6868b7b54e295d4fc`）都停在
`localized_fault`。模型在 `limitations` 里写过「不排除 downstream 在特定请求下响应慢」，
但工具集里没有任何一项能把它变成可判定的结论，只能留在 `unresolved`。

回放该场证据目录（13 个证据文件），三样东西本来就齐全：

| 证据 | 字段 | 值 |
|---|---|---|
| 应用请求日志 | `error_type` / `status` / `upstream_request.timeout_seconds` | `TimeoutError` / 503 / 0.5 |
| 下游端点探测 | `elapsed_ms` | 1218.8 |
| 应用配置文件 | `upstream_timeout_seconds` | 0.5（但 `config_keys` 只采了 `max_attempts`、`downstream_port`） |

即：**应用自己记着预算，探测自己记着耗时，缺的只是一次比较**。
另一条已记录的卡点是：模型想复查 `upstream_request.phase == "receive_headers"` 的日志，
被「同一对象同一参数不重复检查」的守卫拒绝——这条不改守卫，改由引擎直接给出比较结果。

### 2. 配置类：原因链齐了，但没有任何一轮被请去核对

四个配置场次（`runtime/e2-b1b-20261110` 的 G00/G01/G10/G11）全部为 `localized_fault`、`root_cause_code` 为空。
逐场核对：

- `validation_issues` 里**没有**「根因缺少受支持的原因码或完整同请求证据链」这一条
  → 不是引擎把已声明的结论降级了，而是模型从未声明过 `confirmed_cause`。
- 离线链检查（`config-cause-chain.json`）对每场都给出 `configuration_value_rejected = 3` 条证据
  → 最终证据集合足以支持该原因码。
- 该场 8 次模型请求里，没有任何一次是「当前提议准备收束…」的结论核对提示（`model-inputs/637–644`）
  → 引擎的一次性收束核对**从未触发**，而此前没有任何地方记录它为什么没触发。

结论：配置类的缺口不在证据、也不在码表，而在「收束核对没被叫起来，且没人知道原因」。
这一条今天只做到可观测，未改判定逻辑——先让下一场跑出原因，再动行为。

## 二、阶段 1：改了什么

### 1. 新增直接原因码 `dependency_latency_exceeds_upstream_timeout`

- `src/agent/aiops/cause_contracts.yaml`：新增第四条直接原因契约（须同时引用超时失败请求日志
  与同一 host/port 的探测结果，且实测耗时大于日志里的阈值；两项缺一不得确认）。
- `src/agent/aiops/strategies/investigation.py`：
  - `_latency_timeout_findings()`：在引擎内完成「日志记录的阈值 vs 探测耗时」的比较，产出观测项；
    探测与日志的 host、port 必须一致，端口对应多条探测时放弃判定（不猜）。
  - `_confirmed_latency_cause_evidence()`：返回必须引用的两条证据；多于一条链时不确认。
  - `RootCauseDecision.root_cause_code` 增加该码。
- `observations.py`（中文标签）、`reporting.py`（`_DIRECT_CODES` 与事实文案）、
  `recommendations.py`（处理建议：先查下游变慢原因，不要把调大超时当修复）。

### 2. 收束核对变得可解释

把原来内联在 `decide()` 里的触发条件抽成 `cause_review_state()`，返回「是否触发 + 原因」，
并把结果写进 `investigation_memory.cause_review`：

`requested` / `already_reviewed` / `investigation_failure` / `no_complete_chain` /
`already_confirmed` / `candidate_identity_conflict` / `next_check_first` / `plan_pending`

下一场跑完，直接看这一项就知道配置类是被「链没齐」挡住，还是被「还在提检查」「计划未清空」挡住。

## 三、验证

- 在真实场次证据上重放（采集时刻校验有效期，11 条记录）：
  `localapp 请求 127.0.0.1:10040 实测 1219ms，超过应用记录的 500ms 超时阈值；应用日志记录 TimeoutError（HTTP 503）`，
  链为 `{e8.1, e10.1}` 两条——**这条结论此前两个场次都没能给出**。
- 新增测试 15 条（`tests/test_latency_timeout_cause.py` 8 条、`tests/test_cause_review_state.py` 7 条）全部通过；
  其中三条锁住行为：耗时等于阈值不算超时、端口不同的探测不能确认、只引用日志不引用探测会被拒绝。
- 回归：`pytest tests -k "aiops or investigation or cause or report or recommend"` →
  1000 passed / 26 failed；同命令在未改动的工作区为 985 passed / 26 failed，
  失败项逐一相同，均为沙箱禁止子进程（`PermissionError: [WinError 5]`）导致，与本次改动无关。

## 四、没做的与限制

- **配置类的推广路径未改**：要等 `cause_review.reason` 在真实场次里落一次，再决定是补链、还是让被阻塞的检查不再挡住收束核对。
- **付费验证未跑**：配置 5 场 + 延迟 5 场仍在预算审批范围内（约 6–9 元），本次零模型调用。
- **判定只覆盖本夹具形状**：要求日志带 `upstream_request.timeout_seconds`、探测带 `elapsed_ms`；
  真实环境若没有这两项，判定不会触发（不会误报，但也不会生效）。这一条要写进论文的适用边界。
- 结论只说明「本次请求因依赖响应超过应用阈值而失败」，不说明下游为何变慢。
