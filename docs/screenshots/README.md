# 功能效果图索引

本目录是当前项目（RAG 知识库 + AIOps 智能运维诊断）在真实运行环境下的界面截图，全部由 `playwright-cli` 驱动浏览器在 `http://127.0.0.1:5273` 实拍，视口 1600×1000，登录账号 `acpverify`。

> 拍图时间：2026-12-09 15:52 – 16:04，其中 `19`、`20` 两张为 23:47 补拍的流式问答过程图。后端为本次会话中已启动的本地栈（FastAPI 8200 / Vue 5273 / Milvus / RabbitMQ / MinIO / ES），所有数据为库中既有真实记录，未做任何伪造。

## 一、登录与总览

| 文件 | 页面 | 效果说明 |
| --- | --- | --- |
| `00-login.png` | `/login` 登录 | 左侧表单 + 右侧信号波形插画；系统名 "AIOps 知识 + 诊断" |
| `01-dashboard.png` | `/dashboard` 工作台 | 四张指标卡（知识库 1 / 可用助手 1 / 处理中 0 / 失败任务 0）、文档任务分布条、最近诊断 4 条、右侧 9 项服务状态全绿 |

## 二、AIOps 故障诊断（核心链路）

| 文件 | 页面 | 效果说明 |
| --- | --- | --- |
| `02-aiops.png` | `/aiops` 新建诊断 | 故障现象输入框、启用受控终端开关（`TERMCP_ENABLED=false`）、右侧四类证据来源（指标/日志/知识检索/主机采集）均"可用" |
| `03-history.png` | `/aiops/history` 最近诊断 | 诊断状态分布条（已完成 7 场）+ 列表：故障现象 / 状态 / 结论 / 最近更新 / 操作 |
| `14-diagnosis-detail.png` | 诊断详情 · 诊断报告 | 结论卡"端口 8370 出现异常，原因还未确认"、证据分布（eventlog 0/3、主机 2/6）、异常发现进程折线图（E01–E09 累计 2 条异常）、现场服务拓扑 |
| `14-diagnosis-detail-full.png` | 诊断详情 · 整页 | 同上，fullPage 2149px，含报告下半部分 |
| `15-diagnosis-process.png` | 诊断详情 · 排查过程 | "步骤快照未启用"提示 + 现场采集回放 1/9 + 采集时间线（现场登记 → 现场记录 → eventlog 服务状态 → 端口 8370/8369 未监听） |
| `16-diagnosis-candidates.png` | 诊断详情 · 候选原因 | 候选节点 H1–H4（现场条件 2 条"有证据支持"、原因解释 2 条"待验证"）、H3 关联证据 E06 进程快照（匹配 315 个进程）、"待核实"提示区 |
| `17-diagnosis-evidence.png` | 诊断详情 · 现场证据 | 证据台账筛选（全部 9 / 发现异常 2 / 已采集 5 / 部分结果 2）、按对象分组的证据图（eventlog 3 条、主机 windows-local-01 6 条，E04/E05 红标异常）、右侧 E01 详情 + "来源与原文" |

## 三、RAG 知识与问答

| 文件 | 页面 | 效果说明 |
| --- | --- | --- |
| `04-kb.png` | `/knowledge-bases` 知识库 | 知识库访问范围分布 + 列表（UI验证知识库，混合检索，仅自己，12/01 07:17） |
| `12-kb-detail.png` | `/knowledge-bases/17` 文档与检索 | 四个 tab（文档 1 / 问答对 0 / 知识检索 / 设置）、文档入库阶段进度条、文档列表（`01-downstream-connectivity.pdf` 已完成、2 分块、68.4 KB） |
| `13-kb-search.png` | 同上 · 知识检索 | 输入"8370 端口无监听 是什么原因"后的实测回答：有引用标注的 Markdown 正文（可能原因、重要判断边界、建议核对步骤、结论边界） |
| `05-chat.png` | `/chat` 知识问答 | 左侧历史会话列表；实测问答"下游 8370 端口连不上，应该按什么顺序排查？"，回答含 tcpdump 命令、六层"排查顺序速查表"、核心原则；底部可选知识库 / 模型（DeepSeek-V4.1-Flash-1017）/ 检索数量 |
| `19-chat-streaming.png` | `/chat` 流式生成中 | 发送问题后 0.9 s 实拍：新消息已入列表，助手回答区显示"正在生成回答"转圈，输入框与「发送」置灰（`busy`），此时 SSE 已回 `meta`/`sources`，正文 token 尚未吐出 |
| `20-chat-stream-done.png` | `/chat` 流式生成完成 | 同一会话的回答稳定态：Markdown 正文分段渲染、行内"引用：段落 1（…chunk_0）、段落 2（…chunk_1）"，底部折叠卡「参考资料 · 2」可展开原始分块；说明 `/chat/stream` 的 `token` 逐段落地且 `sources` 已正确关联 |
| `06-assistants.png` | `/assistants` 助手 | 助手模型配置分布（deepseek-v4.1-flash-1017 1 个）+ 列表（验证助手，对话助手，编辑/对话/保存版本/历史版本） |
| `07-agents.png` | `/agents` 智能体 | 智能体模型配置分布 + 列表（验证智能体，function_call，试运行） |

