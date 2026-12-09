# 项目文档导航

- [把配置类与延迟类做到「原因已确认」](diagnosis-depth-20261203.md)：阶段 0 免费回放六场，定位两个卡点——延迟类的阈值与耗时两项数据本来都在、缺一次比较；配置类的证据链已齐但一次性收束核对从未触发且无记录。阶段 1 新增第四原因码 `dependency_latency_exceeds_upstream_timeout`（引擎内比较，模型只引用），并把收束核对的跳过原因固化为 8 种；真实场次证据复核通过，新增 16 条测试。阶段 2 跑了一场配置类真实付费：17 请求 0.932634 元，首次到达 `confirmed_cause`/`configuration_value_rejected`，机械审核 11 门全 true；第 17 次请求才是收束核对，前 16 次证据链未齐。明确不把该成功归因于本次改动。随后延迟两场（33/41 请求，累计 2.193474 元）同为 `confirmed_cause`/`dependency_latency_exceeds_upstream_timeout`，即新增判定首次在真实付费运行中成立。今日 3 场全部 confirmed；每类 5 场的判据仍未凑满。

- [那 10 条链路经验，逐条回代码核对](lessons-verification-20261202.md)：把上一轮总结的 10 条经验逐条拿回代码里验证「到底改了没有」。结果：2 条真落地（重排后过滤、诊断层级表达）、3 条部分落地（投递探活只覆盖新上传、健康检查只改了 Milvus 一处、预检不校验付费闸门——传不存在的账本和 smoke review 仍返回 `ok:true`）、5 条只在文档里说过（降级双写单读、部署物无源码指纹、同一判定抄三份、多跳上下文仍含被过滤片段、日志轮转未分片）。另有一条核对中新发现：`_available` 只在 `__init__` 赋值，Milvus 恢复后进程不重启就永远读本地库。
- [同一句提示词，改前改后各跑一次：对比](same-prompt-rerun-20261202.md)：用 12-01 走查时那句原话重跑一次诊断。端到端 86.2 s → 55.9 s，工具耗时 14.5 s → 5.8 s，`probe_process_snapshot` 同参数 5108 ms → 524 ms（9.7 倍）。同时记录两件容易被记错的事：CPU 排序仍有 2.1 s 未解决；工具耗时占比已降到 3–10%，瓶颈转移到模型轮次。

- [我是怎么诊断的：一份可复用的排查清单](diagnostic-playbook-20261202.md)：过程记录而非结论摘要。七个真实案例（探针 5 秒、Docker 误报、上传卡待处理、健康检查假绿、无关来源、付费实验三次中断、前端体验问题），每个案例都写清「最外层量到什么、下一个假设为什么被推翻、改法怎么验证」。含工具清单（含 Windows 专有）、观察不到时如何换证据源、以及一份可直接用的检查清单。

- [四组对照实验（2×2）：假设保护 × 矛盾触发](four-group-comparison-20261202.md)：两个场景各跑满「全关／仅保护／仅矛盾／全开」四组，共 8 场付费场次、88 次请求、4.63 元。八场审计全绿、根因码与场景一致（机制正确性再次确认）；但假设保护在真实场次仍是零机会，矛盾改向的机会兑现率只有 3/7，唯一一例结论层级差异无法归因于机制——因此**不支持「机制提升准确率或定位层级」**。文件同时记录了执行中三次中断的根因与对应修复。

- [真实页面走查记录](ui-walkthrough-findings-20261201.md)：在 docker 已启动的演示栈上，用 playwright 驱动真实浏览器逐页验证 11 个页面与四条业务链路（上传→处理→检索、RAG 门槛、自主诊断、评测）；记录 4 类性能问题、6 项功能缺陷、6 项界面问题（含登录失败提示为英文原文）、1 项环境问题，每条附页面现象、代码行号与处置建议。第六节列了修复后的真实状态：16 条已改完、2 条明确不改，含 `probe_process_snapshot` 4889→499 ms 的完整归因（前两次结论都错，真因是低权限账户下逐进程 `OpenProcess` 约 5 ms/pid）、采集子进程常驻复用、Milvus 健康检查假绿、尾斜杠丢 `Authorization` 等。

- [问答接口的知识来源门槛](rag-chat-relevance-gate-20261201.md)：修 11-24 记录的「问手册没有的内容仍返回 5 条无关来源」。门槛 0.30 取自真实两份分数分布之间的空档（无关批最高 0.253、可答批最低 0.489）；与 MCP 的 `RAG_MIN_SCORE=0.10` 分开，过滤放在重排之后。7 项门禁用真实分数做边界断言。

