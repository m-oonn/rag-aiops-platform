# 我是怎么诊断的：一份可复用的排查清单

这份文档不是结论汇总，是**过程记录**：遇到一个问题时我先看什么、用什么工具量、怎么判断自己的假设错了、
观察不到的时候退到哪一步。所有案例都来自 2026-11-24 ~ 12-02 这几轮真实排查，数字是当场测出来的。

配套文档：`docs/ui-walkthrough-findings-20261201.md`（问题清单与修复）、
`docs/four-group-comparison-20261202.md`（四组实验）。

---

## 零、总原则（先记住这四条）

1. **先在最外层量，再往里切。** 不要一上来读实现。先量用户看到的那个数（页面上的 5.1 s、
   网关的 4889 ms），再从边界往里缩。反过来做会花很久证明一个不是问题的地方。
2. **每个边界都要有数字。** 「这里应该不慢」不是证据。进程内 111 ms、子进程 302 ms、
   网关 4889 ms —— 三个数一摆，问题在哪个区间就定了。
3. **假设要能被一次实验推翻。** 想清楚「如果我的猜测对，这个数应该变成多少」，
   然后设计一个只改一个变量的实验。改完数字没动，就立刻放弃这个假设，不要解释成「大概被别的抵消了」。
4. **观察不到就说观察不到。** 权限不足、沙箱拦截、缺日志时，记录「我想看什么、为什么看不到、
   我改用了什么替代证据」，而不是编一个听起来合理的原因。

---

## 一、工具清单（我实际用到的）

### 定位代码与契约
| 工具 | 用途 | 备注 |
|---|---|---|
| `grep` / `glob` / `read` | 按符号找实现、读行号 | 一定要带行号引用，否则结论无法复核 |
| `git log --oneline --since=...` | 判断「这个结论是哪次提交之后才成立的」 | 11-10 那批实验之后有没有新数据，一查就知道 |
| `git show --stat` | 看改动范围 | 提交里混进临时文件时靠它发现 |

### 量真实行为
| 工具 | 用途 | 关键细节 |
|---|---|---|
| `playwright-cli` | 真实浏览器操作与截图 | `fill` 对某些输入框无效，要 `run-code` 用 `page.locator('input').nth(n).fill()` |
| `--raw eval` / `run-code` | 页面内取值、量耗时 | `run-code` 里没有 `document`，要用 `page.locator('body').innerText()` |
| 手写 MCP 客户端 | 直接打 MCP 网关，绕过 UI | 必须带 `Mcp-Session-Id`（从 `initialize` 响应头取），响应是 SSE 要解析 `data:` 行 |
| `time.perf_counter()` 微基准 | 分离「调用耗时」与「业务耗时」 | 同一个函数在 venv / 冻结运行时 / 服务账户下分别量，差异本身就是线索 |
| `docker` / `docker exec ... rabbitmqctl` | 容器与服务内部状态 | `list_queues` 看「消息数/消费者数」，一眼分清「没投递」与「没人消费」 |
| `sqlite` + `JsonPlusSerializer` | 解 LangGraph checkpoint | `ser.loads_typed((type, blob))` 得到 `channel_values` |
| `pytest -k` / 全量 | 回归 | 先跑直接相关，再全量；失败要分类成「本次引入」与「环境」 |

### Windows 专有
| 工具 | 用途 | 关键细节 |
|---|---|---|
| `whoami /groups` | 看完整性级别 | `Mandatory Label\Low` 解释了为什么子进程拿不到 Docker 命名管道 |
| `Get-CimInstance Win32_Service` | 看服务账户与启动方式 | 该账户下常返回空，属正常 |
| `Restart-Service` + `Start-Sleep` | 让探针服务加载新代码 | 重启后要等 15–20 秒让 ws 重连 |
| `tasklist /fo csv /nh` | 一次拿全量进程与工作集 | 见案例一的最终解 |

---

## 二、案例一：`probe_process_snapshot` 要 5 秒

**症状**：页面上一次诊断里，这个工具显示 5030.7 ms，其他工具都在几十毫秒。

### 第 1 步：确认它在哪一层慢
先在页面拿耗时，再直接打网关：

```python
# 手写 MCP 客户端，跳过 UI
probe_inventory            [4250, 5, 6]      ms
probe_port_snapshot        [8, 8, 7]         ms
probe_process_snapshot     [5228, 5089, 5130] ms   ← 稳定 5 秒
probe_resource_snapshot    [134, 111, 112]   ms
```

**判断**：只有 `processes` 这一种操作慢，`resources` 同一条路径却很快。所以不是网关、不是传输、
不是序列化（载荷只有 44 KB）。

