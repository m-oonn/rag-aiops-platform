# 假设保护与矛盾改向：形式化定义与逻辑一致性

日期：2026-12-01
用途：为论文正文提供可直接引用的机制定义，并说明两条机制为何不是并列开关、而是同一条判据的两端。
所有符号与判据均对应实现代码，行号以提交 `d9fff08` 为准。

## 一、机制的适用对象

诊断过程中，系统持有一个候选假设集合。每个候选假设由两部分组成：

- **文字解释** `e`：模型对故障成因的自然语言描述；
- **有限现场预期** `c`：一个可被单次现场取值判定真伪的原子命题。

`c` 的合法形态由白名单约束，写作 `c = (op, obj, f, v)`，其中 `op` 为观测操作（`dependency_probe` /
`services` / `ports` / `processes` / `text_logs`），`obj` 为业务对象，`f` 为字段，`v` 为期望取值。
标准语句由引擎统一生成：

```
statement(c) = f"{op}/{obj}: {f} == {json.dumps(v, ensure_ascii=False)}"
```

这一层设计决定了机制的适用边界：**机制检验的永远是一个有限命题，而不是一段文字所暗示的因果关系。**
代码注释对此有明示（`src/agent/aiops/strategies/investigation.py:2210`）：
「A matched predicate supports an observation, never a free-text causal claim.」

## 二、定义 1：预期绑定（condition binding）

候选假设 `h` 称其**预期已绑定**，当且仅当：

```
bound(h) ⟺ legal(c_h) ∧ obj(c_h) ≠ ε ∧ normalize(e_h) = statement(c_h)
```

其中 `legal(·)` 为第一节的白名单校验，`normalize(·)` 为去首尾空白。

即：文字解释必须**逐字等于**由该预期生成的标准语句。这不是格式洁癖，而是排除「模型用一段
看似合理、实则无法判定真伪的话，冒充一个可检验的预期」。未绑定的候选仍可存在于候选集中，
但不具备进入保护的资格。

实现：`_condition_bound`（`investigation.py:1654`）。

## 三、定义 2：鉴别检查的可执行性

候选 `h` 携带一个检查 `k`（可为空），`k` 描述「下一步要采集什么」。`k` 称**可执行**，当且仅当
依次通过下列闸门而未被拒绝：

| 序 | 闸门 | 拒绝条件（摘要） |
| --- | --- | --- |
| 1 | 条件合法性 | `c` 非法或 `obj` 为空 |
| 2 | 工具目录 | 无 `investigation_tools`，或工具不在可用目录 |
| 3 | 字段完整性 | `next_check` 为空，或缺 `discriminating_question` / `expected_observation` |
| 4 | 已执行去重 | 该检查文本命中历史步骤且已有同参数结果（`completed_check_error`） |
| 5 | 参数与业务范围 | 伪造工具名、参数与工具不匹配、端口/服务/依赖不在本次业务登记范围（`arguments_error`） |
| 6 | 重复采样 | 同参数查询近期已成功且未说明复核目的（`progress_error` / `_repeated_probe_check_error`） |

实现：`_candidate_check_rejection`（`investigation.py:2080`）及其调用的
`completed_check_error` / `arguments_error` / `progress_error`（`src/agent/aiops/probe_checks.py`）。

**关键补充（本轮改动）**：若 `h` 未携带 `k` 但其预期 `c` 合法，引擎按 `c` 派生出唯一一条单工具
检查，再让它通过上述全部闸门；派生结果不写回候选本身。

实现：`derived_candidate_check`（`investigation.py:2134`）、`_candidate_check`（`investigation.py:2167`）。

## 四、定义 3：保护资格

设第 `t` 步，候选 `h` 出生步为 `b_h`，保护窗口为 `W`（默认 2 个已完成执行步）。`h` 在第 `t` 步
**具备保护资格**，当且仅当下列条件同时成立：

```
eligible(h, t) ⟺
    (1) H = 保护开关为真
  ∧ (2) t − b_h < W                                    保护窗口内
  ∧ (3) relation_h ≠ contradict                         未被现场证据反驳
  ∧ (4) status_h ∉ {excluded, unavailable, dropped}     未被排除或不可用
  ∧ (5) bound(h)                                        预期已绑定（定义 1）
  ∧ (6) executable(k_h)                                 鉴别检查可执行（定义 2）
  ∧ (7) identity_issues = ∅                             本轮无身份冲突
```

达成资格时系统置 `status = protected` 并记录事件 `hypothesis_protected`；窗口到期记
`protection_expired`，若该步仍未出现在模型提议中则置 `dropped`。

实现：`investigation.py:2333-2350`；审计侧同构复算见 `scripts/mechanism_behavior.py:343-353`。

**第 (6) 条是机制的边界，也是机制的定义。** 没有可执行鉴别检查的候选不被保护，因为「无法检验」
不等于「值得保留」；保护它的结果是让它无限期占位而不产生任何信息。

## 五、定义 4：矛盾改向资格

