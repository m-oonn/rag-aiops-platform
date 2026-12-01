# 真实页面走查记录（2026-12-01）

本记录只写「在真实页面上亲眼看到的现象 + 能对上的代码行」，不写推测。全部操作在
docker 引擎已启动、演示栈 7 个服务在线的本机上完成，用 playwright-cli 驱动 Chromium
（视口 1600×900，另在 390×844 复核移动端），账号为本轮自建的普通用户 `acpverify`。

演示栈地址：前端 `http://127.0.0.1:5273`，后端 `http://127.0.0.1:8200`，
`/api/v1/health` 返回 `{"status":"ok","version":"1.0.0"}`。

## 一、已确认跑通的真实链路

这四条是本轮页面走查的正面结论，不是「代码看着对」，是页面上真的走完了：

1. **知识库 → 上传 PDF → 处理 → 检索**：新建知识库（id 17）→ 上传
   `docs/fixtures/ops-runbooks/01-downstream-connectivity.pdf`（68.4 KB）→ 处理完成
   （`Document 63 processed successfully`，16.4 秒，2 个分块）→ 检索「下游服务连不上时
   应该怎么排查」返回真实手册正文，首条 score 0.630，带 `01-downstream-connectivity.pdf`
   与「第 1 页」来源。
2. **RAG 相关性门槛在页面上生效**：问「月球背面的地下基地建成于哪一年？」→ 回答
   「根据提供的信息无法回答」，页面 `sources` 为空数组。这是 `83a1c3b` 修复的
   11-24 缺陷（无关提问仍返回 5 条来源）在真实页面上的确认。
3. **完整自主诊断**：输入「本机 8369 端口入口从 09:00 开始返回 503，下游 8370 端口连接
   失败」→ 86 秒出报告，`故障层已定位 · 原因待确认`（`localized_fault`），7 项现场证据，
   已排除「端口 8370 正在监听」，并列 5 条未查清项。
4. **文件管理 + PDF 预览、助手、智能体、评测任务**：上传 `02-application-errors.pdf`
   （71.6 KB）成功，预览走 PDF.js 正常渲染 2 页；助手与智能体均能创建并保存；评测任务
   生成 10 条样本并跑出报告（平均综合得分 9.68/10，忠实度 9.90，相关性 9.60，
   上下文精度 9.40）。

移动端 390×844 复核三页（工作台 / 知识问答 / 诊断报告）均无横向溢出
（`document.documentElement.scrollWidth === innerWidth === 390`），卡片自动堆叠。

## 二、性能类

### P1（重要）`probe_process_snapshot` 单次 5.1 秒，根因是采集子进程冷启动

诊断里 10 次工具调用的耗时：

| 工具 | 耗时 |
| --- | --- |
| `probe_process_snapshot` | **5108 ms** |
| `retrieve_experience` | 2618 ms |
| `probe_inventory` | 1212 ms |
| `probe_resource_snapshot` | 1176 ms |
| `probe_port_snapshot` (8370) | 1128 ms |
| `probe_port_snapshot` (8369) | 1020 ms |
| `probe_list_evidence` | 64 ms |

先排除「psutil 枚举慢」这个直觉：本机实测 `psutil.process_iter(["pid","name","memory_info"])`
走完 44 个进程只要 **5.6 ms**，再补一轮 `cpu_percent(interval=None)` 预热 **4.3 ms**。

真正的时间花在 `src/probe/windows/worker.py:16-51` 的 `collect_isolated()`：
每次采集都用 `asyncio.create_subprocess_exec` 新起一个 Python 子进程跑
`-m src.probe.windows.worker`（`worker.py:25-30`，`creationflags=0x08000000`）。
本机实测该 venv 的冷启动开销：裸 `python -c "pass"` **37 ms**，
`python -c "import psutil"` **119 ms**。子进程冷启动 + 模块导入 + 采集 + JSON 序列化
（外加 `collector.py:178` 的 `time.sleep(0.1)` 与 CPU 二次采样）合起来构成这 5 秒。

**结论**：这是「一次性采集进程」隔离设计的固定代价，不是 psutil 的调用开销。
要优化只有两条路——把进程快照改成常驻采集器，或接受隔离成本、把 5 秒写进
单场耗时预算。两条都涉及隔离模型，不在本轮擅自改动范围内。