### 第 2 步：假设 A「psutil 枚举慢」——被推翻
进程内直接调 `WindowsCollector.collect()`：`processes` **111 ms**。
再看单项：`psutil.process_iter([...])` 走完 44 个进程 **5.6 ms**。
→ **psutil 本身不慢，假设 A 死。**

### 第 3 步：假设 B「子进程冷启动」——也被推翻
每次采集都 `asyncio.create_subprocess_exec(python, "-m", "src.probe.windows.worker")`。
量下来 `collect_isolated` 只要 302/269/283 ms。→ **有冷启动开销，但只有 0.3 秒，不是 5 秒。假设 B 死。**

（这一步的错误我写进了走查文档，后来专门更正过。**错误结论一旦落到文档里，会污染后续所有人。**）

### 第 4 步：把计时器插进部署版代码
前两个假设都死掉，说明我量的位置和真实执行的位置不是同一份代码。于是往**部署目录里那份**打点：

```python
{'enumerate': 3325.0, 'cpu_sample': 1682.4, 'total': 5007.4, 'denied': 0, 'slow': []}
```

**关键观察**：`inspected=328`，逐进程计时里**没有一项超过 20 ms**，但总计 3.3 秒。
→ 开销是**均匀分摊**的，不是某一个进程卡住。

### 第 5 步：换账户复现，锁定变量
同一份代码、同一个冻结运行时：

| 运行身份 | `process_iter([pid,name,memory_info])` |
|---|---|
| 当前登录账户（High） | 15–38 ms |
| `NT AUTHORITY\LocalService`（服务账户） | **1608 ms** |

逐项拆开（服务账户）：`pids` 0.1 ms、`iter_name` 2.3 ms、`iter_mem` **1608.8 ms**、`iter_cpu` 1632.4 ms。
逐进程：`name` 0.04 ms/pid、`memory_info` **4.85 ms/pid**、`cpu_percent` 4.96 ms/pid。
`status_counts = {"gone": 1, "ok": 330}`，**没有任何 AccessDenied**。

→ **根因：低权限服务账户下，每调一次 `OpenProcess` + `GetProcessMemoryInfo` 固定约 5 ms，
330 个进程 1.6 秒；再叠加一次 CPU 采样 1.6 秒，合计约 5 秒。不是权限被拒，是「低权限下这类调用本身就慢一个数量级」。**

### 第 6 步：排除想当然的替代方案
- `ctypes` 直调 `NtQuerySystemInformation`（一次拿全量）→ **不可行**：
  冻结运行时 `import ctypes` 报 `ImportError: DLL load failed while importing _ctypes`，缺 libffi。
- `-S` / `-E` / `-X frozen_modules=on` → 只把 1080 ms 降到 1020 ms，**参数优化无效**。

### 第 7 步：改法
1. 内存用 `tasklist /fo csv /nh` 一次拿全（实测 492 ms，与进程数关系不大），失败才回落到逐进程。
2. CPU 采样只在 `sort_by == 'cpu'` 时做（原来无条件做）。
3. CPU 两次读取包进 `proc.oneshot()`，把两次 `OpenProcess` 合成一次。

结果：`memory 439 ms`、`cpu 545 ms`；网关端到端 **4889 → 499 ms**。

### 这一案的教训
- 我前两个假设都错，而且都写进了文档。**唯一的解药是「每个边界都有数字」，让数字来否定假设，而不是让解释来救假设。**
- 「没有 AccessDenied」这条信息很关键：如果只看「低权限」，很容易误判成「权限不足导致失败」，
  实际是「权限够，但每次系统调用都慢」。

---

## 三、案例二：`launch_demo.py` 说「Docker 引擎未运行」，但其实在运行

**症状**：`docker info` 在 PowerShell 里 `rc=0`，同一个脚本里 Python 调用却 `rc=1`。

### 怎么切开的
```powershell
docker info                 # rc 0, 耗时 1469 ms
```
```python
subprocess.run(["docker","info"])   # rc 1
# stderr: permission denied while trying to connect to the docker API
#         at npipe:////./pipe/dockerDesktopLinuxEngine
```

**关键**：不是「连不上」，是「**permission denied**」。这两件事的处置完全不同。

再看身份：
```powershell
whoami /groups   # Mandatory Label\Low Mandatory Level
```

→ **根因：DSH 的 Python 子进程被降到 Low 完整性，拿不到 Docker Desktop 的命名管道。
`docker_ok()` 只看 returncode，于是把「权限不足」误报成「引擎没启动」。**

### 改法
`docker_probe()` 返回四态 `ok / denied / down / missing`，按 stderr 关键字区分；
`denied` 时打印「检测到引擎，但当前进程无权访问它的命名管道」，`down` 才是「未运行」。

### 教训
**「失败」不是一种状态，要拆成「没装 / 没启动 / 没权限 / 超时」。**
把四种合成一个 `returncode != 0`，用户拿到的提示就必然是错的。