设旧领先候选 `L` 在第 `t` 步的预期被新采集的现场证据反驳（存在 `fresh` 观测使取值与 `v_L`
类型不同或值不等）。替代候选 `h'` 具备改向资格，当且仅当：

```
redirect(h', t) ⟺
    (1) 矛盾触发开关为真
  ∧ (2) h' ≠ L
  ∧ (3) status_{h'} ∈ {active, protected}
  ∧ (4) relation_{h'} ≠ contradict
  ∧ (5) bound(h')
  ∧ (6) executable(k_{h'})
```

若不存在满足条件的 `h'`，且引擎的兜底候选构造也失败，则记 `contradiction_blocked` 并停止，
理由为「原领先候选的现场预期被反驳，但没有可执行的替代鉴别检查」。

实现：`investigation.py:2360-2395`。

## 六、两条机制的逻辑一致性

两条机制表面并列，实为**同一条判据在证据状态变化时的两个方向**：

| | 触发条件 | 判据核心 | 拒绝条件 |
| --- | --- | --- | --- |
| 假设保护 | 候选被遗漏／排除依据不足，证据尚不充分 | `bound ∧ executable` | 无可执行检查 → 不保护，转 `dropped` |
| 矛盾改向 | 领先候选被现场证据直接反驳 | `反驳 ∧ bound ∧ executable` | 无可靠矛盾 → 不改向；无替代检查 → 停止 |

共同的不变量可表述为一句话：

> **系统的每一次保留与每一次改向，都必须能追溯到一条有限预期和一次现场取值；不存在仅凭文字
> 而发生的动作。**

这条不变量同时约束两端：保护侧不因「解释听起来合理」而保留，改向侧不因「新说法听起来更好」
而切换。因此机制的严格性不是实现缺陷，而是**可审计性的前提**——审计脚本能够对每一步复算
`eligible` 与 `redirect`，正是因为两者都只依赖可复现的有限对象。

## 七、「淘汰」的两种形态与机制的真实贡献

真实运行中，候选离开候选集有两条路径：

1. **显式否决**：模型给出反证或状态置 `excluded`。有记录，可审计。
2. **静默遗漏**：模型给出有限预期但未写具体查询，候选无法被检验，于窗口到期后置 `dropped`。
   仅留下一条 `protection_expired`，不产生任何调查动作。

历史上第二条路径占据主导：真实 `model-*` 轨迹的 146 个窗口内候选里，自带检查即可调度的 80 个，
其余 66 个中仅 7 个完全无检查、59 个自带检查但被闸门拒绝；两者合计，派生检查可挽回 16 个，
剩余 50 个的拒因是「同参数查询已跑过」或「端口不在业务登记范围」——都不是候选本身错误。

因此本机制的真实贡献应表述为：**覆盖「静默遗漏」这一类淘汰，使一个假设不会因为表达缺失而非
实质原因被丢弃。** 这不是补丁，而是把一类原本不可观测的失败模式纳入可审计范围。

## 八、正确性与有效性的区分

本节用于避免论文中出现无法支撑的因果结论。

**已证实的（机制正确性）**：

- 保护判据的六个条件在真实轨迹上逐层可复算，漏斗损失可归因到具体闸门而非黑箱。
- 历史上「保护机会为零」的原因已定位：绝大多数候选在 `executable` 一层被正确的闸门拒绝
  （583 次「此前已执行」拒绝中 582 次为同参数查询确实已跑过）。
- 派生检查使真实候选池中可调度鉴别检查由 80 增至 96；在 473 个真实决策步骤的引擎回灌中，
  9 步因此获得原本会丢失的鉴别核查。
- 对 38 轮真实付费场次整轮重放，开关开／关结论完全一致（24 `confirmed_cause` /
  12 `localized_fault` / 2 `unlocated`），机制不改变既有结论。

**未证实的（机制有效性）**：

- 机制对诊断准确率、定位层级、请求成本的影响，需要「全关／仅保护／仅矛盾／全开」四组对照
  实验在同一模型、同一场景、同一预算下比较才有结论。

  该实验已于 2026-12-02 完成（`docs/four-group-comparison-20261202.md`）：八场审计全绿、
  根因码与场景一致，但假设保护仍为零机会、矛盾改向机会兑现率 3/7，
  唯一一例定位层级差异无法归因于机制。**结论是不支持「机制提升准确率或定位层级」。**

论文表述建议：机制正确性作为「机制按设计工作且可审计」的证据给出；机制有效性留给对照实验章节。

## 九、可复现线索

- 代码：`investigation.py` 的 `_condition_bound` / `derived_candidate_check` / `_candidate_check` /
  `_candidate_check_rejection` / `_apply_investigation_mechanisms`。
- 审计：`scripts/mechanism_behavior.py` 的 `_audit_behavior`，与引擎同构复算 `eligible`。
- 取证记录：`docs/aiops-protection-opportunity-20261201.md`（漏斗、反事实、环境限制）。
- 提交：`39c5333`（实现）、`d9fff08`（证据补充）。