### P2 其余诊断工具普遍 1–2.6 秒

`probe_inventory` 1.2 s、`probe_resource_snapshot` 1.18 s、两个
`probe_port_snapshot` 各约 1.1 s、`retrieve_experience` 2.6 s。它们与 P1 同源
（同一个 worker 子进程机制），所以「一次诊断 86 秒里有近 10 秒是采集固定开销」。
`probe_list_evidence` 只用 64 ms，说明不是所有工具都走这条重路径。

### P3（正面基线）前端与接口都不慢

11 个页面首屏导航 **50–68 ms**（`performance.getEntriesByType('navigation')[0]`，
每页约 30 个 resource）；主要业务接口 `/api/v1/knowledge-bases/` 9 ms、
`/api/v1/aiops/runs` 8 ms、`/api/v1/evaluations/tasks` 8 ms、`/api/v1/health` 5 ms。
**慢的地方集中在诊断工具调用与后台评测执行，不在前端，也不在普通查询接口。**

### P4 评测「执行中」不自动刷新

`/evaluation` 点「开始评测」并确认后进入 `执行中`，页面停在 `0 / 10` 约 90 秒不动；
此时 API 早已 `status=2, completed_count=10`，手动刷新才显示 `已完成 10 / 10`。
`frontend/src/views/Evaluation.vue:74` 的 `useLoad(...)` 没有传 `interval`，而
`frontend/src/lib/ui.js:28-51` 的 `useLoad` 本身就是「传了 `interval` 才轮询」的实现
（`Tasks.vue:74` 传 15000、`Platform.vue` 传 30000）。**同一套工具，两个页面记得传、
评测页没传。**

## 三、功能类

### F1（重要）演示栈不含 Celery worker，上传会永久停在「待处理 0%」

上传 PDF 后，`/monitor` 的「文档任务」与知识库详情长期停在 `待处理 0%`，
页面上没有任何错误提示。`docker exec rag_rabbitmq rabbitmqctl list_queues` 显示
`celery 1 0`——**1 条消息、0 个消费者**，消息就这么堆着。

- `scripts/launch_demo.py:49-69` 的 `SERVICES` 只有 monitor / cls / rag / change /
  api / frontend 六项，**没有 worker**。
- `docker/docker-compose.yml:53-58` 才定义 worker 服务
  （`celery -A src.worker.celery_app worker --loglevel=info`），但该 compose 栈没被启动
  （`rag_worker` 容器最后运行时间是 6 周前）。
- `src/api/routers/knowledge_base.py:131-141` 的 `_dispatch_document`
  只要 `_try_celery_delay(doc.id)` 投递成功就直接返回，**只有 `except` 分支才降级**
  到 `background_tasks.add_task(process_document, doc.id)`（`:405-411`）。
  broker 可达但没有消费者时不会抛异常，于是既不处理也不降级。

绕过验证：手动起
`python -B -m celery -A src.worker.celery_app worker --loglevel=info --pool=solo`
（Windows 必须 `--pool=solo`，默认 prefork 会立刻退出），队列变 `celery 0 1`，
16.4 秒处理完成，页面随即变 `已完成 100%`。

**这是部署缺口叠加缺少兜底，不是偶发。**

### F2 受控终端完全不可用，且错误以红字直给用户

`/aiops` 勾选「启用受控终端」→ 点「开始诊断」→ 确认框「终端命令需要单独审批，
未审批不会执行」→ 确认后页面红字 `受控终端诊断尚未启用`。

`src/api/routers/aiops.py:131-132`
`if request.terminal_enabled and not settings.TERMCP_ENABLED: raise HTTPException(503, "受控终端诊断尚未启用")`，
而 `src/settings.py:230 TERMCP_ENABLED: bool = False`，
`.env.example:258-259` 也写明「TermCP 默认关闭；不包含在当前毕设必达范围」。

所以**功能本身是关着的、行为与设计一致**；可议的是交互——勾选框可以勾、
点了才报错，应该在勾选时就提示「本环境未启用」，或直接置灰。

### F3 Milvus collection 卡在 Loading，后端静默降级，健康检查假绿