- [假设保护与矛盾改向：形式化定义与逻辑一致性](aiops-mechanism-formalization-20261201.md)：给论文正文用的机制定义——预期绑定、鉴别检查可执行性、保护资格与改向资格的完整判据，说明两条机制是同一条「只认有限预期与现场取值」判据的两端，并区分机制正确性（已证）与机制有效性（需四组对照实验）。所有符号对应实现行号。

- [假设保护机制的可触发机会：取证与改动](aiops-protection-opportunity-20261201.md)：逐层排除身份/保护期/「已执行」闸门后，定位到「候选缺检查」；由引擎按候选自身的有限预期派生唯一一条核查（不写回候选、旧轨迹默认关闭）。真实 146 个窗口内候选里可调度数 80→96，绝对增益 16 次机会，不足以支撑机制有效性结论。全程零模型调用。

- [AIOps 提示词清单与生效条件](aiops-prompt-inventory-20261130.md)：13 段内置提示词的实测长度、自主调查与非自主路径的分岔（哪几段真正被调用）、四步提示词改造（缓存前缀 / 议程裁剪 / 原因码契约外置）的效果与遗留问题。

- [AIOps 诊断耗时分解与性能补充](aiops-performance-20261130.md)：9 场真实运行拆成模型 89.4% / 工具 3.8% / 未归因 6.7%；定位并修掉「已关闭端口仍再探 HTTP」的 4.2 秒无效等待（降到约 2.03 秒），缓存命中波动归因于证据索引每轮重排。全程零模型调用。

- [AIOps 桌面体验优化](aiops-desktop-ux-20261121.md)：代码完成 50/50，逐项记录根因、修改和页面证据；页面验收 45 项通过，5 项待验。

- [AIOps 功能连续性改进记录](aiops-functional-improvements-20261118.md)：用户已将累计目标延长到200项，代码完成200/200，差额0项；逐项复现、根因、修改和定向验证结果见记录，实际服务与页面仍按记录区分待运行验收，全程不编译。

- [项目流程逐项修复与验收](project-workflow-fixes-20261117.md)：监察身份/人工审核/页面工具账本/快照错误语义、HTTP 与桌面信号适配、经验候选审核发布及撤回；区分免费回归、本地真实 HTTP 和未完成的 mall/DSH 现场验收。
- [真实电商 AIOps 验收（2026-11-15）](../runtime/ecommerce-aiops-acceptance-20261115/中文验收报告.md)：Django + PostgreSQL + Redis + Celery 商城，10 类零模型预检、24 次正式页面诊断，正常基线 + 8 类故障通过；作者自审，非独立盲测，费用为预留上界。

- [DSH 排查经验、节点与工具参考](dsh-autonomous-investigation-reference-20261117.md)、[配置接线示例](dsh-autonomous-investigation-config.example.env)：按实际调查步骤整理工具、输入输出、失败换路、复现及恢复检查；区分已有配置和待实现接口，本轮仅文档与记录。
- [项目流程梳理与批判](project-workflow-critique-20261117.md)：按现场确认、目标锁定、取证、鉴别、执行记录、判断更新、恢复复核和经验复用八个阶段审查交接契约；含免费复现、确定问题、能力边界和修复顺序。

- [诊断四视图落地与真实报告读取验证](frontend-diagnosis-visuals-20261114.md)：正式前端的报告、采集回放、证据事件链与候选关系图；真实保存运行读取，未新增模型调用。

- [真实前端诊断链路进度](aiops-product-goal-progress-20261106.md)：endpoint、stopped 已有通过场次；normal 未通过，目标暂停，保留各轮失败与费用未知项。

- [诊断测试环境与启用方法](aiops-test-environment.md)：持续三服务场景、真实请求日志、正式页面与独立数据库；默认免费，真实模型单独显式开启。

- [错误下游地址诊断交接修复](wrong-endpoint-handoff-closeout-20261105.md)：修复证据读取误拒、采证前业务请求缺失及自动保存检查重复；388项定向回归通过。未新增真实模型调用，根因判定与修复建议规则仍保持原限制。

- [错误下游地址单次真实诊断](wrong-endpoint-live-result-20261105.md)：模型主动查出11751与正常11750的错配；证据读取工具被调查守卫误拒、业务日志生成晚于旧证据、重复检查与报告收束问题已登记。18请求估算1.022968元，机械及刷新通过，语义待审，不补跑。

