# DSH 工具复用清单（实测版）

> 实测环境：Windows / DSH 0.2.2-rc.3 / 工作区 `D:\ragPdfSystem++agent`
> 实测方式：每个工具都真调用一次（含故意传入不存在的 id / 不可达地址，观察报错形态），不看文档只认返回。
> 结论分四档：**直接复用** / **改造后复用** / **不建议复用** / **本会话不可用**。

## 一、结论速览

| 档位 | 工具 |
|---|---|
| 直接复用（22） | `pwsh` `read` `write` `edit` `grep` `glob` `todo_write` `working_directory` `job_output` `job_list` `job_kill` `read_image` `acp_read_original_image` `decompress` `search_context` `acp_status` `acp_cache` `mnemon_document_search` `list_agents` `send_message` `wait_agent` `subagent` |
| 改造后复用（10） | `present` `subagent_fork` `workflow` `skill` `domain_search` `read_page` `research` `mnemon_document_manage` `config_backup` + 导入/还原全链路 `cc_switch` |
| 不建议复用（8） | `web_search` `multi_search` `advanced_search` `video_search` `x_search` `platform_search` `weather` `free_search_test`（及全部联网搜索/抓取类） |
| 本会话不可用（12） | 全部 `mcp__windows__*`（computer use 关闭）、`mnemon_recall` `mnemon_related` `mnemon_link` `mnemon_forget` `mnemon_remember` `mnemon_memory_body_*` `mnemon_view_route` `mnemon_view_action` `mnemon_subagent_result`、`rw_connect` `rw_pick_workspace` `rw_machines`、`config_sync_*` |

## 二、直接复用

这些工具在本机实测全部一次通过，可以直接进项目流程。

### 文件与检索
- **`pwsh`**：PowerShell 前台/后台均可用。后台返回 job id，独占进程，`cd` 不跨调用保留（用 `workdir` 传参）。写文件时注意本仓库 `.gitignore` 已有 `/_tmp*`、`/.pytest-tmp*/`、`/pytest-of-*/`。
- **`read` / `write` / `edit` / `grep` / `glob`**：全部正常。`grep` 定位到行号（实测 `src/llm/llm_client.py:219` 与 `:291` 的 `generate_custom_response_stream` 调用与定义两处命中）；`glob` 按 mtime 排序、上限 100。**约定**：读文件只用 `read`，不用 `cat`/`sed`；找文件只用 `glob`，不用 `find`。
- **`working_directory`**：读返回 `D:\ragPdfSystem++agent`，可 `cd`。

### 任务编排
- **`todo_write`**：返回 `Updated todo list: N pending ...`，整表覆盖式更新，适合多步任务显式登账。
- **`job_*`**：`job_output` 支持 `wait` + `timeout_ms`；对已完成的 job 调用 `job_kill` 返回 `had already finished [status: completed, exit code: 0]`，不会报错——可安全当幂等清理用。
- **`subagent`**：独立上下文子代理可正常起停（实测 `probe-sub` 回传了仓库内 161 个测试文件的统计）。适合把"只读侦察/统计"类工作外派，避免污染主上下文。
- **`list_agents` / `send_message` / `wait_agent`**：进程内消息投递正常，`wait_agent` 会因新输入立即返回（`timedOut:false`），也可定时超时。

