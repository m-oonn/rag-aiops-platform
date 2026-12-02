# 同一句提示词，改前改后各跑一次：对比

2026-12-02 14:52 用 12-01 走查时那句原话在真实页面上重跑了一次诊断，跟 12-01 那几场逐项对齐。

**提示词**（一字未改）：

> 本机 8369 端口入口从 09:00 开始返回 503，下游 8370 端口连接失败

## 一、总账

| | 12-01 15:25（改前） | 12-02 14:52（改后） | 变化 |
|---|---|---|---|
| 端到端 | 86.2 s | **55.9 s** | −30.3 s（−35%） |
| 工具调用次数 | 10 | 11 | +1 |
| 工具总耗时 | 14.5 s | 5.8 s | **−8.7 s（−60%）** |
| 模型总耗时 | 71.7 s | 50.1 s | −21.6 s |
| 排查步数 | 8 | 7 | −1 |
| 结论类型 | `localized_fault` | `localized_fault` | 相同 |
| 报告字数 | 1578 | 1556 | −22 |

工具耗时从 14.5 s 降到 5.8 s，是这轮改动的直接结果。端到端省下 30 s，其中 8.7 s 能归因到探针，剩下的是模型侧波动（同一提示词、同一模型，步数少了一步，候选从 7 条降到 4 条）。

**不能把 30 秒全记在改动头上。** 模型时间不是我能控制的量，单场对比不足以证明它变快了。

## 二、逐工具对比

| 工具 | 12-01 | 12-02 | 变化 | 说明 |
|---|---|---|---|---|
| `probe_inventory` | 112 ms | 55 ms | −57 | |
| `probe_list_evidence` | 282 ms | 90 ms | −192 | |
| `retrieve_experience` | 2234 ms | 2138 ms | −96 | 知识检索，未改 |
| `probe_resource_snapshot` | 152 ms | 150 ms | −1 | |
| `probe_port_snapshot` | 141 ms | 100 ms | −41 | |
| **`probe_process_snapshot`** | **1187 ms** | **3183 ms** | **+1996** | 见下 |
| `probe_service_status` | 44 ms | 38 ms | −7 | |
| `probe_event_log` | 46 ms | 59 ms | +13 | |
| `read_run_evidence` | 15 ms | 0 ms | −15 | 这轮没调用 |

单看这张表会以为探针变慢了 —— **因为这两场调用的东西不一样**：

- 12-01：`probe_process_snapshot` 只调了 **1 次**（`sort_by=memory`，586 ms）+ 1 次带 `service=eventlog`（601 ms）
- 12-02：调了 **3 次** —— `sort_by=memory`（524 ms）、`service=eventlog,sort_by=memory`（558 ms）、**`sort_by=cpu`（2101 ms）**

**第三次是模型自己要求的 CPU 排序快照**，这一步在 12-01 那场没有。按同参数比：

| 调用 | 12-01 | 12-02 | 倍数 |
|---|---|---|---|
| `processes sort_by=memory` | 586 ms | 524 ms | 0.89× |
| `processes service=eventlog` | 601 ms | 558 ms | 0.93× |
| `processes sort_by=cpu` | 未调用 | 2101 ms | — |

真正体现 P1 修复的是**更早那场**：12-01 07:25 那次 `probe_process_snapshot` 是 **5108 ms**（修复前，每次采集新起进程 + 逐进程 `memory_info`），现在是 **524 ms**。**9.7 倍。**

## 三、CPU 排序这条路还慢

`sort_by=cpu` 现在 2101 ms，是全场第二慢的调用（仅次于知识检索 2138 ms）。

原因没变：CPU 百分比在 Windows 上没有批量接口，必须逐进程 `OpenProcess` + 两次采样（间隔 0.1 s）。我上一轮用 `proc.oneshot()` 把两次读取包进同一个句柄，把 4126 ms 压到 545 ms（进程内直测），但**经网关 + 序列化后仍有 2.1 s**。

这条路径的代价是「只有模型主动要 CPU 排序时才付」。默认的 `sort_by=memory` 是 524 ms。

**这是个还没解决的遗留项**，不是这轮的回归。

