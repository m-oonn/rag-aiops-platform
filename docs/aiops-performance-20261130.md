# AIOps 诊断耗时分解与性能补充（2026-11-30）

本文补齐论文第五章「（五）运行开销」缺的一项：原来只有每批的总耗时，没有说明时间花在哪里。做法是把 9 场真实诊断的运行库与账本逐场拆成「模型调用 / 工具执行 / 其它编排」三段，并据此定位并修掉了一处真实的工具耗时浪费。

**所有数字都来自既有运行目录，本文不产生新的模型调用、不产生费用。**

## 一、口径

- 数据源：每场运行目录下的 `product/runs.sqlite`（`aiops_runs` 的 `created_at`→`updated_at` 当墙钟，`aiops_tool_calls` 的 `elapsed_ms` 当工具耗时）与 `product-model/cost.json`（逐条模型请求的 `elapsed_ms`、token、预留金额）。用 `product-model/run-budget.json` 的 `inherited_requests` 切出「本轮新增请求」。
- 统计脚本：`scripts/summarize_run_timings.py`（只读、零模型调用）。用法：

  ```
  .\.venv\Scripts\python.exe scripts\summarize_run_timings.py runtime\<目录> [runtime\<目录> ...] --output runtime\run-timings-20261130.json
  ```

- 三个字段的定义：
  - **模型耗时** = 本轮新增请求的 `elapsed_ms` 之和，即从发出到收到完整响应的墙钟。
  - **工具耗时** = `aiops_tool_calls.elapsed_ms` 之和，即 Probe/MCP 工具自身的执行时间。
  - **未归因** = 墙钟 − 模型耗时 − 工具耗时，包含编排、证据落库与哈希校验、报告组装、SSE 推送等。
- 已知限制：`aiops_runs` 只保留最新一行，同一目录跑过多场时以最后一场为准；墙钟以秒级时间戳计算，存在 1 秒量级误差。

## 二、9 场真实运行的三段分解

| 运行目录 | 墙钟(s) | 模型(s) | 占比 | 工具(s) | 占比 | 未归因(s) | 模型调用 | 工具调用 | 预留(元) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| aiops-acceptance-20261130-normal-paid2 | 119.7 | 102.8 | 85.9% | 3.7 | 3.1% | 13.2 | 18 | 19 | 0.969006 |
| aiops-acceptance-20261130-endpoint-paid | 91.4 | 74.6 | 81.6% | 8.0 | 8.7% | 8.9 | 11 | 15 | 0.582884 |
| aiops-acceptance-20261130-stopped-paid | 63.2 | 47.8 | 75.6% | 11.5 | 18.2% | 3.9 | 8 | 17 | 0.355992 |
| aiops-dashscope-20261124-normal | 79.0 | 70.1 | 88.8% | 3.2 | 4.1% | 5.6 | 14 | 15 | 0.776310 |
| aiops-dashscope-20261124-endpoint | 89.3 | 76.1 | 85.2% | 7.7 | 8.6% | 5.5 | 12 | 14 | 0.677194 |
| aiops-frontend-live-20261125-normal-a | 183.5 | 171.5 | 93.5% | 3.4 | 1.9% | 8.6 | 16 | 17 | 0.841836 |
| aiops-frontend-live-20261125-normal-b | 133.8 | 124.7 | 93.2% | 3.4 | 2.5% | 5.8 | 12 | 15 | 0.630802 |
| aiops-frontend-live-20261125-normal-d | 491.5 | 457.2 | 93.0% | 6.0 | 1.2% | 28.4 | 30 | 26 | 2.575558 |
| aiops-frontend-live-20261125-normal-e | 64.5 | 52.2 | 81.0% | 3.6 | 5.6% | 8.6 | 11 | 14 | 0.502356 |
| **合计 / 加权** | **1316.0** | **1177.0** | **89.4%** | **50.4** | **3.8%** | **88.5** | **132** | **152** | **7.911938** |

三条可以直接写进论文的结论：

1. **模型调用是绝对主项**，占墙钟 75.6%–93.5%，加权 89.4%。优化本地代码的空间上限就是剩下的 10.6%。
2. **工具执行只占 3.8%**（合计 50.4 秒 / 152 次调用，均值 332 ms）。此前文档里「工具耗时之和每场 492–585 ms」的口径只统计了单轮，本次是全链路累计。
3. **未归因 88.5 秒（6.7%）**是第三大块，单场 3.9–28.4 秒；`normal-d` 的 28.4 秒值得单独看，该场 30 次模型调用、491.5 秒墙钟，是唯一一场因模型侧超时反复重试的场次。

## 三、工具侧：一个真实的耗时浪费

按工具名聚合 152 次调用：