### 图像
- **`read_image`**：本地 png 直接读，1600×1000 正常出图。
- **`acp_read_original_image`**：按 `mNNNNN` 取回被降采样的原图，落盘路径在 `%LOCALAPPDATA%\..\billion-context\retrieve\img\<session>\`，返回 sha256 回执。实测 `m02332` 原图 85KB 完整取回。**用途**：截图里的小字号/表格需要精读时走它，别用 `read_image` 硬扫。

### 上下文管理
- **`acp_status` / `acp_cache` / `search_context` / `decompress`**：压缩账本读得准（641 请求、命中 97.8%、35 次 fold 净省 215.22M token），`decompress({imageRef:"list"})` 能列出全部 35 张可恢复原图。**用途**：长会话里先 `search_context` 找块，再 `decompress`，避免整段回读。

### 记忆（只读侧）
- **`mnemon_document_search`**：实测命中并返回了两篇真实项目文档全文要点（"RAG 问答改流式"、"RAG 问答不再阻塞事件循环"）。**注意配额**：每个 agent turn 只有一次 Documents 查询，第二次调用返回 `notRun:true, budgetExhausted:true`、`results:[]`——**空结果不等于没有文档**。
- **`list_agents`**：能看到全部 `mnemon-review-*` / `mnemon-write-*` 子代理，说明记忆写入是 spawn 出去的独立进程。

## 三、改造后复用

能力有，但直接套进项目流程会硌脚，按下面的方式改。

- **`present`**：可用（实测呈现 `.tmp-build/tool-probe.txt` 成功），但只在最终交付时调一次；中途要让用户看文件，直接用 markdown 链接，不要调它。
- **`subagent_fork`**：**继承本会话历史**（实测 fork 出来的子代理准确报出了 `RAGService.query_stream` 位于 `src/services/rag_service.py:287-358`、提交 `780a438`、+857/−359）。代价是子代理上下文里带着整段历史，只适合"接着当前进度继续做"，不适合冷启动侦察；冷启动用 `subagent`。
- **`workflow`**：脚本化 fan-out 可用（实测 1-agent workflow 返回 `{"agentSaid":"可用"}`）。适合"多文件审计/批量迁移"，两三个并行没必要上它，直接 `subagent`。
- **`skill`**：能加载 `~/.agents/skills` 下的技能（实测载入 `ponytail`）。**规则**：先 `skill` 读全文再动手，不要把"装有 skill"当成"会用 skill"。
- **`domain_search`**：结构化源是真数据，无 key 可用——实测 `nvd` 返回 FastAPI 三条 CVE（CVE-2021-32677 CVSS 8.2 等），`worldbank` 返回中国 2025 年 GDP 19498039388042.6 美元。但**不是全绿**：`coingecko` 超时 20s 失败，说明部分上游不稳，调用要带降级。适合查"版本/漏洞/论文/宏观数"这类有权威源的硬事实，替代掉联网搜索。
- **`read_page`**：能把 JS 渲染页读成正文（实测 FastAPI 中文文档，拿到"无 `await` 的生成器无法被取消，需 `await anyio.sleep(0)`"这条关键结论）。比 `web_fetch` 更适合读文档站；但它走云端取页，**不要喂内网/私有 URL**。
- **`research`**：一次出一份多源证据包（实测 9 源 9 文档、约 3224 token、`evidence: low` 会如实标出）。适合"需要在几个来源间交叉验证某个技术结论"，但**结果要自己复核**——它标 low 的时候确实不够硬。
- **`mnemon_document_manage`**：写侧可控（实测传不存在的 id 返回 `document not found: probe-doc-id`，不会误建）。create 用于沉淀大块可复用项目知识，别拿它记流水账。
- **`config_backup` → `config_import_plan` → `config_import_apply` → `config_restore`**：全链路实测通过。备份生成 `dsh-config-20261209-200747-d8a9e6.zip`（12077 B，未加密、secretCount 0）；导入计划 36 项全 Skip（指纹一致）；`apply` 生成快照 `b552738c-...`、`executedCount:36`、`rolledBack:false`；`config_list_snapshots` 能列回该快照；`config_restore` 对不存在快照正确报 `快照不存在`。**用法**：改配置前先 `config_backup`，出事 `config_restore`，这条链是本机唯一可靠的配置回滚路径。
- **`cc_switch`**：`status`/`plan` 可读（实测 0 条路由、与 `llm-pi-ai` 已一致）。导入第三方供应商属于外部写入，按约定先问再做。

## 四、不建议复用

**全部联网搜索/抓取类工具都不该进项目流程。** 原因不是"不能用"，而是它们让验证不可重放：

- 实测结果极不稳定：`bing` OK(0 results)、`ddg` 直接 `connection error: fetch failed`、`searxng` 六个实例全部 aborted、`you` fetch failed；`brave`/`google`/`perplexity`/`kimi`/`baidu`/`zhihu_site`/`jina` 全部 `API_KEY not configured`。
- `multi_search` 会静默丢掉没 key 的引擎（`skipped (no key): baidu, aliyun`）并给 `confidence: low`；`advanced_search` 会悄悄换引擎（要 bing 的时间过滤，实际落到 exa）。
- `x_search` 会**降级成二手网页搜索**并明确标注 `[X was unreachable]`。
- `platform_search` 实测 v2ex `fetch failed`、stackoverflow `No results found`。
- `weather`、`video_search`、`free_search_test` 是自检/一次性查询工具，不属于项目能力。

**替代方案**：查版本/漏洞/论文/宏观数用 `domain_search`；查技术结论用 `research` + 人工复核；查官方文档用 `read_page`。这些都返回可引用的结构化结果，而不是"某次搜到了什么"。

## 五、本会话不可用

### Windows 桌面控制（全部隐藏）
`windows_mcp_doctor` 的诊断结论：windows-mcp 0.8.5（最新 0.9.1），uv/uvx 在 `%LOCALAPPDATA%\hermes\bin\`，desktop probe 能看到 19 个顶层窗口 / 15 个句柄 / 100% 缩放，**但 computer use 在本会话是 OFF，所有 `mcp__windows__*` 工具被隐藏且 dispatch 拒绝**。`list_mcp_resources`/`list_mcp_resource_templates` 均返回空。
→ 需要点界面时改用仓库内 `agent-browser` / `playwright-cli` 这类脚本化方案，或让用户手动操作。

### 记忆写侧（无 Memory Space）
`mnemon_status` 报 `healthy: true` 但 `"No Memory Space exists"`、`providers: []`、`commandFound: false`。实测后果：
- `mnemon_remember` → `action: "skipped"`，理由"catalog 里没有 Memory Space，一次性探测也不构成持久 scope"
- `mnemon_link` / `mnemon_forget` / `mnemon_memory_body_merge` → 全部 `skipped`
- `mnemon_memory_body_update` → `action: "failed"`（该 View 不提供 space 管理动作）
- `mnemon_recall` → `Error: Source Route is not offered by the current View: memory-spaces/recall`
- `mnemon_related` → 同样的 Route 未开放
- `mnemon_view_route` / `mnemon_view_action` → `MNEMON VIEW ROUTES offers none by id this turn`
- `mnemon_subagent_result` → `restricted to delegated children`（只能在被委派的子代理里用）

→ 本机持久记忆只能走 `mnemon_document_search` 只读查询；写入要等用户配好 Memory Space（`mnemon_memory_bodies` 显示 `persistenceStrategy: manual`、`providerId: mnemon-native`）。

### 远程工作区
`rw_connect(host=192.0.2.1, save=false)` → `connect failed: spawn ssh ENOENT`（本机没装 `ssh` 客户端）；`rw_machines` 无保存机器；`rw_pick_workspace` 在未连接状态下返回 `not a directory (or missing)`。
→ 需要远程工作时先让用户装 OpenSSH 并登记机器。

### 配置同步通道
`config_sync_preview` / `config_sync_pull` / `config_sync_push` 全部返回 `同步通道 git 尚未配置（sync-config.json 缺失或损坏）`。
→ 本机只有本地备份/恢复（已实测可用），没有跨设备同步。

## 六、两个需要用户知道的环境坑

1. **`AGENTS.md` 被省略了**：`D:\ragPdfSystem++agent\AGENTS.md` 有 168754 字节 / 337 行，注入预算 65536 字节，超 2.57 倍，所以本轮实际没读到它。里面的规则在当前会话**不生效**。要么精简它，要么把关键约束挪到 `CLAUDE.md`。
2. **`docs/` 索引不全**：213 份 md 共 2.26 MB，`docs/README.md` 只引用 202 条，12 份没被索引；`docs/screenshots/` 里 21 张 png 只有 `docs/全系统自动化测试提示词.md` 提到。新人和 agent 都会漏读。

## 七、建议的项目内用法

- **后端测试**：必须走 `.\\.venv\\Scripts\\python.exe -m pytest`，系统 Python（`E:\Miniconda3`）缺 `langgraph.checkpoint.sqlite`。离线单测 3160 项约 3 分钟，集成 106 项。
- **改 RAG 流式**：复用 `_build_response_prompt`（`src/llm/llm_client.py`），不要另起一套 prompt；`sources` 事件必须早于首个 token（前端 `Chat.vue` 依赖这个顺序）。
- **异步边界**：`async def` 里调同步 LLM 会卡死事件循环（多源一致结论），用 `asyncio.to_thread` / `run_in_threadpool` 卸载；`StreamingResponse` 的生成器若没有 `await`，要补 `await anyio.sleep(0)` 才能被取消。
- **上下文管理**：长会话先 `search_context` 定位压缩块，再 `decompress`；需要看图时用 `decompress({imageRef:"mNNNNN"})` 取原图。