- [错误下游地址环境与免费验收](wrong-endpoint-environment-acceptance-20261105.md)：真实启动加载配置、请求转发与正式工具取证；只改文件仍失败、重启应用后恢复。19条观测、176项回归通过，0模型调用。

- [运维 Agent 测试反馈循环](aiops-investigation-test-loop-20261104.md)：按场景、证据、模型决策、执行、证据消费、报告和人审找最早断点，只做最小修复与离线回归；真实调用单独授权。

- [一次获批续测：自主补查与执行交接缺口](question-check-live-continuation-result-20261104.md)：模型读停止日志后主动查应用报错与监听，末轮想查入口日志却漏交执行字段；流程和机械通过，调查仍有缺口、人审pending。8请求估算0.264546元，最新718条/累计预留23.058792元；710未知及全额预留保持，单次例外已使用，不自动补跑。

- [问题与检查交接后真实验证](question-check-live-result-20261104.md)：模型主动取得停止日志，随后请求710等响应头超时、未知用量守卫阻断兜底与后续决策；本场未完成，新交接输入未实际发送，问题与失败保留。最新710条/累计预留22.794246元，新增1条未知用量，不自动补跑。

- [未决问题与检查结果交接](question-check-closeout-20261104.md)：请求前集中呈现问题、查询结果与限制、可用来源和守卫拒绝原因；544项相关回归，零真实调用，模型自主效果仍未验证。

- [候选交接修复后单场真实验证](candidate-handoff-live-result-20261104.md)：正常收尾、无依据重复日志被拦住；模型仍提重复检查，自主原因收束未证明。12次请求估算0.423652元，人审待完成，原失败保留。

- [候选判断与节点交接修复](candidate-handoff-closeout-20261104.md)：下轮决策明确看到条件裁决和未知限制，无新依据不重读相同日志；保存输入两处对照、526项相关回归，零真实模型，预算终止审计缺陷仍保留。

- [两原因环境真实验证：首场中断](causal-pair-live-result-20261104.md)：原因日志进入模型输入，但候选和复核未收束，单场预算终止且终止行审计失败；14次新增估算0.537610元，第二场未执行，失败保留。

- [能区分原因的测试环境免费收尾](causal-environment-closeout-20261104.md)：修复中间排查误当停止、日志别名契约及8份原文后路径丢失；两种同503、同进程/监听表象的真实原因日志经正式Probe链路可达，686项回归通过，0新增模型。

- [原因证据可达性与自主调查复验](causal-evidence-followup-20261104.md)：免费确认停止日志可被 Probe 取得并进入决策；真实单场读到线索但审计重建失败，保留失败及费用，不补跑。

- [核心事实排序单次真实复测](report-core-order-live-result-20261104.md)：请求670新契约通过，5核心及5固定说明、9引用、关闭重开一致；排序与规则相同，新增估算0.001996元，无额外收益证据。
- [报告核心排序与固定内容保留](report-core-order-closeout-20261104.md)：模型只排核心事实，程序保留日志和采集说明；请求669同输入离线对照、记录哈希与保存后读取回归，零真实模型调用。
- [运维Agent报告改造调研](ops-agent-report-redesign-research-20261104.md)：结合Datadog、Microsoft、HolmesGPT、Dynatrace官方资料，明确完整报告与模型投影分工；本轮仅方案，无新模型或生产修改。
- [单次真实报告编排验收](report-model-acceptance-20261104.md)：真实模型漏5项日志/采集说明，被完整性守卫拒绝；规则回退和关闭重开读取通过，新增估算0.017418元，不追加重跑。
- [证据约束报告模块实施](evidence-grounded-report-closeout-20261104.md)：内部模块、受限编排与规则回退、预算和刷新一致性；离线对照已交付，真实模型效果未验收，已有停止审计失败单列。
- [证据约束的报告模块方案](evidence-grounded-report-design-20261104.md)：官方技术调研及设计时点记录；实施结果见上一项。

- [四点修复后真实模型结果](four-fixes-live-result-20261104.md)：单场定位、日志、审计与刷新通过；结果投影和报告主处理对象仍有不足，新增估算0.394398元。

- [本次四点修复收尾](four-issue-closeout-20261104.md)：修编排窗口、历史审计、候选结果反馈和报告收束；离线回归与原场同输入对照，原失败保留。