- `connections.connect` 0.28 s 成功，`utility.list_collections()` 返回
  `['rag_documents_v2']`，`num_entities = 17509`，索引 `embedding IVF_FLAT` + `kb_id`。
- 但 `utility.load_state('rag_documents_v2')` 一直是 `Loading`，
  `Collection.load(timeout=20)` 抛
  `<MilvusException: (code=1, message=[load_collection] Retry timeout: 20s, ... collection: rag_documents_v2)>`。
- milvus 容器日志每 0.5 秒循环一次：
  `failed to promote task ... failed to get shard delegator: channel not found[channel=by-dev-rootcoord-dml_0_469731242550772323v0]`
  与 `task stale due to leader not found`
  （`collectionID=469731242550772323`、`segmentID=469864389064400117`、
  `nodeID=32`、`replicaID=469731243328798721`），而 `healthz` 返回 200。

**两层问题分开看**：

1. **环境层**：这是 Milvus 内部 shard delegator 状态损坏，重启 standalone 容器大概率
   能恢复，不属于项目代码缺陷。
2. **代码层（要改）**：后端在 `src/database/vector_db.py:38-47` 捕获异常后降级到
   `LocalVectorStore`，只打一条 warning；同时
   `/api/v1/health/dependencies` 报 `milvus: {"status": "ok", "error": null}`。
   查 `src/api/routers/health.py:168-179` 可见健康检查只做 `connections.connect`，
   **不验证 collection 能否 load**，所以这是「假绿」——页面上 9 项依赖全绿，
   实际检索正在走降级库。

   顺带纠正一个我自己的误判：`LocalVectorStore` 不是纯内存，它在
   `src/database/local_vector_store.py` 里落盘到 `data/vectors/vectors.npy` +
   `vectors_meta.json`，单例创建时 `_load()` 读盘、`_save()` 原子写盘、
   `_reload_if_changed()` 按磁盘戳热加载。所以**重启不丢数据，但会与 Milvus 数据分叉**。

### F4 智能体未配工具时，把 `tools_unavailable` 这个机器码直接渲染给用户

`/agents` 点「试运行」，填「本机 8369 端口入口返回 503，请判断下游是否可用」→
模型只能给出通用 Linux 排查建议，并声明「我这边目前没有直接连接你机器的执行通道」，
返回内容尾部是英文 `tools_unavailable`。

- `src/services/agent_tool_service.py:155-181`：`agent.tools_config` 为空时
  `load_agent_tools()` 直接 `return [], None`（不报错），上层 `if error or not tools:`
  走纯 LLM 降级，写日志 `degradation="tools_unavailable"` 并返回
  `{"degradation": "tools_unavailable"}`。
- 实测 `GET /api/v1/agents/` 显示 `tools_config: null`——新建智能体默认没配工具。
- 前端 `frontend/src/views/Applications.vue:632-634` 直接 `{{ result.degradation }}`
  渲染原文。

**降级逻辑本身是对的**（没工具就不能假装有）；问题是「未配置工具」这个正常状态
被当成异常枚举抛到界面上，而且没本地化。

### F5 无尾斜杠的 307 重定向会丢 Authorization

带同一个 Bearer token 实测：

| 路径 | 结果 |
| --- | --- |
| `/api/v1/assistants` | 307 → `.../assistants/`，**401** `{"detail":"Not authenticated"}` |
| `/api/v1/assistants/` | 200 |
| `/api/v1/agents` | 307，同型 |
| `/api/v1/knowledge-bases` | 401 |
| `/api/v1/monitor/watch/services` | 403（`acpverify` 是 `role=user`，接口需 admin）|
| `/api/v1/storage/files` | 200 |

前端 `frontend/src/lib/api.js:30-33` 用相对路径、不跨源，**不受影响**；但任何直连
8200 的调用方（脚本、第三方集成）都会踩这个坑。属于接口健壮性问题，非页面缺陷。

### F6 `launch_demo.py status` 硬说 Docker 引擎未运行

