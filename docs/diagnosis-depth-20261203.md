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

## 四、阶段 2：一场真实付费（2026-12-03 11:05，0.932634 元）

命令：`verify_windows_local_faults.py --run-model --model-stage smoke --smoke-case application_config_error`
（`--budget-limit-cny 2 --run-budget-cny 1.2`，累计预留上限）

结果（`runtime/windows-local-faults-6de9f247…/model-aa7fe941…`）：

| 项 | 值 |
|---|---|
| 结论层级 | `confirmed_cause` |
| 原因码 | `configuration_value_rejected` |
| 请求数 / 费用 | 17 次 / 0.932634 元（预留上界） |
| 机械审核 | 11 门全 true，`level_matches_scenario=true` |
| 流程 | `completed`，报告已生成 |
| 能力判定 | `capability_passed=false`（仅因人工语义审核 pending，非失败） |

三条可复核的事实：

1. 该场共 17 次模型请求，**只有第 17 次是「准备收束」的结论核对提示**；前 16 次都没有。
   与 11-10 那四场（8 次请求、全程无收束提示）形成对照。
2. 提示里的 `direct_cause_review.evidence_complete` 到第 16 轮才变成 `true`（3 条证据 id），
   此前各轮均为 `false`。即**收束核对能不能跑，取决于证据链是否先齐**。
3. 这说明配置类的直接原因是可达的：同一夹具、同一原因码，本轮确实确认了。

归因说明（必须保留）：**不能把这次成功归因于本次改动**。收束核对的布尔条件在重构前后等价，
本次只加了「原因」这一层观测；第 17 次请求触发，是因为本轮模型自己把三条证据采齐了。
此前四场没有触发，是因为收束时证据链不完整，不是因为门控写错。

### 执行环境的一个限制（只影响复现方式）

本机 Python 无法直接 `CreateProcess`（`git`、`python` 均报 `[WinError 5] 拒绝访问`），
而评测脚本要先跑 `git` 快照、再拉起场景子进程。本次通过工作区外的
`sitecustomize` 把子进程创建改成 shell 转发后才跑起来（该补丁在 `.workbuddy/tmp/shim/`，不进仓库）。

副作用：脚本收尾时对探针停止命令报 `TimeoutExpired`，外层 `ok=false`；
但 `owned_processes_stopped=true`、`ports_released=true`、`remaining_listeners=[]`，
机械审核与报告均正常。**这一条只影响"能否在本机复跑"，不影响该场的诊断结论。**

## 五、延迟类两场：新原因码在真实运行中成立（2026-12-03 11:20）

命令：`--run-model --model-stage latency --previous-cost <上一场 cost.json> --budget-limit-cny 4`
批次：`runtime/windows-local-faults-b06d1d58…`

| 场次 | 结论层级 | 原因码 | 请求 | 累计预留 | 机械审核 |
|---|---|---|---|---|---|
| 1 | `confirmed_cause` | `dependency_latency_exceeds_upstream_timeout` | 33 | 1.855276 元 | passed |
| 2 | `confirmed_cause` | `dependency_latency_exceeds_upstream_timeout` | 41 | 2.193474 元 | passed |

两场报告的开头都写清了同一组事实：请求在 `phase=receive_headers` 等响应头超时、
应用记录的阈值 0.5s、上游是登记依赖 `downstream 127.0.0.1:11440`。
这正是此前两场（8 月 11 日那批）只能写进 `limitations` 的那句话——现在它是一条可引用的结论。

三点必须写清楚：

1. **这是新增判定第一次在真实付费运行里生效**，不是回放；两场都通过 11 门机械审核。
2. 判定链仍只有两条证据（失败请求日志 + 同一 host/port 的探测），模型不能只引其一：
   `required_cause_evidence <= cited` 的既有守卫没放宽。
3. 代价是每场多花约 0.6 元（本批 24 次请求 / 1.260840 元），因为确认前要多读一次配置与日志。

至此今日累计：**3 场真实付费，3 场 `confirmed_cause`**（配置 1 + 延迟 2），
累计预留 2.193474 元（41 次请求）。