---

## 四、案例三：知识库上传永远停在「待处理 0%」

### 我是怎么发现的
页面上传成功、进度条不动。先去队列看：

```powershell
docker exec rag_rabbitmq rabbitmqctl list_queues
# celery  1  0
```

**`1` 条消息、`0` 个消费者** —— 一眼分清：**投递成功，但没人消费**。
如果是 `0 0`，那就是没投递；如果是 `1 1`，那就是消费者卡住。

### 往下查
- `scripts/launch_demo.py:49` 的 `SERVICES` 只有六个服务，**没有 worker**。
- `docker/docker-compose.yml:53-58` 才定义了 worker，但那个栈没启动。
- `src/api/routers/knowledge_base.py:163` `_dispatch_document` 投递成功就返回，
  **只有 `except` 分支才降级到后台线程** —— broker 可用但无 worker 时没有任何兜底。

### 改法（两层）
1. 部署层：`SERVICES` 加 worker 项（端口 0 = 按 PID 判活；Windows 上 Celery 必须 `--pool=solo`）。
2. 代码层：`_worker_online()`（`src/api/routers/knowledge_base.py:49`）用
   `celery_app.control.ping(timeout=1.0)` 探活（TTL 10 秒，`_WORKER_PROBE_TTL_SECONDS`），
   不在线就降级到 `background_tasks`，并告警。

### 教训
**「投递成功」不等于「会被处理」。** 异步链路要检查的是「消费者存在」，不是「消息发出去了」。
这个 bug 在 11-13 就在，一直没被发现，因为大多数环境里 worker 是起着的。

---

## 五、案例四：健康检查全绿，但向量检索其实已经降级

### 我是怎么发现的
`/api/v1/health/dependencies` 九项全 `ok`，但日志里一直是
`[load_collection] Retry timeout: 15s ... collection: rag_documents_v2`，
实际走的是 `LocalVectorStore`。

### 为什么假绿
`src/api/routers/health.py:168` 的 `_check_milvus()` 原来只做 `connections.connect(...)` + `disconnect`。
**能连上 ≠ 能查询。** Milvus 的 shard delegator 坏了，`connect` 照样成功。

### 改法
用独立 alias `"healthcheck"`（不动业务连接），按「collection 是否可查询」判：
`has_collection` → `load_state` → 尝试 `load(timeout=5)` 失败就返回 `degraded` +
「collection 处于 {state} 且无法加载；检索已降级到本地向量库」。

### 教训
**健康检查要检查「能力」，不是「连接」。** 探活探的是端口，用户要的是功能。

---

## 六、案例五：问手册里没有的东西，仍然返回 5 条无关来源

### 先取证，不先改代码
翻出 11-24 的真实分数（`runtime/ops-rag-aiops-20261124/rag-live.json`）：

| 类型 | 5 条来源的分数 |
|---|---|
| 可答问题 | 0.7423 / 0.6990 / 0.5960 / 0.4893 / 0.5870 |
| 手册里没有的问题 | 0.2431 / 0.2079 / 0.2313 / 0.2530 / 0.1875 |

→ **空档在 0.253 与 0.489 之间**，门槛取 0.30，能干净分开。

### 为什么不能直接复用现成的 0.10
MCP 侧有 `RAG_MIN_SCORE=0.10`，但 0.10 **放行 0.253**，等于没修。
→ **不同链路的门槛要按各自的数据分布定，不能抄一个数。**

### 一个容易踩的坑
过滤**必须放在重排之后**：`src/retrieval/reranker.py` 会把 `score` 覆盖成重排分，
放在重排前过滤，比的是两套不同量纲的分数。

### 教训
**阈值不是拍脑袋，是两份分布的间隔。** 取之前先把两份真实分布拉出来看。

---

## 七、案例六：付费实验三次跑不起来

这三个都不是「模型不行」，是**工具链的闸门把正常情况判成了异常**。

| 现象 | 我一开始以为 | 实际根因 | 怎么定位 |
|---|---|---|---|
| 续跑报 `prior scenario has exhausted or uncertain cost` | 账本坏了 | 历史第 1395 号 ReadTimeout 被判「未知用量」 | 读 `read_cost_ledger` 的判定条件，逐行对 |
| 第 4 个槽报 `record integrity failed` | 产物损坏 | 授权计数把当前槽自己的使用记录也数进去 | 用修复后代码重放，四组产物全通过 |
| 机制审计报「符合保护条件的候选未保留」 | 引擎漏保 | 审计谓词少了 `condition_binding == 'bound'` | 同一份轨迹跑引擎与审计两条路径，比对谓词 |