- [候选契约单场真实验证](candidate-contract-live-validation-20261104.md)：候选自然出现但条件与身份仍有缺口；单场预算停止、最终状态丢失、无补跑。

- [候选契约与执行链收尾](candidate-contract-closeout-20261104.md)：修复候选检查丢失，补解析前后留痕、结果消费和刷新回归；真实自然候选与机制收益仍待验证。

- [候选全空的逻辑原因](candidate-representation-cause-analysis-20261104.md)：从实际输入、守卫前提议和条件身份追查表达断层，区分场景、契约与调度影响。
- [竞争解释场景设计与门槛](competing-hypothesis-scenario-design-20261104.md)：免费定义同一503下的两种故障层，并将自然候选生成作为付费比较前置门槛。

- [两故障四组收尾与原因分析](fault-pair-preexperiment-closeout-20261103.md)：场景辨别力、候选生成、条件表达和共用调度的限制；执行收尾完成，人审待完成。

- [两故障四组真实预实验结果](fault-pair-preexperiment-result-20261103.md)：八场完成、两机制零改向、费用与后续判断；新八场语义待审。

按用途浏览；当前路线与运行说明保留顶层，论文草稿归入 thesis/、相关工作归入 research/、历史验收归入 history/；引用随目录同步更新。日期记录描述当时的版本和验证，不代表当前版本已通过同样验收。

## 当前配置

- [阿里云 DeepSeek 主通道与官方兜底](aliyun-deepseek-switch-20261103.md)：当前模型选择、GLM 移除范围与瞬态失败兜底规则。

- [当前配置盘点与使用边界](configuration-current-20261027.md)：常规/实验配置、服务、Probe、Docker、知识与未验证项。
- [132个配置字段及直接环境消费者](configuration-fields-20261027.md)：本轮脱敏值、来源、默认值与源码位置。

## 当前路线与机制实现

- [本科毕设实施与学习路线](undergraduate-aiops-roadmap-20261020.md)：目标、阶段、验收与下一步。
- [两故障四组预实验免费阶段](fault-pair-preexperiment-20261103.md)：预设答案核对、机制机会证据、免费预检与真实批次门槛。
- [一次诊断的合理结束与人工处理验收](diagnosis-actionable-closeout-20261103.md)：报告修整和配置错误场人工处理复测。
- [第 1 天：真实诊断调用链](undergraduate-day01-diagnosis-call-chain-20261020.md)。
- [自主调查机制](aiops-investigation-mechanisms-20261022.md)。
- [候选身份延续](aiops-candidate-identity-20261022.md)。
- [免费运维知识与调查页面验收](ops-knowledge-free-verification-20261023.md)：真实 PDF、本地检索、原文追溯与隔离浏览器范围。
- [决策改进记录](aiops-decision-improvements-20261018.md)。
- [开源思路整合记录](aiops-open-source-fusion-implementation-20261018.md)。

## 架构、接口与运行说明

- [贡献指南](CONTRIBUTING.md)、[静态展示站](site/index.html)。

- [API](api.md)。架构与调用链说明以源码为准（`src/main.py`、`src/agent/aiops/graph.py`、`src/agent/aiops/strategies/investigation.py`）。
- [持续监察与接管说明](continuous-monitor.md)：Prometheus `up` 连续样本、故障事件、管理员只读接口、配置方式和当前覆盖边界。
- [调查事件](aiops-events.md)、[运行记录存储](aiops-run-store.md)、[项目目录约定](project-layout.md)。
- [Windows Probe](windows-probe.md)、[配置样例](windows-probe-config.example.toml)、[故障验收说明](windows-probe-fault-acceptance.md)。
- [TermCP 接入](termcp-aiops.md)。
- [全系统自动化测试提示词](全系统自动化测试提示词.md)：每轮自动化测试的触发提示词，按当前源码与实际页面建立功能地图并保存可复核证据。

## 历史验证与实验依据

- [工具部分可用条件下的诊断对照](tool-availability-control-20261111.md)：同一夹具两场真实付费轮次，知识检索工具与规划参考资料"可用 vs 全部停用"的对比、费用口径与三条如实限制（含"知识工具实际未被调用"与"报告未显式标注缺席证据源"——后者已于 2026-12-08 在代码层补齐，见该文第 3 条）。

- [延迟类单一故障的两场真实诊断](latency-fault-20261111.md)：新增"下游响应慢于应用超时"夹具能力后两场付费轮次，均停在 `localized_fault` 且未落到优先对象；含夹具改动、账单、三条观察与六条口径限制（缺"下游响应是否超时"的取证谓词是主要瓶颈）。