| 工具 | 次数 | 合计(ms) | 均值(ms) | 最大(ms) |
| --- | ---: | ---: | ---: | ---: |
| probe_dependency_probe | 34 | 25605 | 753 | **4272** |
| probe_process_snapshot | 29 | 8165 | 282 | 334 |
| probe_port_snapshot | 29 | 5516 | 190 | 224 |
| probe_inventory | 12 | 3448 | 287 | 490 |
| probe_text_log | 17 | 3229 | 190 | 233 |
| probe_service_status | 12 | 2133 | 178 | 211 |
| probe_config_snapshot | 9 | 2016 | 224 | 505 |
| probe_resource_snapshot | 1 | 288 | 288 | 288 |
| retrieve_experience | 9 | 44 | 5 | 7 |
| **合计** | **152** | **50444** | **332** | — |

基线工具耗时都在 170–330 ms 这个量级，**唯一的异常是 `probe_dependency_probe` 的 4.2 秒**。全库查询 `elapsed_ms >= 1000` 只有 4 条，全部是它：

| 运行目录 | 耗时(ms) | TCP | HTTP |
| --- | ---: | --- | --- |
| aiops-acceptance-20261130-endpoint-paid | 4271.6 | failed | `{"error": "URLError"}` |
| aiops-acceptance-20261130-stopped-paid | 4268.0 | failed | `{"error": "URLError"}` |
| aiops-acceptance-20261130-stopped-paid | 4246.0 | failed | `{"error": "URLError"}` |
| aiops-dashscope-20261124-endpoint | 4267.7 | failed | `{"error": "URLError"}` |

合计 17.05 秒，占全部工具耗时的 33.8%，而这四次探测拿到的信息是**同一个**「连不上」。

### 根因

`dependency_probe()`（`src/probe/windows/collector.py:355`）先做 TCP 探测，再无条件做 HTTP 探测：

- TCP：`socket.create_connection((host, port), timeout=3)`。Windows 上对**本机关闭端口**的拒绝稳定在约 **2026 ms**（实测 2025.9 / 2032.0 / 2025.8 ms；`connect_ex` 也 2013 ms）。这不是超时设置的问题——超时 3 秒但拒绝在 2 秒就返回了。
- HTTP：TCP 已经失败，却仍然对同一个不可达端点发 `build_opener(...).open(req, timeout=http_timeout_seconds)`，又花约 **2035 ms** 拿到 `URLError`。
- 两者串行 ≈ **4.06 秒**，工具整体记 4.2 秒。

TCP 已经明确拒绝连接，后续 HTTP 探测在物理上不可能成功，这次探测只是把同一个失败又等了一遍。

### 修复

`src/probe/windows/collector.py:372-378`：TCP 失败时跳过 HTTP，并保留 `http` 键为 `{"skipped": "tcp failed"}`，让下游摘要与状态判定保持原有形状。

```python
if cfg.health_scheme and result["tcp"] == "failed":
    # A refused TCP connect already proves the endpoint cannot answer
    # HTTP; probing it again only repeats the same failure at full
    # timeout cost.  Keep the key so summaries and status stay stable.
    result["http"] = {"skipped": "tcp failed"}
elif cfg.health_scheme:
    ...
```

配套两处摘要渲染（`src/agent/aiops/strategies/investigation.py`）：`_evidence_summaries()` 增加 `HTTP not probed (tcp failed)`，另一处 dependency_probe 摘要增加 `未探测（tcp failed）`。两处都只在 `http.skipped` 存在时生效，原有 `http.error` / `http.status` 分支一字未动。

### 效果

用 `runtime/aiops-acceptance-20261130-stopped-paid/config.toml` 的真实配置（4 个依赖端口全部关闭）实测：

| 指标 | 改前 | 改后 |
| --- | ---: | ---: |
| 单次 `dependency_probe` | ~4060 ms | **2023–2033 ms** |
| stopped 场两次探测 | 4268 + 4246 ms | ~4050 ms（省约 4.4 s） |
| 该场墙钟 63.2 s | — | 约 −7% |
| endpoint 场一次探测 | 4271.6 ms | ~2030 ms（省约 2.2 s） |

按 9 场口径，这 4 次慢探测合计可从 17.05 秒压到约 8.5 秒。**注意：剩下这 2 秒是 Windows 对关闭端口的 TCP 拒绝本身的耗时**，与超时参数无关（实测 `timeout=1` 时降到 1006 ms、`timeout=0.5` 时 503 ms）。若要继续压缩，需要单独决定是否把 connect 超时从 3 秒改成 1 秒，这会影响慢速网络下的误判，本轮没有动。

## 四、模型侧：上下文增长与缓存命中

模型调用是主项，所以真正影响墙钟的是 token 数、缓存命中与上下文增长。三场 11-30 真实诊断的 37 次调用：

| 场次 | 调用 | prompt 合计 | 均值 | 最大 | completion 均值 | 缓存命中 | 耗时均值 | 中位 | 最大 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| normal-paid2 | 18 | 403943 | 22441 | 33042 | 1119 | 36.4% | 5710 ms | 6076 ms | 10224 ms |
| endpoint-paid | 11 | 236394 | 21490 | 33744 | 1251 | 19.7% | 6779 ms | 6742 ms | 11411 ms |
| stopped-paid | 8 | 144972 | 18122 | 35818 | 1032 | 19.3% | 5979 ms | 5981 ms | 12411 ms |