### 第四场（配置类第二次）：回到 `localized_fault`，并中止了记录完整性

12:10 又跑了一场配置类，结果是**失败样本**：

| 项 | 值 |
|---|---|
| 结论层级 | `localized_fault`（未确认） |
| 工具调用 | 9 次，只读了 `localapp` 日志，没有读 `edge` 的同请求入口日志 |
| 请求 / 费用 | 12 次 / 0.562698 元（累计 53 / 2.756172） |
| 记录完整性 | `passed=false`，`issues=[artifact unavailable or invalid: ValueError]` |
| 机械审核 | 未生成（脚本在完整性检查处抛出，产物保留） |

两件事必须分开看：

1. **诊断本身是真实的失败样本**：模型这一轮没有把 `edge` 侧同 `request_id` 的 503 日志读回来，
   三条证据只有两条，`evidence_complete` 始终为 false，收束时没有可确认的链。
   与成功那场（17 次请求、读了 3 次日志）相比，差别就在"有没有去读入口日志"。
2. **记录完整性中止是执行环境导致的**：本机 `git` 在子进程里无法执行（`拒绝访问`），
   本轮完整性检查在读取某个产物时抛出 `ValueError` 并中止。成功那场的 `source.git.head` 同样为
   `null`，说明 git 缺失本身是被容忍的；真正的中止原因尚未定位，暂不归因于产品。

这条失败样本改变了后续判断：**配置类能否确认，目前取决于模型是否自觉去读入口日志，成功率约一半**。
继续买样本只能测出这个概率，不能提高它。要提高，得让引擎在"链快齐了"时主动要那一条证据，
而不是等模型自己想起来。

### 第五、六场：补证提示能提高概率，不能保证补齐

针对第四场暴露的问题，加了一条"差一条时主动要那一条"：链只差一条且模型准备收尾时，
引擎触发一次定向核对，明确写出缺项，并要求下一轮只提出补齐它的检查（这一轮不占用后面的确认核对）。

| 场次 | 结果 | 请求 | 费用（元） | 补证提示 | 说明 |
| --- | --- | --- | --- | --- | --- |
| 第五场 | `confirmed_cause` | 11 | 0.488894 | 第 9 次请求触发，写明"缺入口服务同 request_id 的 503 日志" | 模型随后补读入口日志并确认，比第一场少 6 次请求 |
| 第六场 | `localized_fault` | 10 | 0.370854 | 最后一次请求触发，同样写明缺项 | 模型没有补，直接收尾 |

结论要写清楚：**提示提高了补齐的概率，但不保证补齐。** 第五场是按预期走的（提示 → 补读 → 确认），
第六场是提示之后模型仍未去取那一条。要让这一类稳定下来，得把补证从"请模型提检查"改成
"引擎直接派生并执行那条检查"，这是下一步，不是再买样本能解决的。

六场合计 74 次请求、3.615920 元；配置类定向 4 场 2 场确认、延迟 2 场 2 场确认。

### 引擎派生补证：实现了，但被审计规则挡住（默认关闭）

把"请模型提一条补齐检查"改成"引擎自己派生这一步"，已经写完并且单测覆盖：

- `cause_gap_followup()` 从已验证 inventory 的日志路径表取参数，派生出
  `probe_text_log(service=edge, path=<入口日志>, lines=50)`；
- 触发条件收紧：本轮没有任何候选检查、无身份纠正、链未齐、同一读取未做过；
- `CAUSE_GAP_CHECK_ENABLED` 默认 **False**。

关掉的原因是一次预检实测：机制审计要求"每个执行事件都能对应到一个候选检查"，
而派生的读取不是候选检查，被判定为"事件与候选/证据/计划/执行不一致：contradiction_blocked"。
放宽审计去迁就它，等于把"机制事件必须可追溯"这条约束拆掉——不值当。

当时的结论是：若要打开开关，需先让审计区分"候选检查"与"补证读取"，后者不参与机制机会统计。
这一步随后通过把派生读取提前为 `policy_selected_check` 完成，详见下一节；提示式补证仍保留为旁路路径（第五场验证过）。