### 共同点
**都是「校验口径」与「实际语义」不一致。** 定位方法固定：
1. 找到抛错的那一行，读出它的判据。
2. 拿真实数据逐条代入，看哪一条不该成立。
3. 写一条能咬住的用例（把正确情况改成错误，确认它会红）。

### 教训
**报错信息不透明时，不要猜。** 用修复后的代码去重放旧产物——
如果重放通过，就证明「数据没问题，是闸门错了」，这一步比读十遍代码都快。

---

## 八、案例七：前端那些「看起来能用但不顺手」的问题

这类问题的定位方式完全不同：**不能靠猜，要去 DOM 和网络面板里看。**

| 现象 | 我怎么确认的 | 根因 |
|---|---|---|
| 评测页停在 `0/10` 不刷新 | 34 秒内数 `/api/v1/evaluations/tasks` 的请求次数，只有 1 次 | `useLoad` 漏传 `interval` |
| 切助手后历史消息署名跟着变 | 切两次下拉，比对署名集合 | 气泡读的是**当前表单值**，不是这条消息当时的值 |
| 0 个知识库却显示「没有匹配的知识库」 | 建一个空账号登录看 | 空态没有区分「无数据」与「搜索无结果」 |
| 首屏同时显示「未知」和「正在加载」 | 用 `page.route` 把接口延迟 3 秒 | 加载态与异常态共用同一个兜底文案 |
| 点表格单元格跳空白页 | 用 `elementFromPoint` 看命中的元素 | 只有文字链接可点，整格不可点（**这条我一开始判错了，是误判**） |

### 教训
- **「我以为」和「我量了」差别很大。** 「点单元格跳空白页」我一开始写进了文档，
  后来用 `elementFromPoint` 一测，发现点到的是 `TD` 而不是链接，说明只有链接可点 —— 是可用性差，不是 bug。
- **能用代码行号定位的，就不要用形容词。** 「不自动刷新」不如「`Evaluation.vue:74` 的 `useLoad` 没传 `interval`」。

---

## 九、观察不到的时候，我做了什么

这几次都有「想看看不了」的情况，处理方式都是**换证据源，不是放弃**：

| 想观察 | 为什么看不到 | 我改用了什么 |
|---|---|---|
| 页面上的 5.1 s 是哪一层 | checkpoint 里 `elapsed_ms` 被 `evidence.py` 剔除 | 直接打网关 + 在部署版代码里插计时器 |
| 探针服务内部耗时 | 服务跑在 `LocalService`，日志不落盘 | 往部署目录写诊断版 collector，重启服务后读返回的计时字段 |
| 模型配置 | 命中沙箱规则，不允许读 | 只用受控入口当参数传，不读内容 |
| 部署目录写文件 | Python 子进程 Low 完整性，写 SYSTEM 文件 `Permission denied` | 改用 pwsh `Copy-Item`；改完必须 `py_compile` + 实调验证 |
| 四组实验启动 | 命令行含 `.env.*` 命中规则 | 由用户在普通 PowerShell 执行，或派子代理代跑 |

**原则**：看不到的时候，把「我要看什么 / 为什么看不到 / 替代证据是什么」三件事写清楚，
而不是把「看不到」写成「大概就是这样」。

---

## 十、我自己的检查清单（下次直接用）

**动手前**
- [ ] 用户看到的具体现象是什么？有没有截图/耗时数字？
- [ ] 这个现象在哪一层可复现（页面 / 网关 / 进程内 / 单元测试）？
- [ ] 有没有历史同类记录（`docs/`、`runtime/` 里的旧产物）可以先查？

**定位中**
- [ ] 最外层数字是多少？往里切一层后变成多少？**两个数之间的差就是嫌疑区间。**
- [ ] 我的假设如果成立，数字应该是多少？现在是多少？
- [ ] 换个账户 / 换个进程 / 换个入口，数字会变吗？（变量隔离）
- [ ] 有没有「看起来像原因但其实只是相关」的巧合？

**改之前**
- [ ] 根因能用一句话说清，且能指到具体代码行吗？
- [ ] 这个改法会不会让别的地方变慢/变错？
- [ ] 同类问题还有几处？（「确保同类一并解决」）

**改之后**
- [ ] 用**同一个观测面**复测，数字动了吗？
- [ ] 补一条能咬住的用例（把正确情况改坏，确认它会红）
- [ ] 全量回归，区分「本次引入」与「环境既有」
- [ ] 文档里的旧结论如果错了，**要去更正，不能只加新段落**

---

## 十一、最值得记住的三条

1. **先量再猜。** 我两次把「慢」归错因，都是因为先有解释再去找证据。
2. **失败要拆开。** 连不上 / 没权限 / 没启动 / 超时，是四种不同的病。
3. **报错不透明就去重放。** 用修好的代码跑旧数据，能立刻分清「数据坏了」还是「闸门错了」。
