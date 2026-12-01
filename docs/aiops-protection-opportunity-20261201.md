# 假设保护机制的可触发机会：取证与改动

日期：2026-12-01
范围：`src/agent/aiops/strategies/investigation.py`、`scripts/mechanism_behavior.py`、`src/settings.py`、`.env.example`、两个测试文件。
全程零模型调用、零付费请求，不写账本。

## 一、要解决的问题

此前 `docs/fault-pair-preexperiment-result-20261110.md` 记录「假设保护零机会、零改向」。本轮的
目标不是改口径，而是查明**为什么真实付费场次里保护机会恒为 0**，并在不削弱「机制只检验有限
预期」这一设计约束的前提下，让该机制获得可触发机会。

## 二、取证方法

只读、零成本：遍历 `runtime/**/mechanism_trace.json`，用引擎自身的谓词
（`_candidate_check_rejection`、`_condition_bound`、`_resolve_candidate_identity`、
`probe_checks.check_progress`）复算每一步，而不是另写一套判定。

轨迹盘点：

- 全仓 3581 份 `mechanism_trace.json`，其中 1798 份审计 `status == 'passed'`。
- 按目录名区分来源：`mechanisms-*` 是一步开关投影（不执行）、`G00/G01/G10/G11` 是同一条真实
  轨迹的四种开关变体、只有 `model-*` 是真实付费根级轨迹。
- 全量 1798 份里的「保护机会 260 / 执行 115」被投影与 pytest 夹具抬高，**不能当作真实场次效果**；
  真实 `model-*` 轨迹里保护机会近乎为零，与文档「八场零机会」同向。

## 三、逐层排除（漏斗，scope = `model-*`）

真实轨迹 453 份、333 个可评 step、146 个「被本轮模型遗漏 + `condition_binding == 'bound'` +
非反证 + 在保护窗口内」的候选。

| 层 | 判定 | 结果 |
| --- | --- | --- |
| 身份 | `_resolve_candidate_identity` | 不是主因：模型沿用同一 id 改预期值会被拒，但 `correct_identity` 一次性纠正后 121 步里 117 步 `identity_issues == 0`。此前「130 次 identity_rejected」是我把纠正前那一版被拒提议也算进了漏斗 |
| 保护期长度 | `protection_steps` 反事实 2..8 | 不是主因：把窗口从 2 调到 8，合格候选从 130 增到 476，「自带检查可调度」只从 51 增到 151 |
| 已执行闸门 | `completed_check_error` | **确认无误判**：583 次「该检查步骤此前已执行」里，用整场 `tool_execution_checks` 按 `probe_query_key` 精确比对，582 次同参数查询确实早已成功跑过，只有 1 次真的没跑过 |
| 候选缺检查 | `candidate['check'] is None` | 真实缺口的真实形态：`_candidate_check` 只读 `candidate['check']`，无检查的候选必然返回 None，永远进不了 `protected` |

关键教训：`check_progress` 只看当前步 records，所以行状态 `unexecuted` **不等于**从未执行；
判断闸门是否误伤必须用整场执行记录，否则会得出「闸门过宽」的错误结论（本轮一度如此，后已推翻）。

## 四、改动

1. `src/agent/aiops/strategies/investigation.py`
   - 新增 `_DERIVED_CHECK_TOOLS`、`_derived_arguments(condition)`、`derived_candidate_check(candidate, state)`：
     模型给出有限预期却漏写具体查询时，按该预期派生出**唯一一条**核查（单工具、参数由
     `operation`/`object_name` 直接推出，`next_check = '核验 <condition_statement>'`）。
     派生结果**不写回候选**，因此下落轨迹里的 `candidate['check']` 仍为 `None`，不触碰
     `scripts/mechanism_behavior.py` 的 v4 比对。
   - `_candidate_check` 在 `candidate['check']` 为空时回落到派生检查，之后仍走
     `_candidate_check_rejection` 的全部闸门（参数、业务范围、进度、重复采样）。
   - 选链改用 `first_checkable(...)` 同时返回候选与它实际使用的检查（矛盾改向分支、保护兜底分支、
     `_uncovered_scope_followup` 兜底），回写时用该检查而不是 `selected['check']`。
   - `mechanism_config()` 默认字典增加 `derived_protection_check`。
2. `src/settings.py` 新增 `INVESTIGATION_DERIVED_PROTECTION_CHECK: bool = True`；`.env.example` 同步。
3. `scripts/mechanism_behavior.py` 的 selected 事件校验改用
   `candidate.get('check') or inv.derived_candidate_check(candidate, state)`，使审计侧能看到引擎
   实际执行的派生检查。

**门控口径**：`derived_candidate_check` 只读 `state['investigation_config']` 里**显式存在**的
`derived_protection_check`。新运行由 `graph.py:452` 在起始时冻结一次配置，因此带上该键；
旧 checkpoint 与历史轨迹的冻结配置没有这个键，派生天然关闭。A/B 验证：对抽样的历史轨迹，
强制关闭派生与默认配置得到完全相同的审计结果，证明审计翻转与本次改动无关。

## 五、效果（真实轨迹 / 零成本）

146 个窗口内候选：

| 分类 | 数量 |
| --- | --- |
| 自带检查即可调度 | 80 |
| 自带检查被拒、派生后可通过 | 16 |
| 不可派生（同参数查询已跑过，或端口不在业务范围） | 50 |

即派生把可调度数从 80 抬到 96（+20%），绝对增益 16 次保护机会。

结论要写清：**这 16 次是真实机会的净增，但数量级不足以支撑「机制在真实场次有效」**。
四组对照实验仍需按 AGENTS.md 的固定条件重跑才能给出机制效果结论；本轮不声称效果已升级。

