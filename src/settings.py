import os
from pathlib import Path
from typing import Optional
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    APP_NAME: str = "RAG-PDF-System"
    APP_ENV: str = "development"
    DEBUG: bool = True
    API_PREFIX: str = "/api/v1"

    BASE_DIR: Path = Path(__file__).resolve().parent.parent
    UPLOAD_DIR: Path = BASE_DIR / "data" / "raw"
    PROCESSED_DIR: Path = BASE_DIR / "data" / "processed"
    VECTOR_DIR: Path = BASE_DIR / "data" / "vectors"

    SECRET_KEY: str = ""  # 必须从环境变量或 .env 填;留空则启动报错
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 480  # 安全最佳实践: 8 小时，平衡可用性与安全

    # —— 用户角色 ——
    # 角色取值: user（普通）、auditor（审计，可读证据原文）、admin（管理员，可改他人角色）。
    # ADMIN_USERNAMES: 逗号分隔的用户名，登录时若命中则自动提为 admin。
    # 这是首个管理员的引导口：系统不自建默认账号，避免"默认口令进后台"。
    ADMIN_USERNAMES: str = ""

    @property
    def ADMIN_USERNAME_SET(self) -> set[str]:
        return {name.strip() for name in self.ADMIN_USERNAMES.split(",") if name.strip()}

    # —— CORS / Host 白名单(生产环境安全)——
    # 逗号分隔的显式来源/域名列表。生产环境 main.py 从这里读取,不允许通配 "*".
    # 例:ALLOWED_ORIGINS="https://app.example.com,https://admin.example.com"
    ALLOWED_ORIGINS: str = ""
    ALLOWED_HOSTS: str = "*"  # TrustedHostMiddleware 白名单(仅生产启用)

    DASHSCOPE_API_KEY: Optional[str] = None
    # 未显式指定LLM_API_BASE时的兼容接口回退地址；Agent与非Qwen RAG均可消费。
    # ChatTongyi使用原生SDK，不从这里选择接口地址。
    DASHSCOPE_API_BASE: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"

    # —— LLM 供应商切换(2026-10-09 新增,支持 DeepSeek 官方 API)——
    # 基础工厂可配置切换；实验入口的供应商白名单、费率与工具兼容性须另行核验。
    #   LLM_API_BASE: 显式指定时优先于各供应商默认地址(DASHSCOPE_API_BASE / deepseek 默认)
    #   LLM_API_KEY : 显式指定时优先;否则依次回退 DEEPSEEK_API_KEY → DASHSCOPE_API_KEY
    # 兼容性: 两者都不设置时,行为与旧版完全一致(走 DASHSCOPE_API_BASE + DASHSCOPE_API_KEY)。
    LLM_API_BASE: Optional[str] = "https://dashscope.aliyuncs.com/compatible-mode/v1"  # 当前默认兼容服务；凭据只从私有配置读取
    LLM_API_KEY: Optional[str] = None      # OpenAI兼容服务凭据，只保存于私有配置
    DEEPSEEK_API_KEY: Optional[str] = None # 备选变量名(给只认这个名字的场景)
    # 主兼容服务发生瞬态故障时的官方 DeepSeek 兜底；没有密钥时自动禁用。
    LLM_FALLBACK_API_BASE: Optional[str] = "https://api.deepseek.com"
    LLM_FALLBACK_API_KEY: Optional[str] = None
    LLM_FALLBACK_MODEL: Optional[str] = "deepseek-v4-flash"
    LLM_FALLBACK_ENABLED: bool = True

    # 模型与向量维度必须匹配现有索引；价格、额度及供应商可用性需单独核实。
    # 换embedding必须核对MILVUS_DIMENSION及现有索引；不自动重建。
    EMBEDDING_MODEL: str = "qwen3.7-text-embedding"
    EMBEDDING_BATCH_SIZE: int = 20
    EMBEDDING_MAX_BATCH_SIZE: int = 25
    # OpenAI 兼容嵌入服务(2026-10-13 新增; 如硅基流动 https://api.siliconflow.cn/v1):
    # 与 EMBEDDING_API_KEY 同时配置时优先启用, 否则回退 DashScope(见 src/embedding/__init__.py)
    EMBEDDING_API_BASE: Optional[str] = None
    EMBEDDING_API_KEY: Optional[str] = None
    LLM_MODEL: str = "deepseek-v4.1-flash-1017"  # RAG默认模型；可用性以所选供应商实测为准
    # Agent使用OpenAI兼容工厂；默认值不代表供应商当前提供该模型或存在免费额度。
    # 普通问答与Agent默认统一阿里云 DeepSeek；实验profile仍可独立覆盖。
    AGENT_MODEL: str = "deepseek-v4.1-flash-1214"  # Agent主推理；实际兼容性需按供应商验证
    AGENT_MODEL_SIMPLE: str = "deepseek-v4.1-flash-1214"  # 简单意图、分类与路由

    # —— Agent 是否关闭模型 thinking 模式(2026-10-10 新增)——
    # 背景: DeepSeek thinking 模型拒绝"强制 tool_choice",导致 with_structured_output
    # (method="function_calling") 400 报错并降级成正则抠 JSON。实测关闭 thinking 后
    # 原生强制工具调用直接可用(见 scripts/_probe_structured_fix2.py 结论)。
    # 仅对支持的供应商(DeepSeek)生效;换回保留推理能力的模型时置 False 即可。
    AGENT_DISABLE_THINKING: bool = True

    # —— 证据裁判 LLM（动态分类策略用）——
    # 开启后 EvidenceJudge 用 LLM 语义判断观测对假设的支持/矛盾关系，
    # 可理解同义词、否定句与隐含证据（修复对抗测试 synonym_blind / negation_trap）。
    # 默认关闭：保证单测确定性；开启后 LLM 不可用/失败会自动降级到规则关键词。
    ENABLE_LLM_EVIDENCE_JUDGE: bool = False
    EVIDENCE_LLM_MODEL: str = "deepseek-v4.1-flash-1214"  # 仅裁判开关启用时使用

    # 前端RAG模型白名单与显示名逐项对应；不表示当前供应商可用性或免费额度。
    AVAILABLE_MODELS: str = (
        "deepseek-v4.1-flash-1017"
    )
    MODEL_DISPLAY_NAMES: str = (
        "DeepSeek-V4.1-Flash-1017"
    )

    MILVUS_HOST: str = "localhost"
    MILVUS_PORT: int = 19530
    MILVUS_COLLECTION_NAME: str = "rag_documents_v2"
    MILVUS_DIMENSION: int = 1024  # 2026-10-10: 随 EMBEDDING_MODEL 切 qwen3.7-text-embedding(1024维)
    # 2026-12-02: 降级后重连。原实现只在 __init__ 判一次，Milvus 启动慢/重启一次就
    # 整个进程生命周期走本地库，且本地库只写不读、与 Milvus 永久分叉。
    MILVUS_RECONNECT_SECONDS: float = 30.0  # 0 = 不重连

    REDIS_URL: str = "redis://localhost:6379/0"
    RABBITMQ_HOST: str = "localhost"
    RABBITMQ_PORT: int = 5672
    RABBITMQ_USER: str = "guest"
    RABBITMQ_PASSWORD: str = "guest"
    
    # MinIO Config
    MINIO_ENDPOINT: str = "localhost:9000"
    MINIO_ACCESS_KEY: str = "minioadmin"
    MINIO_SECRET_KEY: str = "minioadmin"
    MINIO_BUCKET_NAME: str = "rag-documents"
    MINIO_SECURE: bool = False

    # SQL Database
    DATABASE_URL: str = "sqlite:///./rag_system.db"
    
    # RAG Config
    # 这三项此前只声明不生效（全仓零引用），真正生效的是 worker 的硬编码兜底和
    # rag_service 的 DEFAULT_TOP_K。现已接线，取值保持与接线前的实际行为一致：
    # TOP_K 原声明 20，但聊天链路实际一直用 5，为避免改完默认检索条数翻四倍，这里对齐为 5。
    CHUNK_SIZE: int = 1000
    CHUNK_OVERLAP: int = 200
    TOP_K: int = 5
    # MCP 知识库结果低于该分数时视为无可靠匹配，避免把无关资料硬套进诊断。
    RAG_MIN_SCORE: float = 0.10
    # 问答接口（/api/v1/chat/）的知识库来源下限。与 MCP 的 0.10 分开是因为两者
    # 分数分布不同：2026-11-24 现场记录里真实可答问题最低 0.489，手册中不存在的
    # 提问最高只有 0.253，0.30 能分开且不会误伤正常问答。
    RAG_CHAT_MIN_SCORE: float = 0.30
    
    # Rerank Config
    ENABLE_RERANK: bool = True
    RERANK_MODEL: str = "qwen3.7-text-rerank"  # 在线重排；额度与价格须独立核对
    RERANK_TOP_N: int = 5

    # —— 诊断经验注入(AIOps planner) ——
    # 2026-09-16 知识噪声修复: 检索源白名单 + 相关性阈值。
    #   EXPERIENCE_KB_IDS: 逗号分隔的 KB id, 仅检索指定的运维案例库(空=全部知识库)。
    #     背景: 知识库混有功能测试上传的"运维排查手册"(kb 1/2/3/17), 其内容
    #     ("CPU 高→应用死循环/GC 停顿")与诊断根因相悖, 污染 planner 规划路径(202 盲测误判)。
    #   EXPERIENCE_MIN_SCORE: 经验 chunk 相关性下限(余弦相似度), 低于阈值不注入。
    EXPERIENCE_KB_IDS: str = ""
    EXPERIENCE_MIN_SCORE: float = 0.30
    
    # Multi-hop Config
    ENABLE_MULTI_HOP: bool = True
    MAX_HOP: int = 3

    # —— AIOps Agent Config ——
    # Phase 3 动态分类策略开关
    ENABLE_DYNAMIC_CLASSIFICATION: bool = False

    # —— 工具调用守卫层（B1，src/agent/aiops/tool_guards.py）——
    # 逗号分隔的守卫停用列表（空=全开）。论文消融/定位用。
    # 可选值: topic_alignment / generic_filter / metric_time_anchor / change_time_anchor
    DISABLED_TOOL_GUARDS: str = ""

    # —— LLM 调用统一重试（B5，src/agent/aiops_llm.py）——
    # 瞬态错误(429/5xx/连接超时)指数退避重试; False=单次调用(旧行为,回归兼容)
    ENABLE_LLM_RETRY: bool = True
    LLM_RETRY_MAX_ATTEMPTS: int = 3

    # —— 上下文压缩（B2a，src/agent/aiops/compaction.py）——
    # True 时: 超过阈值步数的诊断历史改走"旧步骤摘要+近步骤详情"; False=旧口径(最近5步×150字)
    ENABLE_CONTEXT_COMPACTION: bool = False

    # —— 技能路由（B2b，src/agent/aiops/skills.py）——
    # True 时: planner 按征兆懒加载 Top-2 技能卡; False=全量注入 9 卡(旧行为)
    ENABLE_SKILL_ROUTING: bool = False

    # —— 步级快照（B3，aiops_step_snapshots 表）——
    # True 时: 每步节点输出摘要落库（回放/审计）; False=不写（默认,零开销）
    ENABLE_STEP_SNAPSHOTS: bool = False

    # —— 证据裁判采信原始工具返回（2026-10-12 命中率根因修复）——
    # 背景: executor 存进 past_steps 的是 LLM 写的自然语言总结, 原始日志里的鉴别
    #       关键词(kubelet/evicted/OOMKilled、dial tcp/connection refused)被转述稀释成
    #       中文通用词, 规则裁判关键词匹配失效 → 全倒向"外部依赖故障"(实测命中率 25%)。
    # True 时: 证据裁判优先采信 state.raw_evidence(未加工的原始工具返回),
    #          转述文本仅作补充; False=沿用旧行为(只吃转述, 回归兼容)。
    # 2026-12-08 起默认 True: 配套的"原始返回剥壳"(_strip_payload_shell)已堵住
    #   `query` 回显、调用 ID 的 UUID 片段、JSON 键名这三类伪命中, 否则打开会
    #   把"我们怎么问的"读成"现场是什么样"。
    ENABLE_RAW_EVIDENCE_FOR_JUDGE: bool = True

    # —— 信念 softmax 温度（置信度校准，2026-10-12）——
    # 竞争归一时 logits 除以该温度：1.0=旧行为(不校准)；>1=平滑，抑制"证据真空下
    # 7 条相近先验被 softmax 放大成 99% 虚高置信度"（实测"0 证据却 99%"）。
    # 仅在 ENABLE_CONFIDENCE_CALIBRATION 开启时生效。
    ENABLE_CONFIDENCE_CALIBRATION: bool = False
    BELIEF_SOFTMAX_TEMPERATURE: float = 3.0

    # —— 历史策略消融开关（仅实验用；生产保持全 False）——
    # 仅用于旧动态分类实现。保护开关同时影响弱信号与复活，不能作为当前四组主实验开关。
    # 当前四组沿用同一InvestigationStrategy，仅切换下方两个INVESTIGATION_*机制。
    ABLATION_DISABLE_HYPOTHESIS_PROTECTION: bool = False
    ABLATION_DISABLE_EVIDENCE_GATE: bool = False
    ABLATION_DISABLE_DEGRADATION_LABEL: bool = False

    # 自主调查的独立机制；不复用同时控制弱信号和复活的旧消融开关。
    INVESTIGATION_HYPOTHESIS_PROTECTION: bool = True
    INVESTIGATION_CONTRADICTION_TRIGGER: bool = True
    INVESTIGATION_PROTECTION_STEPS: int = Field(default=2, ge=0, le=8)
    # 有限预期成立但模型漏写具体查询时，由引擎按该预期派生出唯一一条核查；
    # 仍要过参数、范围、进度与重复采样全部闸门，不写入候选本身。
    INVESTIGATION_DERIVED_PROTECTION_CHECK: bool = True

    # —— 多智能体协同（Supervisor / HITL / 并行观测）——
    # Supervisor 统一入口：注册 /supervisor/chat 端点，前端显示"统一入口"开关
    ENABLE_SUPERVISOR: bool = False
    # 人在回路（HITL）：诊断结论在 respond 前中断，等待人工审批后恢复
    ENABLE_HITL: bool = False
    # pending_review 挂起超时（秒），超时自动落库为"已出草稿、未人工确认"
    HITL_TTL_SECONDS: int = 600
    # 并行观测采集：executor 对可并行的观测步骤并发执行（指标/日志）
    ENABLE_PARALLEL_OBSERVATION: bool = False

    # Memory Config
    SHORT_TERM_MEMORY_TTL: int = 3600  # 1 hour
    LONG_TERM_MEMORY_COLLECTION: str = "user_memory"
    MEMORY_HISTORY_LIMIT: int = 10

    # —— MCP 工具服务地址(单一事实来源)——
    # 运维 Agent 通过这些 URL 连到独立运行的 MCP 工具进程,只认 URL、不 import 服务端代码
    # (客户端-服务端解耦,这样将来 Mock→真实 只改地址、不动 Agent)。
    # 本地 FastMCP 用 streamable_http;键名(monitor/cls)即 MultiServerMCPClient 里的 server_name。
    # 注意: 端口避开 Windows 保留段(7911-8010,Hyper-V/WSL 动态占用),否则撞 winerror 10013。
    MCP_MONITOR_URL: str = "http://127.0.0.1:8104/mcp"  # 指标服务: query_cpu_metrics / query_memory_metrics
    MCP_CLS_URL: str = "http://127.0.0.1:8103/mcp"      # 日志服务: search_topic_by_service_name / search_log
    MCP_RAG_URL: str = "http://127.0.0.1:8105/mcp"  # 知识库检索: search_knowledge_base / list_knowledge_bases
    MCP_CHANGE_URL: str = "http://127.0.0.1:8106/mcp"  # 变更/发布事件: search_changes / search_batch_changes / get_change_detail
    # 容器运行时证据(只读): docker_containers / docker_container_logs / docker_events。
    # 留空 = 不注册该 MCP 服务;本机容器采集由 CONTAINER_EVIDENCE_ENABLED 单独控制。
    MCP_DOCKER_URL: str = ""
    # 受限现场诊断 MCP。服务必须部署在目标诊断环境内，并由容器/账户提供真实隔离。
    MCP_DIAGNOSTIC_URL: str = "http://127.0.0.1:8107/mcp"
    DIAGNOSTIC_ENABLED: bool = False
    DIAGNOSTIC_TOKEN: str = ""
    DIAGNOSTIC_TARGET_CATALOG: str = "{}"  # 服务入口/依赖关系 JSON，仅作定位上下文
    MCP_TERMCP_URL: str = "http://127.0.0.1:18766/mcp"  # 受控终端 MCP 代理
    TERMCP_ENABLED: bool = False
    TERMCP_APPROVAL_API_URL: str = "http://127.0.0.1:18766"
    TERMCP_UI_URL: str = "http://127.0.0.1:18765"
    TERMCP_SSH_PROFILE: str = "test-target"
    AIOPS_CHECKPOINT_DB_PATH: str = "data/aiops_checkpoints.sqlite"

    # —— Windows Probe（只读现场证据；默认关闭，启用前需配置独立网关 token）——
    PROBE_ENABLED: bool = False
    PROBE_TARGET_ID: str = "windows-local-01"
    PROBE_TOKEN: str = ""
    PROBE_TLS_VERIFY: bool = True
    MCP_PROBE_URL: str = "http://127.0.0.1:18767/mcp"
    PROBE_EVIDENCE_DIR: str = "data/aiops-evidence"
    PROBE_NETWORK_BASELINE_DEPENDENCY: str = ""

    # —— Monitor MCP 生产化后端(Mock→Prometheus 双轨,见 docs/MCP生产化改造方案.md)——
    # MONITOR_BACKEND: "mock"(默认,演示剧本) 或 "prometheus"(真实监控查询)
    # PROMETHEUS_URL 配置后且 MONITOR_BACKEND=prometheus 时,指标查询走 Prometheus HTTP API;
    # 工具名/参数/返回结构不变,Agent 侧零改动;不可达时**不回退 mock**,如实返回
    # data_source=unavailable(见下方生产纪律)。
    MONITOR_BACKEND: str = "mock"
    PROMETHEUS_URL: str = ""
    # 生产纪律(2026-10-10): 配置了真实后端(指标 MONITOR_BACKEND=prometheus / 日志
    # CLS_BACKEND=elasticsearch)却不可达时,**一律不回退 Mock** —— 宁可如实返回
    # "数据不可用",也不拿编造的指标/日志当真实证据(实测中 Mock 日志的 OOM 堆栈
    # 曾让 Agent 编出错误根因)。
    # PromQL 模板,{service} 放在引号内作为值占位(经 service_map 展开、正则及字符串转义);
    # 标签键(instance/service/pod...)随监控栈而变,生产集群需按实际调整 —— 用
    # scripts/discover_prometheus_metrics.py 可自动发现指标名与服务名所在标签。
    PROMETHEUS_CPU_PROMQL: str = (
        'clamp_min(100 - avg by (instance)(rate(node_cpu_seconds_total{mode="idle", '
        'instance=~"{service}.*"}[5m])) * 100, 0)'
    )
    # 内存模板同样带 {service} 过滤: 不加就变成"整机内存",会被 Agent 误当成该服务的内存
    # (宁可如实返回空点,也不给出张冠李戴的指标)
    PROMETHEUS_MEMORY_PROMQL: str = (
        '100 * (1 - node_memory_MemAvailable_bytes{instance=~"{service}.*"} '
        '/ node_memory_MemTotal_bytes{instance=~"{service}.*"})'
    )
    PROMETHEUS_TIMEOUT_SECONDS: float = 5.0
    # Prometheus 鉴权 / TLS(真实环境常启用;三项全留空 = 匿名直连,仅内网可信网络可用)
    PROMETHEUS_USERNAME: str = ""
    PROMETHEUS_PASSWORD: str = ""
    PROMETHEUS_BEARER_TOKEN: str = ""  # 设置后优先于 Basic Auth(如前置网关/Thanos 场景)
    PROMETHEUS_VERIFY_SSL: bool = True  # 自签证书的内网环境可置 False

    # —— 故障类型规则引擎的确定性采集（不依赖模型是否调用工具）——
    # 指标: PROMETHEUS_URL 非空且开关开启时,诊断收尾按白名单表达式补采主机字段。
    METRICS_EVIDENCE_ENABLED: bool = True
    # 容器: 打开后用本机 docker CLI 只读采集容器状态(默认关闭,避免在无 Docker 环境多一次调用)。
    CONTAINER_EVIDENCE_ENABLED: bool = False
    # Kubernetes: 打开后用 kubectl 只读采集 Pod/事件/节点/Endpoints/PVC/CoreDNS/控制面/HPA。
    # 只执行 get 与 get --raw /readyz；无 kubectl 或无集群权限时按缺失处理，不伪造字段。
    K8S_EVIDENCE_ENABLED: bool = False
    K8S_KUBECTL: str = "kubectl"   # kubectl 可执行文件名或绝对路径
    K8S_NAMESPACE: str = ""        # 留空 = 全部命名空间；填写则只看该命名空间
    K8S_TIMEOUT_SECONDS: float = 15.0
    # 读取 CNI / 服务网格注入器的 Pod 日志（只读 kubectl logs）；默认关闭。
    K8S_COMPONENT_LOGS_ENABLED: bool = False
    # etcd 指标端点（如 https://127.0.0.1:2381/metrics）；留空不采集。
    # 自签证书环境需显式允许跳过校验，生产应改用受信 CA。
    K8S_ETCD_METRICS_URL: str = ""
    K8S_ETCD_TOKEN: str = ""
    K8S_ETCD_VERIFY_TLS: bool = False
    # 期望镜像摘要：{"镜像仓库前缀": "sha256:..."}；配置后才比对运行镜像摘要。
    K8S_EXPECTED_IMAGE_DIGESTS: str = "{}"
    # —— 云 API（只读）——
    # 默认关闭。开启后按厂商只读接口采集云盘/配额/审计/KMS 事实；无凭据时字段保持 unknown。
    CLOUD_EVIDENCE_ENABLED: bool = False
    CLOUD_PROVIDER: str = "aliyun"
    CLOUD_REGION: str = ""
    CLOUD_ACCESS_KEY_ID: str = ""
    CLOUD_ACCESS_KEY_SECRET: str = ""
    CLOUD_API_TIMEOUT_SECONDS: float = 8.0
    CLOUD_INSTANCE_IDS: str = ""       # 逗号分隔的 ECS 实例 ID（用于云盘状态）
    CLOUD_KMS_KEY_IDS: str = ""        # 逗号分隔的 KMS KeyId（只读 DescribeKey 探测）
    CLOUD_QUOTA_PRODUCT_CODES: str = ""  # 逗号分隔的产品代码，如 ecs,vpc
    # 中间件: 打开后只读采集 Redis INFO 与 RabbitMQ 管理 API 的队列积压。
    # 两者都依赖本机可达的实例; 采集失败按缺失处理, 不伪造内部指标。
    MIDDLEWARE_EVIDENCE_ENABLED: bool = False
    # RabbitMQ 管理 API(15672); 留空 = 不采集消息队列内部指标。
    RABBITMQ_MGMT_URL: str = ""
    # 数据库: 打开后对运行中的 MySQL 容器执行只读状态查询(连接数、锁等待、只读、复制)。
    DB_EVIDENCE_ENABLED: bool = False
    # TLS: 只对显式配置的目标做握手与证书校验，避免扫描未授权地址。
    TLS_EVIDENCE_ENABLED: bool = False
    TLS_EVIDENCE_TARGETS: str = ""  # 形如 "example.com:443,10.0.0.5:8443"
    # JVM: 对显式配置（或镜像名含 java/jdk 的）运行中容器抓线程转储，用于死锁/阻塞判定。
    JVM_EVIDENCE_ENABLED: bool = False
    JVM_EVIDENCE_TARGETS: str = ""  # 容器名，逗号分隔；留空按镜像名自动发现
    # 灰度实测流量比例：需要网关/服务网格按版本打标。默认关闭；没有数据源时字段保持
    # unknown，不允许用计划比例顶替实测值。
    CANARY_TRAFFIC_ENABLED: bool = False
    # PromQL 模板，{service} 会被替换为变更记录里的服务名；查询结果应为 0–1 的比例。
    CANARY_TRAFFIC_METRIC: str = ""

    # Continuous service health monitoring is opt-in. Targets are explicit
    # service names resolved through SERVICE_ALIASES; no mock samples are used.
    OPS_WATCH_ENABLED: bool = False
    OPS_WATCH_SERVICES: str = ""
    OPS_WATCH_INTERVAL_SECONDS: int = 30
    OPS_WATCH_STALE_AFTER_SECONDS: int = 120
    OPS_WATCH_AUTO_DIAGNOSE: bool = False
    OPS_WATCH_PROBE_CONFIG: str = ""
    OPS_WATCH_PROBE_CHECKS: str = "{}"

    # —— 存量文档超时回收（见 src/services/document_watchdog.py）——
    # 派发前的 Worker 探活只挡住新上传；已经卡在队列里、或 Worker 处理途中被杀掉的
    # 文档会永久停在 status=0/1。这里按 updated_at 判龄，超时后重新派发一次。
    # 引擎直接派生“补缺口”的那一次读取（链差一条且模型提不出检查时）。
    # 它以“策略选定检查”参与本轮，机制审计记为 policy_preempted，
    # 不产生无候选的执行事件（2026-12-03 预检 31 例全通过）。
    CAUSE_GAP_CHECK_ENABLED: bool = True
    DOCUMENT_WATCHDOG_ENABLED: bool = True
    DOCUMENT_STALE_AFTER_SECONDS: int = 900  # 15 分钟没有状态变化即视为卡住
    DOCUMENT_WATCHDOG_INTERVAL_SECONDS: int = 300
    DOCUMENT_WATCHDOG_BATCH: int = 20  # 每轮最多回收条数，避免一次灌爆队列

    # —— RAG 知识源采集(connectors,见 docs/MCP生产化改造方案.md §5)——
    # MinIO 知识源: 扫描该桶内 .md/.txt 文档注入知识库(与文档备份桶 rag-documents 可不同)
    MINIO_SOURCE_BUCKET: str = "rag-documents"

    # —— CLS MCP 生产化后端(Mock→Elasticsearch 双轨,见 docs/MCP生产化改造方案.md §4.2)——
    # CLS_BACKEND: "mock"(默认,演示剧本) 或 "elasticsearch"(真实日志平台)
    # 配置 CLS_ES_URL 且 CLS_BACKEND=elasticsearch 时,日志查询走 ES;不可达时**不回退 mock**,
    # 如实返回 data_source=unavailable(见上方生产纪律)。
    CLS_BACKEND: str = "mock"
    CLS_ES_URL: str = ""
    # 服务名→日志索引模式;search_topic 用该模式匹配索引,search_log 查具体索引
    CLS_INDEX_PATTERN: str = "{service}-logs-*"
    # 日志文档字段名(真实平台字段映射到 timestamp/level/message)
    CLS_LOG_TIMESTAMP_FIELD: str = "@timestamp"
    CLS_LOG_LEVEL_FIELD: str = "level"
    CLS_LOG_MESSAGE_FIELD: str = "message"
    CLS_TIMEOUT_SECONDS: float = 5.0
    # 日志采集中断检测（OB03）：对指定索引统计前后两个窗口的文档数。
    # 只有"上一窗口有日志、当前窗口为 0"时才产出 ingest_rate=0，避免空闲期误报。
    LOG_INGEST_ENABLED: bool = False
    LOG_INGEST_INDEX_PATTERN: str = ""   # 如 *-logs-*；留空不采集
    LOG_INGEST_TIME_FIELD: str = "@timestamp"
    LOG_INGEST_WINDOW_MINUTES: int = 5
    # 告警风暴（OB05）：优先 Alertmanager v2；未配置时回退 Prometheus /api/v1/alerts。
    ALERT_EVIDENCE_ENABLED: bool = False
    ALERTMANAGER_URL: str = ""
    ALERTMANAGER_TOKEN: str = ""
    ALERT_WINDOW_MINUTES: int = 5
    # 对象存储（MinIO/S3 兼容）健康核对：只读健康端点，不访问桶数据。
    OBJECT_STORAGE_HEALTH_ENABLED: bool = False
    OBJECT_STORAGE_HEALTH_URL: str = ""   # 如 http://127.0.0.1:9000
    # 探测目标类型登记（JSON：{"host:port": "object_store"}），S01 判 5xx 时用来确认目标性质
    PROBE_TARGET_KINDS: str = "{}"
    # 对象存储只读校验（S07）：抽样下载小对象比对 MD5 与 ETag；分片上传的 ETag 跳过
    OBJECT_STORAGE_CHECKSUM_ENABLED: bool = False
    OBJECT_STORAGE_CHECKSUM_SAMPLE: int = 3
    OBJECT_STORAGE_CHECKSUM_MAX_BYTES: int = 8388608
    # 存储配额（S05）：MinIO 管理接口读桶配额，已用字节用 ListObjects 累加
    STORAGE_QUOTA_ENABLED: bool = False
    STORAGE_QUOTA_BUCKETS: str = ""  # 逗号分隔；留空用 MINIO_BUCKET_NAME
    STORAGE_QUOTA_MAX_OBJECTS: int = 5000
    # 数据库删除审计（M13）：解析 binlog 里近 N 分钟的删除行数与涉及表数
    DB_AUDIT_ENABLED: bool = False
    DB_AUDIT_WINDOW_MINUTES: int = 15
    # 配置中心健康端点（M36）：Nacos/Apollo/etcd 的 readiness 均可，200 且非 DOWN 视为健康
    CONFIG_CENTER_HEALTH_URL: str = ""
    CONFIG_CENTER_TOKEN: str = ""
    # 注册中心只读核对（M37）：kind=consul|nacos；配置 service 时读实例数
    REGISTRY_EVIDENCE_ENABLED: bool = False
    REGISTRY_URL: str = ""
    REGISTRY_KIND: str = "consul"
    REGISTRY_SERVICE: str = ""
    REGISTRY_TOKEN: str = ""
    REGISTRY_TIMEOUT_SECONDS: float = 5.0
    # Redis 大 key 采样：单次 docker exec 内 SCAN 后逐个 MEMORY USAGE，0=关闭。
    REDIS_BIGKEY_SAMPLE: int = 50
    # ES 鉴权 / TLS(留空 = 匿名直连;真实集群通常至少需要其一)
    CLS_ES_USERNAME: str = ""
    CLS_ES_PASSWORD: str = ""
    CLS_ES_API_KEY: str = ""  # ES ApiKey 鉴权;设置后优先于 Basic Auth
    CLS_ES_VERIFY_SSL: bool = True  # 自签证书的内网环境可置 False

    # —— 变更/发布事件 MCP(2026-10-10 新增,独立证据源) ——
    # 变更事件与指标/日志正交,是根因鉴别(尤其"指标异常 + 刚发过版")的第二类独立证据。
    # 数据源复用现有 ES 集群: CHANGE_ES_URL 留空时回退 CLS_ES_URL(同集群不同索引)。
    # 无 mock 分支 —— 与日志侧同纪律: 后端不可达时如实返回"数据不可用",绝不编造变更记录。
    CHANGE_ES_URL: str = ""  # 留空则用 CLS_ES_URL(同一 ES 集群)
    CHANGE_INDEX_PATTERN: str = "change-events-*"  # 变更事件集中索引(用 service 字段区分服务)
    # 变更事件字段映射(真实平台字段名 → 语义字段)
    CHANGE_TIMESTAMP_FIELD: str = "@timestamp"
    CHANGE_SERVICE_FIELD: str = "service"
    CHANGE_ID_FIELD: str = "change_id"
    CHANGE_TYPE_FIELD: str = "change_type"  # deploy / config / scale / rollback
    CHANGE_OPERATOR_FIELD: str = "operator"
    CHANGE_VERSION_FIELD: str = "version"
    CHANGE_DESCRIPTION_FIELD: str = "description"
    CHANGE_STATUS_FIELD: str = "status"
    # 发布批次 / 灰度字段（阶段 1：透传与解析；比例判定与顺序判定在后续阶段）
    CHANGE_BATCH_FIELD: str = "release_batch_id"   # 同一批发布的批次号
    CHANGE_STEP_FIELD: str = "release_step"        # 批次内发布步骤序号，越小越先发
    CHANGE_DEPENDS_ON_FIELD: str = "depends_on"    # 该服务依赖的服务列表（应先发布）
    CHANGE_CANARY_FIELD: str = "canary"            # 对象：plan_ratio / actual_ratio / stage
    CHANGE_STRATEGY_FIELD: str = "rollout_strategy"  # canary / blue-green / full
    CHANGE_TIMEOUT_SECONDS: float = 5.0

    # —— 服务名别名表(生产关键: 口头名↔监控前缀↔日志索引前缀,见 docs/MCP生产化改造方案.md §3)——
    # JSON 字符串: {"口头服务名": {"monitor": "监控instance前缀", "logs": "日志索引前缀"}}
    # 双轨真实路径查询前先经 service_map.resolve_service 归一化并展开候选,
    # 解决"用户说订单服务,监控叫 order-svc,索引叫 order-service-logs-*"导致的检索落空。
    SERVICE_ALIASES: str = "{}"

    @property
    def MCP_SERVERS(self) -> dict:
        """聚合给 MultiServerMCPClient 的配置字典。改地址只动上面几行,这里自动跟随。"""
        servers = {
            "monitor": {"transport": "streamable_http", "url": self.MCP_MONITOR_URL},
            "cls": {"transport": "streamable_http", "url": self.MCP_CLS_URL},
            "knowledge_base": {"transport": "streamable_http", "url": self.MCP_RAG_URL},
            "change": {"transport": "streamable_http", "url": self.MCP_CHANGE_URL},
        }
        if self.PROBE_ENABLED:
            probe = {"transport": "streamable_http", "url": self.MCP_PROBE_URL}
            if self.PROBE_TOKEN:
                probe["headers"] = {"Authorization": f"Bearer {self.PROBE_TOKEN}"}
            # httpx.AsyncClient consumes this through langchain-mcp-adapters.
            # Keep verification enabled by default; disabling it is an explicit
            # local-test choice and should never be inferred from the URL.
            if self.MCP_PROBE_URL.lower().startswith("https://"):
                probe["tls_verify"] = self.PROBE_TLS_VERIFY
            servers["probe"] = probe
        if self.MCP_DOCKER_URL:
            servers["docker"] = {"transport": "streamable_http", "url": self.MCP_DOCKER_URL}
        return servers

    @property
    def MCP_TERMCP_SERVER(self) -> dict:
        return {
            "transport": "streamable_http",
            "url": self.MCP_TERMCP_URL,
        }

    @property
    def RESOLVED_CHANGE_ES_URL(self) -> str:
        """变更事件 ES 地址: CHANGE_ES_URL 显式配置优先,否则回退 CLS_ES_URL(同集群)。"""
        return (self.CHANGE_ES_URL or self.CLS_ES_URL).strip()

    @property
    def RESOLVED_LLM_API_BASE(self) -> str:
        """解析后的 LLM 接口地址(供应商无关)。

        优先级: LLM_API_BASE(显式) → 检测到 DEEPSEEK_API_KEY 时用 DeepSeek 官方地址
                → DASHSCOPE_API_BASE(旧行为,兼容)
        """
        if self.LLM_API_BASE:
            return self.LLM_API_BASE.rstrip("/")
        if self.DEEPSEEK_API_KEY:
            return "https://api.deepseek.com"
        return self.DASHSCOPE_API_BASE.rstrip("/")

    @property
    def RESOLVED_LLM_API_KEY(self) -> Optional[str]:
        """解析后的 LLM API Key。优先级: LLM_API_KEY → DEEPSEEK_API_KEY → DASHSCOPE_API_KEY。"""
        return self.LLM_API_KEY or self.DEEPSEEK_API_KEY or self.DASHSCOPE_API_KEY

    @property
    def RESOLVED_LLM_FALLBACK_API_KEY(self) -> Optional[str]:
        """官方 DeepSeek 兜底密钥；显式兜底密钥优先，其次复用 DEEPSEEK_API_KEY。"""
        return self.LLM_FALLBACK_API_KEY or self.DEEPSEEK_API_KEY

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore"
    )