- [真实前端页面复跑记录](thesis/真实页面复跑-20261208.md)：首次由 UI 触发的多轮诊断（非脚本夹具驱动）。最初 5 轮用于替换第五章"证据源缺席未进报告"的修复前产物，结论层级为 3 轮 `localized_fault`、1 轮 `unlocated`、1 轮动态分类，无 `confirmed_cause`；第 4 轮暴露 `unlocated` 路径未覆盖并已补（提交 `77dfe4a`）。随后第 5 轮暴露更严重的健康基线误报（外部依赖故障 93%），追查出一条结论层缺陷链并逐项修复（裁判只采信原始返回、剥壳删键名、清理泛词反证、零支持门禁、顿号不断句），第 9、10 轮健康场景输出「结论（未获支持）」，第 11 轮停掉下游构造真故障后正确判「外部依赖故障 82%」（提交 `88429e4`）。2026-12-09 追加第 12–14 轮**带控制器真值的定向场景**：第 12 轮健康现场正确拒答、第 13 轮 `downstream_unreachable` 定位到故障层但停在"端口未监听"、第 14 轮 `localapp_wrong_endpoint` 首次在 UI 路径达到 `confirmed_cause`（配置端口 9165 vs 登记 9164）。第 15 轮（2026-12-09）重查第 13 轮的失败原因，确认不是"非容器进程没有停止确认通道"，而是核对轮自选了容器专用的 `registered_service_stopped`；修复后同场景 69 秒到达 `confirmed_cause / downstream_stopped_after_request`，18 条证据（提交 `8c4611f`）。15 轮合计费用约 2.76 元，截图与报告原文都在 `thesis/shots/`。

- [同一现场四组编排](four-group-orchestration-20261025.md)：独立状态、固定条件、单场预算、历史隔离及失败恢复的免费离线验证。

- [记录消费与四组比较门槛](evaluation-record-consumption-20261025.md)：控制器放行、新自主只读汇总及历史不回填边界。

- [自主实验入口记录完整性](evaluation-record-integrity-20261025.md)：源码与配置、时间、失败、请求及费用口径的免费实现与离线验证。

- [机制第二阶段真实模型冒烟](history/aiops-stage2-real-model-smoke-20261018.md)、[修复复验](history/aiops-stage2-fix-retest-20261018.md)。
- Windows：[本机故障](history/windows-local-fault-verification-20261017.md)、[本机验证](history/windows-local-verification-20261018.md)、[Probe 服务](history/windows-probe-local-service-verification-20261017.md)、[模型验证](history/windows-probe-model-verification-20261017.md)、[页面验证](history/windows-probe-ui-verification-20261017.md)。
- 知识库：[10 月 15 日检查](history/knowledge-base-verification-20261015.md)、[10 月 15 日真实验证](history/knowledge-base-real-verification-20261015.md)、[10 月 16 日真实验证](history/knowledge-base-real-verification-20261016.md)。
- [TermCP 现场验证](history/termcp-aiops-live-verification-20261016.md)、[Windows 验证方案](windows-aiops-proof-plan-20261018.md)。
- [AIOps 能力补全记录](history/AIOps诊断能力补全记录.md)、[修复总结](history/修复工作总结报告.md)、[完成度历史存档](history/项目完成度存档.md)、[GitHub 同步历史核查](history/GitHub同步核查报告.md)。
- `fixtures/` 保存验证用资料，不作为可清理缓存。原始运行证据、失败记录与费用账本继续保存在项目的 `runtime/` 和 `data/`，不在本轮移动。

## 相关工作

- [GitHub AIOps 项目调研](research/github-aiops-reference-review-20261018.md)。
- [Pi-agent 架构与 GitHub 调研](research/pi-agent-architecture-and-github-review-20261020.md)。

## 论文材料与审核记录

论文口径以导师版开题报告为准（题目《基于 LangGraph 的 AIOps 根因诊断 Agent 设计与实现》，五章结构与 36 条文献）。旧口径（旁开式动态分类／1B-2A-3C 三策略、含对数几率信念、孵化复活、两级裁判、双轨报告、本地降级证据源的一组草稿）已于 2026-11-11 从本仓库移除，不再作为写作依据，也不代表当前实现。