### 五之二、端到端重放（同一批真实场次，开/关派生对比）

上述 16 次是**候选池层面**的量化。为避免只看漏斗，另做了一次端到端重放：

- 语料：`tests/data/recorded-rounds.json.gz` 里 38 轮真实付费场次的存盘提议与状态
  （`scripts/replay_recorded_rounds.py:load_corpus`）。
- 做法：对每轮分别以 `INVESTIGATION_DERIVED_PROTECTION_CHECK=False / True` 调用
  `replay_distilled`（内部走 `decide_from_evidence`，即当前引擎完整校验链，零模型调用）。
- 结果：**38/38 轮结果完全一致**（`replayed_kind`、`replayed_plan_len`、`blocked_reason` 三项全同），
  分布两侧均为 `confirmed_cause 24 / localized_fault 12 / unlocated 2`，无一轮翻转。
- 另有 `audit_behavior` 侧的整体重放：45 份可评的 `model-*` 轨迹里 `opportunities['protection']`
  `2 -> 2`。这与上面「+16」并不矛盾：审计重放只把冻结配置改成开，**历史轨迹里的 `plan`、
  `next_tools`、`next_arguments` 与执行记录仍是当时那一版**，而 `protection_check_selected` 的合法性
  要求这些字段与派生检查逐项对齐并真的被执行，事后改配置无法凭空补出执行记录。因此该口径只能
  证明「不回归」，无法证明「有增益」；增益要以候选池漏斗为准。

### 五之三、逐 step 引擎 A/B（同证据、同候选池，只切开关）

五之二的重放以「整轮最终结论」为单位，粒度太粗（一轮只在最后定稿一次）。更直接的口径是：拿
`runtime/**/mechanism_trace.json` 里 `model-*` 真实轨迹的**每一个 step**，用它当轮真实的
`behavior_context`（records / tool_execution_checks / target_resolution）与真实的
`hypothesis_tracking` 回灌 `decide_from_evidence`，只把 `investigation_config.derived_protection_check`
在 False / True 之间切换，其余一切不变。

结果（`.acp-step-ab.py`，只读、零模型调用）：

| 指标 | 数值 |
| --- | --- |
| 回灌 step 数 | 473 |
| 抛异常的 step | 0 |
| 决策发生变化（plan 或保护事件） | 36 |
| 其中**新获得保护核查**（off 无、on 有） | **9** |

9 个新增案例的真实形态（均为「模型给了有限预期、却没写具体查询」）：

- `核验 dependency_probe/downstream: http.status == 200`（原 plan 为空）
- `核验 dependency_probe/downstream: tcp == "failed"`
- `核验 dependency_probe/localapp: tcp == "failed"` / `== "ok"`
- `核验 processes/localapp: process_present == true`
- `核验 ports/2889: listening == false`（连续两步）

这才是「衍生检查是否真的会改变真实场次的调查动作」的直接答案：**会，473 个真实 step 里有 9 个
（约 1.9%）由此获得一条本来会丢失的鉴别核查**，且没有任何 step 因此丢掉原有计划或结论。

两句话概括：**改动对已发生的真实场次结论零影响（38/38 不变、审计不退化），对候选池净增 16 次
可调度保护检查，在 473 个真实 step 的引擎回灌中实际新增 9 次保护核查。**

剩余 50 个不可派生里，多数命中「已有该对象和参数的检查结果，再次采样须说明复核目的并关联原
证据」。若要让这类候选也进保护，需要生成带 `repeat_reason` / `repeat_evidence_ids` 的复核查询，
这会削弱「不能换句话重复检查」的既有约束，属于需要单独决策的口径变更，本轮**未做**。

## 六、验证

- 新增用例：`tests/test_investigation_mechanisms.py` 的
  `test_omitted_candidate_without_check_is_checked_only_when_derivation_is_on[True/False]`、
  `test_derived_check_is_not_used_when_the_candidate_already_has_one`、
  `test_derived_check_still_obeys_the_business_scope_boundary`；
  `tests/test_mechanism_behavior.py` 的
  `test_derived_check_selection_is_audited_as_a_real_protection_change[True/False]`、
  `test_derived_check_cannot_pass_audit_without_its_own_execution`。
  覆盖：开关开/关两态、候选已有检查时不覆盖、业务范围边界不被绕过、派生检查必须真被执行才算
  审计通过。
- `pytest tests/test_mechanism_behavior.py tests/test_investigation_mechanisms.py`：129 passed；
  新增 5 例单独跑为 5 passed。
- 全量：`3 failed, 2004 passed, 106 deselected, 955 errors`（改动前为 `3 failed, 1997 passed,
  955 errors`，+7 即本轮新增用例）。3 failed 与 955 errors 的成因见下，均与本次改动无关。
- 扩面回归（boundaries / concrete checks / decision contract / handoff / identity / four-group /
  strategy / configuration audit）：421 passed，68 errors 全部同一条环境错误。

## 七、环境限制（不是代码退化）

- 955 errors 全部是 `OSError: could not create numbered dir with prefix pytest- in
  C:\Users\Administrator\AppData\Local\Temp\...\pytest-of-Administrator after 10 tries`：
  本会话进程运行在 Low 完整性级别，pytest 以 `mode=0o700` 建临时目录后子项不可写。
  换 `--basetemp`、重定向 `$env:TEMP` 均无效。与代码无关，未擅自改 ACL。
- 3 failed 全部在 `tests/test_competing_hypothesis_fixture.py`，报
  `PermissionError: [WinError 5] ... runtime\competing-fixture-*`，同一环境根因。
- 前端 `npm test` 因沙箱禁止子进程 spawn（`[plugin externalize-deps] Error: spawn EPERM`）无法本地复验。