settings = Settings()

# ── 本机内部通信绕过系统代理（2026-10-09 修复）─────────────────────────
# 背景: 本机环境存在 HTTP_PROXY/HTTPS_PROXY(如 127.0.0.1:14118 的调试代理),
# httpx/urllib 默认会读取它,导致连本机 MCP 服务(127.0.0.1:8103/8104/8105)时
# 请求被代理劫持 → 502 Bad Gateway → "MCP 工具加载失败"整个诊断链路瘫掉。
# 修复: 进程启动时设置 NO_PROXY,让 localhost/127.0.0.1 直连。
# 注意: 这是**增量**设置(不覆盖已有的 NO_PROXY 值),只补上本机地址。
_LOCAL_NO_PROXY = "127.0.0.1,localhost,::1"
for _var in ("NO_PROXY", "no_proxy"):
    _existing = os.environ.get(_var, "").strip()
    if _LOCAL_NO_PROXY not in _existing:
        os.environ[_var] = f"{_existing},{_LOCAL_NO_PROXY}".lstrip(",") if _existing else _LOCAL_NO_PROXY

os.makedirs(settings.UPLOAD_DIR, exist_ok=True)
os.makedirs(settings.PROCESSED_DIR, exist_ok=True)
os.makedirs(settings.VECTOR_DIR, exist_ok=True)