## 四、评测与运维管理

| 文件 | 页面 | 效果说明 |
| --- | --- | --- |
| `08-evaluation.png` | `/evaluation` 效果评测 | 评测任务阶段条（已完成 1 项）+ 任务行（Eval-UI验证知识库-10-20261201_153023，进度 10/10，数据集/开始评测/查看报告） |
| `18-eval-report.png` | 评测报告弹窗 | 《RAG 系统评测分析汇总报告》：平均综合 9.68/10、忠实度 9.90、相关性 9.60、上下文精度 9.40、首字 0.4967s、完整响应 1.1641s；场景维度 single_hop 7 个 9.75 / multi_hop 2 个 9.25 / error 1 个 10.00 |
| `09-tasks.png` | `/monitor` 文档任务 | 文档处理阶段四态（待处理 0 / 处理中 0 / 已完成 1 / 失败 0）+ 任务列表（进度 100%） |
| `10-storage.png` | `/storage` 文件管理 | 上传区（选择文件 + 文件夹路径）、文件类型分布、文件列表（`user_40/02-application-errors.pdf` 71.6 KB，预览/下载） |
| `11-platform.png` | `/platform` 运行状态 | API 正常 / 版本 1.0.0 / 依赖正常；依赖健康分布 9 项全"正常"（指标服务、日志服务、knowledge、消息队列、缓存、向量检索、文件存储、语言模型、主机采集） |

## 五、2026-12-10 端到端实测补拍

本轮针对"Milvus 零命中修复"与"文档入库状态自动刷新"做了真实浏览器实测，四张图均为实拍。

| 文件 | 页面 | 效果说明 |
| --- | --- | --- |
| `milvus-zero-hit-fix-kb17-20261210.png` | `/chat` | 修复后 KB 17 首次能答出内容：选「UI验证知识库」问"CPU 飙升时第一步应该确认什么"，回答明确说明上下文里没有 CPU 内容，底部「参考资料 · 2」 |
| `aiops-real-diagnosis-20261210.png` | `/aiops` 诊断详情 | 真实诊断"下游服务 127.0.0.1:8370 连接被拒绝，入口接口返回 502"，4 项现场证据 · 用时 79 秒，`check_ports` 两次真实调用（2064 ms / 8230 ms） |
| `kb17-retrieval-ui-20261210.png` | `/knowledge-bases/17` 知识检索 | 关键词"连接被拒绝 ConnectionRefusedError"命中 2 个分块，分数 0.738，来源 `01-downstream-connectivity.pdf` 第 1/2 页 |
| `kb17-new-doc-cited-20261210.png` | `/chat` 参考资料展开 | 新上传的 `缓存穿透排查-端到端验证.md` 进入检索：回答按文档「一、症状识别 / 二、排查步骤 / 三、结论边界」组织，「参考资料 · 3」中该文档排第 2（分数 0.73），与 PDF 分块同列 |
| `kb17-auto-refresh-20261210.png` | `/knowledge-bases/17` 文档 | 文档状态从「处理中」自动变为「已完成」、分块 5，无需手动刷新（`KnowledgeDetail.vue` 增加了未完成文档时 4 秒轮询） |

## 截图时的已知环境限制

- 知识库检索与问答的单次请求约 15–60 s（Milvus 首查 + Rerank 回退到本地向量检索），截图取的是请求完成后的稳定态，不包含加载中画面。
- `docs/screenshots/11-platform.png` 首次拍摄停在"正在加载"，已在 16:03 重拍为正常态。
- 后台日志中存在既有告警（与本轮截图无关，未修改代码）：`DashScope Rerank AllocationQuota.FreeTierOnly`（免费额度耗尽，已降级到 `LocalVectorStore`）、Milvus `grpc: received message larger than max` 与偶发 `Timestamp lag too large`。