- [工程验证与演示材料](thesis/工程验证与演示材料-20261026.md)：免费演示的选定源码、产物与可复现实例清单。
- [材料来源与结论边界](thesis-material-lineage-20261025.md)：审核包与历史观测的来源对应，不得相加为独立实验。
- 人工语义审核底稿：[历史报告逐条审核](thesis/历史报告逐条审核-20261027.md)、[G11 完整场语义审读](thesis/G11完整场语义审读-20261029.md)、[本次真实 G11 调查语义审核](thesis/本次真实G11调查语义审核-20261029.md)。三份均为待审底稿，人工三维维度仍 pending，不代表诊断正确率。

### 论文正文（按导师版五章推进）

| 章 | 文件 | 汉字 | 状态 |
| --- | --- | --- | --- |
| 一、绪论 | [论文-第1章-绪论.md](thesis/论文-第1章-绪论.md) | 5023 | 初稿，背景/研究现状/目标与适用边界 |
| 二、相关技术介绍 | [论文-第2章-相关技术介绍.md](thesis/论文-第2章-相关技术介绍.md) | 4815 | 初稿，四节齐全，含 36 条参考文献表 |
| 三、系统需求及总体设计 | [论文-第3章-系统需求及总体设计.md](thesis/论文-第3章-系统需求及总体设计.md) | 4324 | 初稿，FR-01~27、NFR-01~07、五层架构与模块划分 |
| 四、系统实现 | [论文-第4章-系统实现.md](thesis/论文-第4章-系统实现.md) | 6021 | 初稿，按五个功能模块写实现 |
| 五、系统测试与结果分析 | [论文-第5章-系统测试与结果分析.md](thesis/论文-第5章-系统测试与结果分析.md) | 7753 | 初稿，四节齐全，用 21 场真实付费轮次作答，并单列历史真实电商补充验收 |

正文五章合计 27936 汉字。第五章按导师版四节写：测试环境与功能测试、不同工具条件下的诊断效果、对照/消融与运行开销、总结与局限。工具"部分不可用"条件已补 2 场、延迟类故障已补注入能力与 2 场、八场人工语义审核已完成，三项全部作为结果与限制写进第五章。12-03 又补九场定向验证（配置 7 + 延迟 2，110 请求 / 5.365542 元）：延迟 2/2、配置 5/7 到达 `confirmed_cause`，据此把"配置类缺谓词"的旧判断改成"谓词本已存在、卡在收束时证据不齐"；补证先做成"差一条时主动要那一条"的提示（提高概率但不保证补齐），随后三场开关打开后的付费运行已在 `policy_selected_check` 与工具轨迹中证实引擎派生补证接管并执行入口日志读取。另单列 2026-11-15 真实电商验收（Django + PostgreSQL + Redis + Celery；10 类零模型预检、24 次正式诊断、正常基线 + 8 类故障通过；287 请求 / 16.488546 元预留），明确不并入本轮统计、不证明机制收益。**机制收益仍无证据、诊断正确率仍不可得、费用仍为预留上界**，均在第五章"不能宣称"清单里逐条写明，未编造结果。

- [参考文献对照-导师版36条.md](thesis/参考文献对照-导师版36条.md)：36 条逐条记录引用位置与核对状态（书目已核 36 / 全文未读 36）。

## 历史记录索引（按时间倒序）

以下为本目录其余按日期命名的过程记录与验收记录，未在上文按主题精选。上文各节是推荐入口，本节保证每个文件都能从这里找到；标题后的日期即记录形成日期，内容反映当时版本，不代表当前版本同样通过验收。

### 2026-11（38 篇）