- **`corr(prompt_tokens, elapsed_ms) = 0.781`**（normal 0.701 / endpoint 0.825 / stopped 0.912）。单次调用耗时几乎完全由输入长度决定，输出只有 1000 token 出头。
- **上下文是从约 4100 token 涨到 33000–36000 token 的**（首轮到末轮 5.8–8.7 倍）。这不是异常，是「每轮把已有证据重新发给模型」这一设计的必然结果，但它是耗时的第一驱动。
- **`response_headers_ms ≈ elapsed_ms`（差 <1 ms）**，说明时间全花在服务端首字节之前，本地没有可优化的解析/序列化开销。
- **缓存命中率 19.3%–36.4%，逐轮在 0%–95.7% 之间剧烈波动**。命中高的一轮单次只要 5 秒左右，命中 0 的一轮要 11–12 秒。

### 为什么缓存命中率不稳

把 `product-model/model-inputs/*.json` 的 `messages` 逐轮对比（normal-paid2 的 18 个请求）：

| 相邻两轮 | 公共前缀消息数 | 说明 |
| --- | ---: | --- |
| 1407→1408 | 0 | 首轮→第二轮，前缀完全重建 |
| 1408→1409 | 2 | |
| 1409→1410 | 7 | |
| 1410→1411 | 0 | **从「步骤执行者」prompt 切到「自主调查者」prompt** |
| 1412→1413 | 1 | |
| 1413→1424 之间多次 | 1 | 证据索引重排 |

三种 system prompt 互不相同：规划者 10097 字符、步骤执行者 4813 字符、自主调查者 9960 字符。而在自主调查阶段（1411–1424）system 稳定为 9960 字符，**前缀仍被破坏的来源是 user 消息里的「原始证据索引」JSON**——它随每轮新增证据重新序列化，键序与内容一变，公共前缀就从 16k 字符掉到 5k 字符。

最高的一轮（1420→1421）公共前缀 16622/50092 字符（33.2%），正好对应一次未经重排的连续调用；其余多在 5168 字符（约 10%）。

**这一项本轮没有改。** 可行的方向是给证据索引固定排序键（按 `evidence_id` 或 `collected_at` 排序）并只追加不重排，让前缀稳定；但它会改动模型输入结构，属于需要单独立项与重新跑真实场次验证的变更，不适合放进这次「补数据」的范围。

## 五、能写进论文的结论与边界

可以宣称：

1. 全链路 9 场真实诊断，模型调用占墙钟 **89.4%**，工具执行占 **3.8%**，未归因占 **6.7%**。这回答了「时间花在哪」。
2. 工具侧唯一超过 1 秒的调用是「对本机已关闭端口的依赖探测」，被重复探测了两次（TCP + HTTP），单次 4.2 秒；已在 `dependency_probe` 里跳过无意义的 HTTP 探测，单次降到约 2.03 秒，无需付费即可验证。
3. 模型耗时与输入 token 数强相关（r = 0.781），上下文在单场内增长 5.8–8.7 倍，耗时全部发生在服务端首字节之前。
4. 缓存命中率的波动可由 prompt 前缀被重排解释（证据索引 JSON 每轮重新序列化），不是供应商侧问题。

不能宣称：

- **本文不能证明任何「性能提升」对诊断正确率或机制收益有帮助**。它只说明时间花在哪里、以及一处无效等待被消除。
- 优化后的 2.03 秒没有在真实付费场次里复跑验证，只在本机用同一份真实配置做了对照实测。要写进论文的「效果」栏，需要一场新的真实诊断。
- 9 场样本里只有 3 场是 11-30 的三场景验收，其余 6 场来自 11-24/11-25，模型与配置不完全一致（11-25 部分场次用 aliyun flash，11-24 用 dashscope）。**跨场比较只能看结构比例，不能把绝对秒数当同一分布。**
- 「未归因」是差集，不排除其中含有未被 `aiops_tool_calls` 记录的本地耗时。

## 六、复现方式

```
# 1) 重算 9 场分解（零模型调用）
.\.venv\Scripts\python.exe scripts\summarize_run_timings.py `
  runtime\aiops-acceptance-20261130-normal-paid2 `
  runtime\aiops-acceptance-20261130-endpoint-paid `
  runtime\aiops-acceptance-20261130-stopped-paid `
  runtime\aiops-dashscope-20261124-normal `
  runtime\aiops-dashscope-20261124-endpoint `
  runtime\aiops-frontend-live-20261125-normal-a `
  runtime\aiops-frontend-live-20261125-normal-b `
  runtime\aiops-frontend-live-20261125-normal-d `
  runtime\aiops-frontend-live-20261125-normal-e `
  --output runtime\run-timings-20261130.json

# 2) 验证「TCP 失败跳过 HTTP」的单测
.\.venv\Scripts\python.exe -m pytest -q tests\test_windows_probe_collector.py tests\test_aiops_events.py
```

原始汇总数据：`runtime/run-timings-20261130.json`（9 条记录，含每场 `tool_calls_by_name` 与 `tool_ms_by_step`）。