`docker version` 明确返回 Server 29.8.2，容器全在跑，但
`python -B scripts/launch_demo.py status --all` 自报「Docker 引擎未运行」，
而 `/platform` 的服务状态页 9 项全绿。两处判定口径不一致，`docker_ok()` 的检测方式
与实际引擎状态不符（该函数在受限沙箱下探不到命名管道，放开后仍报未运行）。

## 四、界面类

### U1 诊断报告「接下来怎么做」两条建议正文一字不差

86 秒那份报告里，「接下来怎么做」下面两个折叠项，展开后的正文完全相同：
「结合本轮连接、监听、进程及允许日志的结果，确认预期服务应运行后，由人按既有启动方式
恢复服务或修正已确认的配置。」——只有折叠区里的证据与 scope 不同（8370 vs 8369）。

- `src/agent/aiops/recommendations.py:66-70`：`port_not_listening` 与
  `expected_port_not_listening` 等多种原因码共用同一句 `action` 文案。
- 前端 `frontend/src/components/DiagnosisWorkspace.vue:286` 用
  `JSON.stringify([action.target, action.action, action.scope])` 当 key，
  `:287` 只渲染 `actionTitle(action)`——**两条在视觉上完全一样，用户无法区分**。

改法很轻：`action` 文案里带上对象（端口 8370 / 8369）。本轮未改。

### U2 `/platform` 首屏把终态文案和「正在加载」同时显示

进入 `/platform` 的 3–4 秒内，页面顶部显示 `API 未知 / 版本 — / 依赖 —`，
下方同时显示「正在加载」。

`frontend/src/views/Platform.vue:88-105` 的写法是
`<Feedback v-if="error && !health && !dependencies && !queues" :error="error" />`，
`v-else` 里直接渲染 summary-line，并用 `health?.status === "ok" ? "正常" : health?.status || "未知"`
兜底——**加载中（数据还没到）与真的异常，命中的是同一句「未知」**。
约 3 秒后才变成 `API 正常 / 版本 1.0.0 / 依赖 正常 / 9 个依赖全正常`。

### U3 零知识库时提示「没有匹配的知识库 + 清除搜索」

`/knowledge-bases` 在 0 个知识库时显示「没有匹配的知识库」，旁边一个「清除搜索」按钮，
而搜索框是空的、真实原因是没有任何数据。

`frontend/src/views/KnowledgeBases.vue:139-147`
`:empty="!filtered.length && !loading"` 同时覆盖「搜索无结果」和「一条都没有」两种情况，
`frontend/src/components/Feedback.vue:18-22` 把 slot 原样渲染。应区分空数据与搜索无结果。

### U4 `/chat` 助手名称两处口径不一致

下拉框选到「验证助手」后 `select.value = "10"`，但回答气泡的署名仍是「默认助手」，
而下拉初值 `value=""` 时显示的也是「默认助手」。选择器与气泡读的不是同一个字段。

### U5 历史列表整格不可点（轻微）

`/aiops/history` 的「故障现象」格里只有文字本身是链接
（`DiagnosisHistory.vue:161` 的 `RouterLink :to="{ path:'/aiops', query:{ run: row.thread_id } }"`），
在该行单元格边缘做 `elementFromPoint` 得到的是 `TD`，说明点击热区只有文字。
**更正一条我先前记错的结论**：我早前按表格空白处点击，落到了 `/aiops` 空白新诊断页，
于是记成「点单元格跳到空白页」；实际点标题链接是对的，能正确加载
`/aiops?run=web-7399f0fd-...` 并渲染完整报告。这里只剩「热区偏小」这个可用性问题。

### U6 登录失败提示是英文原文

`/login` 输入错误口令后，密码框下方直接显示红字 `Incorrect email or password`，
与全站其余中文文案不一致。来源是后端 `src/api/routers/auth.py:79`
`raise HTTPException(401, detail="Incorrect email or password")`，
前端把这个 `detail` 原样展示，没有做本地化。
同一处的 `Inactive user`（`auth.py:81`）也有同样问题。

## 五、环境类

### E1 宿主机内存 94% 已用

15.7 GB 里只剩约 0.9 GB。容器侧：`rag_elasticsearch` 1.071 GiB（22.31%）、
`milvus-standalone` 162.6 MiB、`rag_rabbitmq` 173.9 MiB、
`docker-probe-gateway-1` 173.7 MiB、`milvus-etcd` 68.8 MiB、`rag_prometheus` 51.4 MiB。
诊断报告里也记录了 `memory 95.5%`。