- [三服务小项目：运维手册、RAG 与 AIOps 实测](ops-rag-aiops-acceptance-20261124.md)
- [工作区分批提交与推送记录](git-batches-20261118.md)
- [当前情况核对](project-status-20261118.md)
- [诊断报告易读化验收](frontend-readable-report-20261114.md)
- [AIOps 工作空间接口迁移与布局构建](frontend-aiops-workspace-20261113.md)
- [前端重建记录](frontend-rebuild-20261113.md)
- [UI 复核遗留问题修复](ui-review-fixes-20261111.md)
- [两故障四组真实预实验（三服务夹具）结果](fault-pair-preexperiment-result-20261110.md)
- [AIOps 真实诊断验收：交接说明](aiops-goal-handover-20261108.md)
- [AIOps goal 小阶段验收方案](aiops-goal-acceptance-plan-20261106.md)
- [根因追查第一版修复](root-cause-first-pass-20261106.md)
- [第一版根因追查真实验证](root-cause-first-pass-live-20261106.md)
- [Agent 交接：错端口场景与评测入口](agent-handoff-20261105.md)
- [请求719—732：证据能力与检查交接核对](investigation-evidence-capacity-audit-20261105.md)
- [真实续测结果：请求 719–732](question-check-live-continuation-result-20261105.md)
- [错误下游地址：根因门槛与单场真实复测](wrong-endpoint-root-cause-live-20261105.md)
- [针对性故障场景已设置并通过免费预检](competing-scenario-gateway-preflight-20261104.md)
- [针对性场景单次真实模型结果](competing-scenario-live-result-20261104.md)
- [调查深度修复与独立配置取证](diagnostic-depth-and-config-snapshot-20261103.md)
- [预算范围与进程生命周期修复](budget-and-process-evidence-20261102.md)
- [候选身份纠正第一步](candidate-identity-correction-20261102.md)
- [DeepSeek 计价预算修复](deepseek-priced-budget-fix-20261102.md)
- [四组续测准备](four-group-continuation-preparation-20261102.md)
- [正常与两类故障小阶段收尾](healthy-fault-closeout-20261102.md)
- [最终三场语义审核](healthy-fault-semantic-review-20261102.md)
- [身份拒绝后日志扩读复验（5 元额度）](identity-log-expansion-retest-result-20261102-b.md)
- [身份拒绝后日志扩读真实复验](identity-log-expansion-retest-result-20261102.md)
- [真实下游故障诊断结果](real-downstream-diagnosis-result-20261102.md)
- [2026-11-02 真实下游故障语义审核包](real-downstream-diagnosis-review-20261102.md)
- [候选机会提示修复后定向复验](candidate-opportunity-retest-failure-20261101.md)
- [E2 两故障四组预实验准备](e2-fault-pair-preflight-20261101.md)
- [E2 两故障四组预实验执行结果](e2-fault-pair-result-20261101.md)
- [四组真实预实验结果](four-group-5cny-result-20261101.md)
- [公开诊断报告一致性修复](public-report-consistency-fix-20261101.md)
- [候选机会提示定向复验](targeted-candidate-opportunity-retest-20261101.md)
- [定向 G11 真实复验结果](targeted-g11-retest-result-20261101.md)
- [机制适用场景现场控制器预检](targeted-mechanism-live-preflight-20261101.md)
- [定向机制免费验收](targeted-mechanism-preflight-20261101.md)

### 2026-10（61 篇）