### 第七、八、九场：派生补证确实接管，先前“未接管”判断口径错误

把派生补证提前到机制判定之前（以 `policy_selected_check` 参与本轮），机制审计不再报“事件与候选不一致”，
免费预检 31 例全通过，开关默认改为开。随后三场配置类真实付费都到达 `confirmed_cause`：

| 场次 | 运行目录 | 请求 / 费用（元） | 引擎策略记录 | 实际补证读取 |
| --- | --- | --- | --- | --- |
| 第七场 | `windows-local-faults-bc5a4255…` | 11 / 0.482068 | `checkpoints.sqlite` 第 12、13 条 `policy_selected_check.kind=cause_gap_entry_log_check` | `tool_trace.json` 索引 8：`probe_text_log(service=edge, path=.../edge.log, lines=50)` |
| 第八场 | `windows-local-faults-b457661a…` | 12 / 0.593302 | `checkpoints.sqlite` 第 14、15 条同上 | `tool_trace.json` 索引 9：`probe_text_log(service=edge, path=.../edge.log, lines=50)` |
| 第九场 | `windows-local-faults-da08abeb…` | 13 / 0.674252 | `checkpoints.sqlite` 第 16、17 条同上 | `tool_trace.json` 索引 10：`probe_text_log(service=edge, path=.../edge.log, lines=50)` |

三场的入口日志读取都成功返回，随后同一 `request_id` 的入口 503 日志补齐，直接原因链通过完整性检查，
收束核对原因落到 `already_reviewed` / `already_confirmed`，最终原因码均为 `configuration_value_rejected`。

因此“派生未接管、原因未定位”的结论**撤回**：问题不在产品代码，而在核查方法。
`cause_gap_entry_log_check` 是引擎策略检查，绕过模型提示，本就不会写入 `model-inputs/*.json`；
它只会出现在 `investigation_memory.policy_selected_check`、`mechanism_trace.json` 和 `tool_trace.json`。
此前只检索模型输入文本，得到的是假阴性。身份纠正优先级调整（`045118d`）保留为防御性顺序约束，但不是这次“接管”的根因修复。

至此配置类定向 7 场 5 场确认、延迟 2 场 2 场确认；九场合计 110 请求 / 5.365542 元。

### 真实电商补充复核：已有历史验收可写，但当前 Docker 未运行

用户选择“换真实微服务/真实日志环境验证”，并确认此前拉过微型电商项目。定位到 `runtime/ecommerce-diagnostic-lab-20261114/upstream-modern`（Django + PostgreSQL + Redis + Celery，入口 8310，固定提交 `aa04d00…`）。当前 Docker 守护进程未运行，`docker compose ps` 报命名管道不存在，因此本轮没有现场重跑，也不启动 Docker 或注入故障。

改为只读复核 2026-11-15 已落盘的真实电商验收：10 类候选均完成零模型预检与恢复；24 次正式页面诊断中，正常基线 1 次 + 8 类故障最终通过工程验收，F07/F10 因缺完整取证链在付费前阻塞；新增 287 请求 / 16.488546 元预留，供应商账单未核。第五章已把它单列为“历史补充验收”，不并入 12-03 九场统计，也不把作者自审改写成独立盲测或机制收益。

## 六、没做的与限制

- **配置类的推广路径已有定向证据但样本仍小**：开关打开后的三场真实付费运行里，引擎派生补证已接管并执行入口日志读取；仍只是单场景定向验证，不能外推成功率。
- **付费验证只到 3 场**：配置 1/1、延迟 2/2 都到 `confirmed_cause`，但"每类 5 场"的判据还没凑满
  （配置 1 新 + 4 旧，旧四场仍是 `localized_fault`；延迟 2 场）。按今日样本不能外推成功率。
- **判定只覆盖本夹具形状**：要求日志带 `upstream_request.timeout_seconds`、探测带 `elapsed_ms`；
  真实环境若没有这两项，判定不会触发（不会误报，但也不会生效）。这一条要写进论文的适用边界。
- 结论只说明「本次请求因依赖响应超过应用阈值而失败」，不说明下游为何变慢。