内存压力与 F3 的 Milvus querynode 反复 task stale **可能同源，但我没有证实因果**，
所以只并列陈述，不做结论。

## 六、处置建议

| 编号 | 类别 | 是否建议本轮修 | 理由 |
| --- | --- | --- | --- |
| P1 / P2 | 性能 | 否 | 优化要动采集隔离模型，属架构决策 |
| P4 | 性能 | **是** | 一行 `interval` 就能修，与 `Tasks.vue` 同型 |
| F1 | 功能 | **是** | 补 worker 到 `SERVICES`，并给 `_dispatch_document` 加投递后兜底 |
| F2 | 功能 | 部分 | 功能本身是关闭的，只改勾选时的提示文案 |
| F3 | 功能 | **是（代码层）** | 健康检查应验证 collection 可加载，否则假绿 |
| F4 | 功能 | **是** | 未配工具走正常分支 + 文案本地化 |
| F5 | 接口 | 否 | 前端不受影响，属调用方约定问题 |
| F6 | 功能 | 是 | 修 `docker_ok()` 判定 |
| U1 | 界面 | **是** | `action` 文案带上对象即可 |
| U2 / U3 / U4 | 界面 | 是 | 加载态短路、空态分流、字段对齐，都是小改 |
| U5 | 界面 | 否 | 仅热区偏小 |
| U6 | 界面 | **是** | 后端返回中文 detail，或前端按 code 本地化 |
| E1 | 环境 | 否 | 需要清理宿主机内存或给容器限额 |

## 七、本轮的验证边界

- 只用了普通用户 `acpverify`（`role=user`），所以**管理员专属页面与接口未验证**
  （`/users`、`/api/v1/monitor/watch/*`）。这是设计上的正确拦截，不算缺陷。
- 评测只跑了一次 10 样本任务，**样本量不足以下「评测质量稳定」的结论**。
- 诊断只跑了 1 次真实场（86 秒），**没有做多场稳定性统计**；P1 的 5.1 秒是单次观测值
  加本机子进程冷启动实测，不是分布。
- 四组对照实验仍未启动：需要用户对「历史 ReadTimeout 例外」与「新一轮 smoke review」
  书面授权，属付费前置门。
- 截图证据在 `docs/assets/ui-walkthrough-20261201/`，共 20 张，与下文小节一一对应。

## 附：截图索引

| 文件 | 对应内容 |
| --- | --- |
| `ui-01-dashboard.png` | 工作台空态（0 知识库） |
| `ui-02-aiops.png` | 新建诊断页 |
| `ui-03-kb.png` | 知识库列表，0 库时的空态文案（U3） |
| `ui-04-platform.png` | 运行状态，加载态与终态文案并存（U2） |
| `ui-05-kb-detail.png` | 知识库详情四 tab |
| `ui-06-chat-unrelated.png` | 知识问答空态 |
| `ui-07-history.png` | 诊断历史（空态） |
| `ui-08-diagnosis-report.png` | 86 秒诊断报告正文（U1 的两条雷同建议在此页） |
| `ui-09-assistants.png` | 助手列表 |
| `ui-10-evaluation.png` | 评测任务列表 |
| `ui-11-eval-report.png` | 评测报告（9.68/10） |
| `ui-12-storage.png` | 文件管理 |
| `ui-13-preview.png` | PDF.js 预览 |
| `ui-14-history-list.png` | 诊断历史有数据态（U5） |
| `ui-15-dashboard-filled.png` | 工作台有数据态，9 项依赖全绿 |
| `ui-16-terminal-blocked.png` | 受控终端红字拦截（F2） |
| `ui-17-agent-run.png` | 智能体试运行返回 `tools_unavailable`（F4） |
| `ui-18-mobile-dashboard.png` | 移动端 390×844 工作台 |
| `ui-19-mobile-chat.png` | 移动端知识问答 |
| `ui-20-mobile-report.png` | 移动端诊断报告 |
| `ui-21-login.png` | 登录页 |
| `ui-21-login-error.png` | 登录失败提示（U6） |