- [规划能力、知识库范围与结构化诊断核对](agent-capability-and-knowledge-scope-20261030.md)
- [具体检查链路的 G11 单场验收范围](concrete-g11-retest-protocol-20261030.md)
- [新版具体检查链路 G11 单场结果](concrete-g11-retest-result-20261030.md)
- [具体检查参数与结果消费](concrete-investigation-checks-20261030.md)
- [DeepSeek 单次连通复验](deepseek-connectivity-20261030.md)
- [DeepSeek 正式调查入口免费核对](deepseek-formal-entry-preparation-20261030.md)
- [DeepSeek G11 修复后单场实测](deepseek-g11-fixed-retest-20261030.md)
- [DeepSeek G11 单场真实测试与审核（历史 19 请求场）](deepseek-g11-result-20261030.md)
- [五元预算四组预实验：首场停止与免费修复](four-group-5cny-result-20261030.md)
- [四组请求预算入口与有限预实验方案](four-group-request-budget-20261030.md)
- [能力边界修复后 G11 单场复验准备](g11-boundary-fixes-retest-protocol-20261030.md)
- [能力边界修复后 G11 单场复验结果](g11-boundary-fixes-retest-result-20261030.md)
- [G11 候选契约与重复查询修复](g11-candidate-and-repeat-fixes-20261030.md)
- [G11 免费边界修复与核对](g11-free-boundary-fixes-20261030.md)
- [G11 人工审核登记与后续修复](g11-review-followup-fixes-20261030.md)
- [真实 G11 报告逐项审核对照](g11-semantic-review-20261030.md)
- [候选身份错误后的独立现场补查修复](identity-followup-recovery-20261030.md)
- [独立补查修复后真实复验](identity-followup-retest-result-20261030.md)
- [机制场景与四组流程接入](mechanism-scenarios-four-groups-20261030.md)
- [预测、调查与报告链路收尾](prediction-report-boundaries-20261030.md)
- [已保存检查连续性：真实模型与现场复验](saved-check-live-retest-result-20261030.md)
- [身份提议拒绝后继续已保存的合法检查](saved-check-recovery-20261030.md)
- [模型预算拦截原因区分](budget-stop-reasons-20261029.md)
- [下游进程与日志补查验收](downstream-observation-mapping-20261029.md)
- [下游补查报告与页面链路核验](downstream-report-flow-20261029.md)
- [新策略 G11 单场真实复验协议](g11-new-strategy-retest-protocol-20261029.md)
- [新策略 G11 单场真实复验结果](g11-new-strategy-retest-result-20261029.md)
- [有检查继续查，停止逐项说明缺口](investigation-stop-coverage-20261029.md)
- [未核实因果解释的公开输出边界](public-diagnosis-causal-claims-20261029.md)
- [DeepSeek对照凭据核对](deepseek-comparison-preflight-20261028.md)
- [GLM分层排障与历史对照](glm-layered-diagnosis-20261028.md)
- [GLM 失败根因定位与 prompt 形态修复](glm-system-only-prompt-fix-20261028.md)
- [模型请求诊断记录与受限复验方案](model-request-diagnostics-20261028.md)
- [RightAPI 历史请求费用核对](rightapi-cost-audit-20261028.md)
- [超时请求schema核对与最小对照](rightapi-schema-audit-20261028.md)
- [单次历史模型请求复验准备](rightapi-single-replay-20261028.md)
- [请求头与代理路径免费核对](rightapi-transport-audit-20261028.md)
- [模型瞬态失败收束](timeout-recovery-20261028.md)
- [普通问答与Agent统一GLM](glm-default-switch-20261027.md)
- [四类检查状态的正式输出与浏览器验收](probe-summary-flow-20261027.md)
- [免费演示与案例讲述](free-demo-walkthrough-20261026.md)
- [免费工程验收与三类场景窗口记录](free-readiness-20261026.md)
- [调查证据与下一检查：当前代码浏览器回放验收](investigation-browser-replay-20261026.md)
- [调查卡片证据定位与不完整结果提示](investigation-evidence-navigation-20261026.md)
- [Probe 摘要状态与错误边界](probe-summary-semantics-20261026.md)
- [完整控制器的观测边界预检](controller-boundary-preflight-20261025.md)
- [四组历史逐场结果与检查代价](mechanism-run-summary-20261025.md)
- [组间现场观测隔离的免费核对](probe-observation-isolation-20261025.md)
- [诊断评分与人工审核口径的免费核验](diagnostic-review-20261024.md)
- [人工处理建议与输出一致性免费验收](manual-recommendations-20261024.md)
- [相同503的正式结论边界修复与免费重放](matching-503-conclusion-boundaries-20261024.md)
- [相同入口503、不同现场原因的故障验收](matching-503-faults-20261024.md)
- [相同503完整输出链路的免费验收](matching-503-output-flow-20261024.md)
- [机制行为评分与历史现场核对](mechanism-behavior-20261024.md)
- [Agent 知识消费与现场证据边界验收](agent-knowledge-consumption-20261023.md)
- [G11 真实模型小规模复验协议（待费用授权）](aiops-g11-smoke-protocol-20261023.md)
- [免费完整控制器预检验收](controller-free-preflight-20261023.md)
- [故障控制器知识条件留痕与变化阻断](knowledge-conditions-audit-20261023.md)
- [固定知识条件与四组机制联合核验](knowledge-mechanism-groups-20261023.md)
- [故障预检知识源接线与来源核验](knowledge-preflight-source-20261023.md)
- [四组机制与真实 Probe/MCP 联合核验](live-probe-mechanisms-20261023.md)

## 本机材料与清理边界

- 可再生缓存可删除；源码、测试、测试夹具、依赖锁文件、现用配置、数据库和实验原始记录需要保留。
- `logs/` 接收服务和运行脚本日志；`logs/legacy/` 保存从根目录归类的旧日志。后续运行可能重新生成缓存。
- 2026-10-23 的个人材料与一次性产物已分类保存在项目外的 `D:/ragPdfSystem++agent-archive/2026-10-23/`；各次迁移清单保存在对应归档目录中。此路径是本机位置，不是其他开发者的运行依赖。
- `local/` 保存被历史评审引用的本机 Code Wiki（`CODE_WIKI.md`）；此目录不进入 Git 提交，不能视为新验证结果。此处的选题材料 `毕设选题说明.md`（旧旁开式动态分类口径）已于 2026-11-11 随旧论文口径清理本机删除，论文口径改以导师版开题报告为准。