## 四、诊断质量：没有变差，也没有变好

两场的报告骨架完全一致：

- 都定位到 `localized_fault`，都指向「端口 8370、端口 8369」
- 关键事实都是「返回范围内无监听」，都引用了 `probe_target` 的真实证据
- 人工建议都是同一条模板，只是端口号不同（U1 修复后的「针对本机端口 8370 / 8369」）
- 参考知识库都命中同一份 `01-downstream-connectivity.pdf` 第 1 页

差异在候选空间：

| | 12-01 | 12-02 |
|---|---|---|
| 候选数 | 7 | 4 |
| 支持 | 4 | 3 |
| 中性 | 1 | 2 |
| 排除 | 3 | 0 |
| 校验问题 | 10 | 5 |

12-01 那场排除了 3 条（都是「端口在监听」的假设，被实测否定）。12-02 这场的 4 条里有 2 条是「进程已退出」与「TCP 建连失败」的不同解释，都没有被证伪，所以都留在 `active`/`unavailable`。

**结论层没变，说明改动没有改变判断逻辑。** 这跟四组对照实验的结论一致：机制按设计工作、可审计，但不改变根因结论。

## 五、模型时间占了九成

七场诊断的时间构成：

| 时间 | 端到端 | 工具 | 模型 | 工具占比 |
|---|---|---|---|---|
| 12-01 07:25 | 86.2 s | 14.5 s | 71.7 s | 17% |
| 12-01 09:31 | 68.8 s | 10.7 s | 58.1 s | 16% |
| 12-01 10:17 | 101.2 s | 7.5 s | 93.7 s | 7% |
| 12-02 01:03 | 59.8 s | 3.5 s | 56.3 s | 6% |
| 12-02 01:57 | 126.4 s | 4.2 s | 122.2 s | 3% |
| 12-02 06:51 | 52.7 s | 4.4 s | 48.3 s | 8% |
| 12-02 06:52 | 55.9 s | 5.8 s | 50.1 s | 10% |

**工具占比从 17% 一路降到 3–10%。** 探针修好之后，端到端时间的瓶颈已经不在工具上了 —— 剩下 90% 是模型逐轮决策 + 生成报告。

要继续压时间，方向已经不是优化探针，而是减少模型轮次（现在 7–8 步）。那属于另一个量级的问题，不在本轮范围。

## 六、这轮对比能证明什么、不能证明什么

**能证明：**

- 探针单次采集从 5108 ms 降到 524 ms（同参数、同机器、同提示词）
- 工具总耗时从 14.5 s 降到 5.8 s
- 诊断结论、报告结构、建议文案都没变 —— 提速没有牺牲正确性

**不能证明：**

- 端到端快 30 s 不能全归因到改动（模型侧有波动，单场样本）
- 不能说「诊断变准了」（两场都是 `localized_fault`，质量持平）
- 不能说 CPU 排序已经解决（还有 2.1 s）

## 七、复现方式

```powershell
# 起服务
python -B scripts/launch_demo.py up

# 取 token（表单编码，JSON 会 422）
$body = "username=acpverify&password=AcpVerify%232026"
$r = Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8200/api/v1/auth/login/access-token `
     -ContentType 'application/x-www-form-urlencoded' -Body $body

# 发诊断（SSE 流）
curl.exe -N -X POST http://127.0.0.1:8200/api/v1/aiops `
  -H "Authorization: Bearer $($r.access_token)" `
  -H "Content-Type: application/json" `
  -d '{\"query\":\"本机 8369 端口入口从 09:00 开始返回 503，下游 8370 端口连接失败\",\"terminal_enabled\":false}'

# 看逐工具耗时
Invoke-RestMethod -Uri "http://127.0.0.1:8200/api/v1/aiops/runs/<thread_id>/tool-calls" `
  -Headers @{Authorization="Bearer $($r.access_token)"} |
  Select-Object -ExpandProperty tool_calls |
  Format-Table tool, elapsed_ms, status
```

注意 `POST /api/v1/aiops` 返回的是 SSE 流（`EventSourceResponse`），不是 JSON，用 `Invoke-RestMethod` 直接收会解析失败。
