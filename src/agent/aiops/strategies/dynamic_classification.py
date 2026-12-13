"""动态分类 Replan 策略：旁开式动态分类故障诊断机制实现。

核心组件：
  - HypothesisManager: 维护假设空间，执行 log-odds 信念更新与保护期
  - EvidenceJudge: 将 executor 观测映射为 Evidence（支持/矛盾/中性）
  - DynamicClassificationStrategy: 在 LangGraph replanner 节点中做决策

决策规则：
  1. 步数上限或计划为空 → respond（兜底报告）
  2. 最高假设概率 ≥ respond 阈值且与次选拉开差距 → respond
  3. 对领先假设出现强矛盾证据 → replan（旁开）
  4. 概率分布显著跃迁 → replan
  5. 默认 → continue

设计约束：
  - 不改动图结构（planner/executor/replanner 拓扑不变）
  - 可回退到 DefaultReplanStrategy（通过 AIOpsService 注入）
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional

from src.agent.aiops.core.evidence_judge import EvidenceJudge
from src.agent.aiops.core.hypothesis import (
    Evidence,
    Hypothesis,
    HypothesisManager,
    rank_candidates,
)
from src.agent.aiops.core.hypothesis_generator import HypothesisGenerator
from src.agent.aiops.core.hypothesis_reinterpreter import HypothesisReinterpreter
from src.agent.aiops.evidence_sources import format_availability_note, format_knowledge_references
from src.agent.aiops.report_text import summarize_step_result
from src.agent.aiops.state import PlanExecuteState
from src.agent.aiops.strategies.base import BaseReplanStrategy
from src.agent.aiops.strategies.sidebar import SidebarBranch, SidebarEngine
from src.settings import settings
from src.utils.logger import logger


# ── 决策阈值 ──────────────────────────────────────────────
_RESPOND_THRESHOLD = 0.70
_RESPOND_CONFIDENCE_FLOOR = 0.50
_MIN_GAP_FOR_RESPOND = 0.20
# 修复(对抗测试 early_respond)：respond 前次选假设必须已被充分排除（绝对概率低于该值），
# 否则即使 top 概率高、gap 大，也可能是在"症状"层面（如资源指标）过早收敛，
# 忽略了真正的根因（如 app bug 导致的 CPU 高）。
_RUNNER_UP_EXCLUDED_THRESHOLD = 0.30
_REPLAN_TRIGGER_DELTA = 0.20
# 步数上限：配合 planner 的 6 步计划上限，为 replan 换向（验证/深入排查步骤）
# 预留空间；执行完计划后走"计划完毕 → respond"，上限只作绝对兜底。
_MAX_STEPS = 12
_NO_REPLAN_AFTER = 5
# 旁开合并后的计划上限（与 planner 计划上限一致）
_SIDEBAR_PLAN_CAP = 6
# 隐藏假设孵化触发条件：至少执行 2 步且 top 概率低于阈值
_INCUBATE_AFTER_STEPS = 2
_INCUBATE_TOP_THRESHOLD = 0.35

# 结论/汇总步骤是模型对观测的自我解释，不是现场观测。把它送进证据裁判等于自证，
# 会把"我在总结里提到的依赖/接口"变成支持证据（1010 接口场景曾被总结步骤翻成外部依赖）。
_SUMMARY_STEP_MARKERS = ("汇总", "总结", "给出根因", "诊断结论", "综合判断", "出报告")
# 知识库/经验检索是参考资料，不是现场观测。检索结果里天然会同时出现
# "CPU 高 / 接口超时 / 依赖不可用" 等所有故障词，送进裁判会把所有假设一起抬高。
_KNOWLEDGE_STEP_MARKERS = ("知识库", "检索知识", "knowledge_base", "排查经验")


def _is_summary_step(step: str) -> bool:
    text = str(step or "")
    return any(marker in text for marker in _SUMMARY_STEP_MARKERS)


def _is_knowledge_step(step: str) -> bool:
    text = str(step or "")
    return any(marker in text for marker in _KNOWLEDGE_STEP_MARKERS)


# ── 默认假设模板 ──────────────────────────────────────────
_DEFAULT_HYPOTHESES: List[Hypothesis] = [
    Hypothesis(
        id="h_infra",
        name="基础设施/资源瓶颈",
        description="CPU、内存、磁盘、fd、inode 或网络带宽成为瓶颈",
        expected_findings=[
            "cpu 高", "memory 高", "disk 高", "load 高", "资源不足",
            "fd", "文件描述符", "inode", "句柄", "oom", "耗尽", "使用率高",
            # 英文实证症状(与盲测主治对齐; 修复规则裁判"英文主治不命中→偏应用层"):
            "worker pool", "gc pause", "out of memory", "hard limit",
            "memory usage climbing", "load average", "file descriptor",
        ],
        contradictions=[
            "cpu 正常", "memory 正常", "资源充足", "fd 正常", "inode 充足",
            # 症状-根因降级：观测已明确指向应用层根因(死循环/死锁)时,
            # CPU/内存高只是**次生症状**, 不再作为独立根因证据(late_surge 对抗场景)。
            "死循环", "死锁",
            # 容器层明确信号(kubelet/驱逐/OOMKilled)出现时, 不是泛资源瓶颈
            "kubelet", "evicted", "oomkilled", "被驱逐", "驱逐",
            # 容器驱逐触发条件(node/disk/memory pressure)属容器层现象, 非泛资源瓶颈
            # (修复 909 盲测: LLM/规则裁判曾把 "node memory pressure" 当资源瓶颈支持)
            "memory pressure", "disk pressure", "node pressure",
        ],
        probability=0.20,
        protection_rounds=2,
    ),
    Hypothesis(
        id="h_app",
        name="应用层异常",
        description="应用程序代码异常、服务崩溃、死锁、线程池耗尽或 GC 停顿",
        expected_findings=[
            "exception", "crash", "服务异常",
            "死锁", "deadlock", "线程", "停顿", "stw",
            "jstack", "端口冲突",
            # 收紧与基础设施主治的重叠词(修复 202/707 盲测): 裸 "gc"/"thread" 会同时命中
            # infra 主治 "GC pause lengthening, application threads blocked" 与
            # 级联干扰 "queue of HTTP requests growing due to slow processing thread",
            # 给应用层凭空累积支持。改为复合信号: 仅线程转储等明确应用层证据命中。
            "thread dump",
            # 收紧极泛词子串污染: bare "error" 会被基线日志 "no errors"/"Connection timed out"
            # 命中, 无差别把应用层抬到主治之上(规则裁判偏应用层根因之一)。改用具体应用层信号:
            "outofmemory", "out of memory", "oom", "5xx", "nullpointer",
            "stacktrace", "rejected execution",
            # 真实 ES 日志里的英文类名是**连写**的: `RejectedExecutionException`
            # 不含空格, 上面的 "rejected execution" 匹配不到, 只能靠泛词 exception
            # 记 0.45 特异性(report-service 实测因此被压到与干扰同级)。
            "rejectedexecution", "nullpointerexception",
            # 具体应用层特征词(中文侧)：堆栈/线程池耗尽/死循环/请求超时,
            # 修复 e2e 与对抗场景"app 证据不足"——这些词在依赖或网络故障日志中不出现。
            "堆栈", "线程池", "死循环", "请求超时",
        ],
        contradictions=["app 正常", "应用正常", "无错误", "线程正常", "无死锁",
                        # 接口场景旁证: 熔断/降级/接口恢复 → 接口层而非应用代码异常
                        "熔断", "降级", "接口正常", "接口恢复",
                        # 容器层明确信号 → 非应用代码异常(防 crash 单命中抢容器场景)
                        "kubelet", "evicted", "oomkilled", "被驱逐", "驱逐",
                        # GC/内存分配阻塞 → 资源瓶颈而非应用层线程问题(707 修复, 2026-09-16)
                        "gc pause", "blocked on allocation"],
        probability=0.20,
        protection_rounds=2,
    ),
    Hypothesis(
        id="h_net",
        name="网络/连通性问题",
        description="节点间或外部依赖连接超时、丢包、防火墙拦截、证书过期或 DNS 失败",
        # 仅在"链路/传输层"出现**明确连接失败**时才命中：刻意只用复合的连接失败词(connection
        # refused/reset、tcp connect、handshake、connection timed out、connect timeout、read timeout、
        # reset by peer)，而**不用**裸 timeout/connect/超时/连接——后者在应用层异常与外部依赖
        # 故障日志里同样常见(SQL 查询超时、依赖调用超时)，一带而过判网络会掩盖真正根因。
        # (505:应用层异常被误判为网络的历史教训; 参见 evidence_judge prompt 第12条定位层级)
        expected_findings=[
            "dial tcp", "connection refused", "connection reset", "tcp connect",
            "handshake", "握手失败", "握手未完成", "tcp握手",
            "网络不可达", "路由不可达", "无法解析域名", "域名解析失败", "dns 解析",
            "firewall", "防火墙", "mtu", "分片", "丢包", "重传", "拥塞",
            "ssl", "tls", "证书过期", "icmp",
            # 精确复合的连接失败信号(不带裸 timeout 以保护 505):
            "connection timed out", "connect timeout", "read timeout",
            "retry storm", "reset by peer",
            # 中文网络症状词(修复 e2e_net/firewall 场景):
            "网络超时", "连接超时", "连接失败", "连接中断",
        ],
        contradictions=["网络正常", "连接正常", "无超时"],
        probability=0.20,
        protection_rounds=2,
    ),
    Hypothesis(
        id="h_config",
        name="配置错误",
        description="阈值、权限、路由、限流或时钟等配置不匹配",
        expected_findings=[
            "配置不匹配",
            "配置项错误",
            "阈值过低",
            "阈值设置",
            "timeout 日志",
            "配置问题",
            "回滚后恢复",
            "回退后恢复",
            "调整后恢复",
            "调整超时阈值",
            "恢复后正常",
            "回滚配置",
            "配置恢复",
            "略低",
            "限流",
            "时钟偏移",
            # 英文实证症状(与盲测主治对齐; 修复规则裁判"英文主治不命中→被泛词带走"):
            "config revision", "config mismatch", "rate limit",
            "timeout setting",
        ],
        contradictions=["配置正确", "配置匹配", "阈值合理", "无明显异常"],
        probability=0.20,
        protection_rounds=2,
    ),
    Hypothesis(
        id="h_dep",
        name="外部依赖故障",
        description="数据库、Redis、MQ、缓存集群、第三方 API、主从同步等外部依赖异常",
        expected_findings=[
            "database", "redis", "依赖超时", "依赖不可用", "上游不可用",
            "mq", "消息队列", "kafka", "replication", "主从", "consumer",
            "消费", "lag", "积压", "消息堆积", "缓存集群", "cache cluster",
            "不可达", "unreachable", "unavailable", "503",
            # 收紧裸泛词(404 误判根因):原含裸 "upstream"，配置主治日志
            # "timeout setting seems too aggressive for slow **upstream**" 同时命中它，
            # 给外部依赖凭空累积支持，压过真正的配置根因。改为复合信号，
            # 仅在"上游本身不可用/故障"的语义下命中(303 的 "upstream third-party ... 503"
            # 仍由 api/503/upstream third-party 命中，回归不受影响)。
            "upstream unavail", "upstream 不可用", "upstream third-party",
            # 原 `upstream api` 是裸子串: 网关日志 `upstream api-gateway -> order-service`
            # 也命中, 把"网关转发给谁"读成"依赖不可用"(api-gateway 真实验证被抬到 85%)。
            "上游",
            # 英文实证症状(真实 ES 日志; 中文同义词匹配不到英文原文):
            # HikariPool / MySQL 锁等待 / 慢查询是依赖侧的确定性信号。
            "connection pool", "pool exhausted", "hikari",
            "connection is not available", "slow query", "lock wait",
            "不一致", "降级", "熔断", "慢查询", "锁等待", "连接池",
            # 同步类仅"同步失败/延迟"语义命中,防 data-sync 等含"同步"业务词的
            # 正常日志被裸词误抬(infra_cpu 剧本 CPU 飙升被误判外部依赖的根因):
            "主从同步", "同步失败", "同步延迟", "同步中断", "sync fail", "sync lag",
        ],
        contradictions=[
            "依赖正常", "外部服务正常", "database 正常", "redis 正常",
            # 英文可对照：`database and cache appear reachable` 是"依赖可达"的否定证据，
            # 但裸词 database/cache 仍会命中支持侧，必须显式给矛盾证据（1010 接口场景）。
            # 不用裸 reachable：它是 unreachable 的子串，会把 303 的依赖故障反判掉。
            "database and cache appear reachable", "database reachable", "cache reachable",
            "dependencies reachable",
            # 否定/正常语境脱敏：裸词 database/redis/api/锁等待/降级 会被
            # "查询正常/响应正常/无锁等待/无降级" 等**正常信号**命中误判支持
            # (thread_pool/gc_pause 场景依赖被无脑抬升的历史根因)。补矛盾侧:
            "查询正常", "响应正常", "无慢查询", "无锁等待", "无降级", "无异常",
            # 接口场景旁证: 接口已恢复/错误率回落 → 不是依赖持续故障
            "接口正常", "接口恢复", "错误率回落",
        ],
        probability=0.20,
        protection_rounds=2,
    ),
    Hypothesis(
        id="h_container",
        name="容器问题",
        description="容器 OOMKilled、Pod 被驱逐、CrashLoopBackOff、节点资源压力等容器编排层异常",
        # 与 h_infra 竞合: 容器日志的 OOMKilled 也含 "oom"(h_infra 单命中),
        # 但 kubelet/evicted/pod 被驱逐/重启循环等多命中给 h_container 更高强度,
        # softmax 竞争收敛到容器问题而非泛资源瓶颈。
        expected_findings=[
            "oomkilled", "evicted", "kubelet", "container", "pod",
            "crashloopbackoff", "memorypressure", "node pressure", "节点压力",
            "容器 重启", "被驱逐", "驱逐", "重启 循环", "重新调度",
            "last exit code", "restart count", "退出码 137",
            "节点 内存不足", "limit 超限", "超过 limit",
        ],
        contradictions=["容器正常", "pod 正常", "无重启", "运行稳定", "无驱逐"],
        # 先验 0.10(2026-09-15 修复): 0.05 过低导致即使容器证据最强(support 1.0)也
        # 在 softmax 竞争后不敌先验 0.20 的基础设施/其他假设(909 盲测误判根因)。
        # 仍显著低于 0.20 主类别, 无容器证据时不会参与竞争稀释。
        probability=0.10,
        protection_rounds=2,
    ),
    Hypothesis(
        id="h_api",
        name="服务接口异常",
        description="接口错误率/耗时上升、P99 超 SLO、熔断降级、fallback 启用等服务接口层异常",
        # 与 h_app(5xx/请求超时/线程池) 与 h_dep(熔断/降级) 竞合:
        # 用复合接口词(接口错误率/耗时/p99/fallback)多命中压过单命中。
        expected_findings=[
            "接口 错误率", "接口 耗时", "接口 平均", "接口 超时", "接口 变慢",
            "接口 不可用", "接口 失败",
            "错误率 飙升", "错误率 上升", "错误率 12", "p99", "endpoint",
            "circuit", "熔断", "fallback", "服务 降级", "服务降级",
            "5xx 返回", "5xx 错误", "大量 5xx",
            # 英文实证症状(Envoy/网关侧 5xx 与上游连接失败是接口层的主要观测)。
            # 复合模式用 `+` 表示"同一批观测里同时出现"：单个 `503` 是泛词(外部依赖
            # 也命中), 但 `503 + upstream` 这种组合只在"网关对外 5xx、上游转发失败"
            # 时出现，属接口层高特异性信号(api-gateway 真实日志实测)。
            "upstream connect", "reset before headers", "no healthy upstream",
            "http 503", "503+upstream", "5xx+endpoint",
            "endpoint latency", "error rate on",
        ],
        contradictions=["接口正常", "接口 稳定", "无熔断",
                        # "fallback to default profile" 是配置回退语义, 非接口降级:
                        # 与 support 裸词 "fallback" 净抵消(修复 config 场景回归, 2026-09-15)
                        "fallback to"],
        # 先验 0.10(2026-09-15 修复): 与 h_container 对称。0.05 过低导致 1010 盲测中
        # api 主治(support 1.0)在 softmax 竞争后不敌先验 0.10 的容器干扰(pod 级联行)。
        probability=0.10,
        protection_rounds=2,
    ),
]

# ── 变更/发布假设(2026-10-10, 独立证据源) ──────────────────────────
# 不进 _DEFAULT_HYPOTHESES: 仅在**实际观测到变更证据**时按需注入(懒加载),
# 避免无变更场景下多一个候选稀释其余假设的 softmax 竞争(回归安全)。
_CHANGE_HYPOTHESIS = Hypothesis(
    id="h_change",
    name="变更/发布引入",
    description="近期发布、部署、配置变更、灰度或回滚引入的故障",
    expected_findings=[
        "变更事件", "发布记录", "变更记录", "部署记录", "灰度发布",
        "配置变更", "版本变更", "索引重建", "回滚", "上线",
        "change event", "deployment", "release", "rollout", "config change",
    ],
    contradictions=[
        "无变更", "未发现变更", "没有变更", "无发布记录", "无部署记录",
        "未发生变更", "窗口内无变更",
    ],
    probability=0.10,
    protection_rounds=2,
)

_XML_TAG_RE = __import__("re").compile(r"<[^<>]{0,40}>")  # 剥离工具返回的 XML/HTML 标签
_CTRL_RE = __import__("re").compile(r"[\x00-\x1f\x7f]+")


def _clean_step_result(text: str, max_len: int = 240) -> str:
    """清理单步诊断结果：剥离 XML 标签、控制符，压缩空白，按句号边界截断。

    工具(MCP)返回的原始内容常是 <result><description>… 这类 XML，直接展示既
    不美观也难读；这里在报告渲染层做可读化清洗，不影响 executor 存的原始证据。
    """
    if not text:
        return ""
    cleaned = _CTRL_RE.sub(" ", str(text))
    cleaned = _XML_TAG_RE.sub("", cleaned)
    cleaned = cleaned.replace("\\n", "\n").replace("\\t", " ")
    # 剥离 Markdown 标题井号（步骤摘要里不需要标题层级）
    cleaned = __import__("re").sub(r"#{1,6}\s*", "", cleaned)
    # 折叠多行/空白
    lines = [line.strip() for line in cleaned.splitlines() if line.strip()]
    collapsed = " ".join(lines)
    collapsed = __import__("re").sub(r"\s{2,}", " ", collapsed)
    # 原始表格管道属于明细内容，塞进一行摘要必然不可读：
    # 有正文则在管道处截断；整行就是表格时压成分号列举并丢弃分隔行
    pipe = collapsed.find("|")
    if pipe > 0:
        collapsed = collapsed[:pipe].rstrip("；;，, ") + "…"
    elif pipe == 0:
        segs = [s.strip() for s in collapsed.split("|")]
        collapsed = "；".join(s for s in segs if s and set(s) != {"-"})
    if len(collapsed) <= max_len:
        return collapsed
    # 在最近一个句号边界截断，避免从半句话中间切开
    head = collapsed[: max_len + 1]
    boundary = max(head.rfind("。"), head.rfind("！"), head.rfind("？"),
                   head.rfind("."), head.rfind("；"))
    if boundary >= max_len // 2:
        return collapsed[: boundary + 1] + "…"
    return collapsed[:max_len] + "…"


def _evidence_sufficiency_problem(past_steps: list, availability: list | None = None,
                                  has_support_evidence: bool = False) -> str | None:
    """检测关键证据源的状态: 整体缺失 或 降级来源(工具故障但已本地兜底)。

    返回的说明分两类(供 _local_respond 标注):
      - "缺失": 日志步骤被跳过(工具不存在/服务不可达)且无本地兜底 → 观测无鉴别力;
      - "降级": 日志步骤实际由本地缓存副本提供(日志服务不可达,已降级) → 证据真实但来源降级,
        报告应透明标注"日志证据来自本地副本", 供可审计而非否定结论。
      - "空洞": 整轮所有步骤都没拿到可核对的数据(不论哪个来源) → 置信度只会来自先验。
    判定依据: 观测文本中的标记词 + 证据源可用性快照。

    2026-12-08: 门控此前只看日志一个来源 (web-844ed79e 暴露: 日志"成功查询 0 条"不算缺失,
    探针缺席、指标正常, 于是门控放行了一个 93% 的假阳性)。现在补上整轮空洞判定,
    并把可用性快照里缺席的来源一并写进说明。

    2026-12-12: 只要 top 假设已经拿到正向支持证据，单一来源（日志/探针）缺席就不再
    把结论降级为 missing。来源缺席仍由 `evidence_source_availability` 在报告中单独
    标注，门控只负责"有没有证据能支撑结论"这一件事。
    """
    if has_support_evidence:
        return None
    degraded = False
    log_steps = [
        (step, result) for step, result in past_steps
        if "log" in str(step).lower() or "日志" in str(step) or "search_log" in str(step).lower()
    ]
    # 只要有一个日志步骤真正拿到了条目，就不能因为另一个步骤"主题不存在/跳过"
    # 把整轮判成日志缺失（2026-12-12：101 场景拓扑查找失败但日志查询成功，曾被误判）。
    has_log_data = any(_has_log_rows(result) for _, result in log_steps)
    for step, result in log_steps:
        text = str(result)
        # 方案 C: search_log 不可用时 executor 从本地日志缓存降级读取,文本含本来源标记
        if "本地副本降级" in text or "local_cache" in text or "日志服务不可达" in text:
            degraded = True
            continue
        if not has_log_data and any(
            kw in text for kw in ("不存在", "跳过", "缺失", "服务可能未启动", "连接失败", "无法获取")
        ):
            return f"日志证据缺失(检索工具不可用), {len(past_steps)} 步观测中日志步骤无法取证"
    if degraded:
        return f"日志证据来自本地降级副本(日志服务不可达), {len(past_steps)} 步观测中日志步骤已本地兜底"

    # 整轮观测空洞: 每一步都只是"没查到/没取到", 没有任何可核对的数据。
    if past_steps and all(_observation_is_empty(result) for _, result in past_steps):
        absent = [str(it.get("label")) for it in (availability or []) if not it.get("available")]
        detail = f"（缺席来源: {'、'.join(absent)}）" if absent else ""
        return (
            f"全部 {len(past_steps)} 步观测都没有拿到可核对的数据{detail}, "
            f"此时的把握来自先验而非证据"
        )
    return None


_EMPTY_OBSERVATION_MARKERS = (
    "没有查到匹配的记录",
    "成功查询 0 条",
    "未取得",
    "无法获取",
    "没有可用的",
    "工具不可用",
    "不存在,跳过",
)


def _has_log_rows(result: object) -> bool:
    """日志结果里是否真的带回了条目（而不是"成功查询 0 条"）。"""
    text = str(result)
    if '"logs": [' in text and '"logs": []' not in text:
        return True
    return "成功查询" in text and "成功查询 0 条" not in text


def _observation_is_empty(result: object) -> bool:
    """观测文本是否只是"没查到"这一类空结论（没有任何数据点）。

    结构化返回（指标点/日志条目）即使摘要里出现"未超过阈值"等字样，也已经有
    可核对的数据，不能算空观测；否则纯指标型诊断会被门控误判为 missing。
    """
    text = str(result)
    if not text.strip():
        return True
    if "成功查询 0 条" in text or '"logs": []' in text or "没有查到匹配的记录" in text:
        return True
    if any(key in text for key in ('"data_points": [', '"statistics": {', '"logs": [')):
        return False
    return any(marker in text for marker in _EMPTY_OBSERVATION_MARKERS)


def _hypothesis_has_support(top: dict | None) -> bool | None:
    """top 假设是否握有正面支持证据。

    返回 None = 这条假设没有信念日志可查（旧快照/手工构造的调用方），不做判定，
    以免把"没带证据日志"误当成"没有支持证据"。
    """
    if not top:
        return None
    log = top.get("evidence_log")
    if not isinstance(log, list):
        return None
    return any(isinstance(ev, dict) and ev.get("relation") == "support" for ev in log)


# ── 变更观测边界 ────────────────────────────────────────────────
_CHANGE_ABSENT_MARKERS = ("无变更", "未发现变更", "没有变更", "无发布记录", "无部署记录",
                          "未发生变更", "窗口内无变更", "无任何变更", "未命中")
_CHANGE_UNAVAILABLE_MARKERS = ("不可用", "未取得", "unavailable", "不存在", "跳过",
                               "调用失败", "连接失败", "超时", "查询失败")


def _has_change_record(value: Any, depth: int = 0) -> bool:
    """识别实际事件或旧版明确命中文本，不从步骤意图/通用提示制造观测。"""
    if depth > 10:
        return False
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (ValueError, TypeError):
            lines = value.splitlines()
            if len(lines) > 1:
                return any(_has_change_record(line, depth + 1) for line in lines)
            if value.lstrip().startswith(("{", "[")):
                return False
            if any(marker in value for marker in (*_CHANGE_ABSENT_MARKERS, *_CHANGE_UNAVAILABLE_MARKERS)):
                return False
            return bool(re.match(r"^\s*(?:命中|查到|成功查询)\s*(?:[1-9]\d*\s*条\s*)?变更(?:事件|记录)", value))
        return _has_change_record(parsed, depth + 1)
    if isinstance(value, list):
        return any(_has_change_record(item, depth + 1) for item in value)
    if not isinstance(value, dict):
        return False
    if value.get("error") or value.get("isError") or value.get("data_source") == "unavailable":
        return False
    if "changes" in value:
        changes = value["changes"]
        return isinstance(changes, list) and any(
            isinstance(item, dict) and bool(item.get("change_id")) for item in changes
        )
    if "found" in value:
        change = value.get("change")
        return value["found"] is True and isinstance(change, dict) and bool(change.get("change_id"))
    if value.get("type") == "text":
        return _has_change_record(value.get("text"), depth + 1)
    return _has_change_record(value.get("content"), depth + 1)


def _change_conflict_evidences(step: str, result: Any, pre_top_id: Optional[str],
                               step_no: int, source: str) -> List[Evidence]:
    """实际变更只提供候选线索；空查询不能排除，时间共现不能推翻其他证据。"""
    if not _has_change_record(result):
        return []
    return [Evidence(source=source, target_hypothesis_id=_CHANGE_HYPOTHESIS.id,
                    relation="support", strength=0.7,
                    description="[变更相关性] 已取得变更记录，需继续核对与故障的关系",
                    step=step_no)]


# ── 变更层裁定（因果分层，2026-12-12）────────────────────────────
# 同一组真实证据，LLM 语义裁判有时把结论抬到"变更/发布引入"、有时停在
# "应用层异常"（真实后端两次实测 98.7% vs 97.6%），层级归属不稳定。这里把
# "根因归到哪一层"从语义裁判里拿出来，用确定性规则裁定：
#   - 变更内容与用户报告的症状属于同一因果概念（JVM 堆 → OOM/GC）→ 变更层是
#     根因层，症状层只是表征；
#   - 只有时间共现、内容无交集 → 变更层只是候选，概率封顶，不能凭"同期有发布"
#     夺走根因位（对齐 test_concurrent_change_does_not_disprove_existing_symptom_evidence）。
_CHANGE_CAUSE_CONCEPTS: dict[str, tuple[str, ...]] = {
    "内存": ("jvm", "heap", "xmx", "outofmemory", "oom", "gc", "堆", "内存", "memory"),
    "超时": ("timeout", "timed out", "deadline", "超时", "响应时间"),
    "连接池": ("连接池", "connection pool", "pool", "连接数", "线程池", "thread pool"),
    "网络": ("dns", "tls", "ssl", "connection", "connect", "refused", "reset", "网络", "握手", "丢包"),
    "限流": ("限流", "rate limit", "429", "throttl", "quota", "配额"),
    "索引": ("索引", "index", "rebuild", "重建", "慢查询"),
    "磁盘": ("disk", "inode", "磁盘", "空间不足"),
    "资源": ("cpu", "load", "负载", "副本", "replica", "scale", "扩缩容"),
    "消息队列": ("kafka", "mq", "队列", "queue", "lag", "积压", "consumer", "消费"),
}
# 仅时间共现时变更层的概率上限：低于 _RESPOND_CONFIDENCE_FLOOR(0.50)，
# 保证它只能是"强候选/触发线索"，不能单独构成确定性根因。
_CHANGE_CORRELATION_CAP = 0.35
# 因果确认时变更层相对症状层领先的幅度（根因层优先，但保留症状层作为表征）。
_CHANGE_ROOT_TARGET_MARGIN = 0.10


def _iter_change_records(value: Any, depth: int = 0) -> List[dict]:
    """从工具返回里取出结构化变更记录；只认 changes/found 结构，不认提示语。"""
    if depth > 10:
        return []
    if isinstance(value, str):
        stripped = value.strip()
        # 执行器会把工具返回的 JSON 字符串再 json.dumps 一次（双重编码），
        # 此时外层以引号开头，也必须继续解包，否则真实变更记录会被漏掉。
        if not stripped or stripped[:1] not in ('"', "{", "["):
            return []
        try:
            return _iter_change_records(json.loads(stripped), depth + 1)
        except ValueError:
            # 一步里可能拼接多个工具返回（每个一行 JSON）：整体解析失败时逐行解包。
            lines = value.splitlines()
            if len(lines) <= 1:
                return []
            records: List[dict] = []
            for line in lines:
                records.extend(_iter_change_records(line, depth + 1))
            return records
    if isinstance(value, list):
        records: List[dict] = []
        for item in value:
            records.extend(_iter_change_records(item, depth + 1))
        return records
    if not isinstance(value, dict):
        return []
    if value.get("error") or value.get("data_source") == "unavailable":
        return []
    changes = value.get("changes")
    if isinstance(changes, list):
        return [c for c in changes if isinstance(c, dict) and c.get("change_id")]
    if value.get("found") is True and isinstance(value.get("change"), dict):
        change = value["change"]
        return [change] if change.get("change_id") else []
    if value.get("type") == "text":
        return _iter_change_records(value.get("text"), depth + 1)
    return _iter_change_records(value.get("content"), depth + 1)


def _change_cause_concepts(text: str) -> set[str]:
    low = str(text or "").lower()
    return {name for name, words in _CHANGE_CAUSE_CONCEPTS.items()
            if any(word in low for word in words)}


def _change_layer_verdict(change_result: Any,
                          symptom_text: str) -> tuple[Optional[str], List[str]]:
    """返回 (裁定, 共同概念)：confirmed=因果确认，correlation=仅时间共现，None=无变更记录。"""
    records = _iter_change_records(change_result)
    if not records:
        return None, []
    change_text = " ".join(
        f"{record.get('change_type', '')} {record.get('description', '')}"
        for record in records
    )
    matched = sorted(_change_cause_concepts(change_text) & _change_cause_concepts(symptom_text))
    return ("confirmed" if matched else "correlation"), matched


def _apply_change_layer_arbitration(manager, verdict: str, concepts: List[str]) -> Optional[dict]:
    """按裁定调整变更层概率；只改竞争归一后的分布，不改证据与排序分。"""
    change = manager.get_hypothesis(_CHANGE_HYPOTHESIS.id)
    if change is None or change.status == "falsified":
        return None
    if verdict == "confirmed":
        others = [h for h in manager.get_active_hypotheses() if h.id != change.id]
        top_other = max((h.probability for h in others), default=0.0)
        target = min(0.95, max(change.probability, top_other + _CHANGE_ROOT_TARGET_MARGIN))
        if target <= change.probability:
            return None
        return manager.arbitrate_layer(change.id, target)
    if change.probability > _CHANGE_CORRELATION_CAP:
        return manager.arbitrate_layer(change.id, _CHANGE_CORRELATION_CAP)
    return None


def _local_respond(
    state: PlanExecuteState, hypothesis_space: List[dict] | None = None,
    sufficiency_note: str | None = None, degradation_label: bool = True,
) -> Dict[str, Any]:
    """兜底响应生成：不调 LLM，基于假设空间与已执行步骤拼接结构化 Markdown 报告。

    报告结构：结论(根因+置信度) → 关键证据(清洗后的步骤摘要) → 候选根因。
    相比旧版直接倾倒原始步骤串，可读性更好，也更贴近"诊断报告"而非"执行日志"。

    证据充分性门控(sufficiency_note 非空):
      当关键证据源(日志)整体缺失、观测无鉴别力时, 即使 top 假设概率 >=0.50
      也**不输出确定性结论行**, 改为显式标注"证据不足, 结论为推测"——
      避免把"信息不足以决策"伪装成"已锁定根因"(cls 停服场景的诚实性修复)。

    degradation_label(消融开关,默认 True):
      为 False 时关闭"降级标注"——不再输出证据来源小节、也不再附加降级来源 caveat。
      降级来源(本地副本)本身是**真实**证据,关闭标注只是不披露来源、结论照常给出;
      "证据缺失→推测"由证据门控单独控制,两者互不覆盖,保证消融可归因。
    """
    input_text = state.get("input", "")
    past_steps = state.get("past_steps", [])
    # 证据源可用性快照(由 executor 确定性映射而来): 部分 MCP 服务缺席时如实标注,
    # 让"这次结论其实缺了某类证据"可见,避免静默失效。
    availability = state.get("evidence_source_availability") or []
    if not degradation_label:
        # 关降级标注:不披露来源可用性,且降级类说明不再降级结论(降级来源是真实证据)。
        availability = []
        if sufficiency_note and ("降级" in sufficiency_note or "本地副本" in sufficiency_note):
            sufficiency_note = None
    missing_sources = [it.get("label") for it in availability if not it.get("available")]

    # 证据状态判定: 降级(本地副本兜底,证据真实) vs 缺失(观测空洞,真不足)
    is_degraded = bool(sufficiency_note) and ("降级" in sufficiency_note or "本地副本" in sufficiency_note)
    has_sufficiency_issue = bool(sufficiency_note) and not is_degraded

    # 结论判定优先复用:提前计算 top 假设,供报告正文与结构化元数据共用
    ranked = sorted(hypothesis_space, key=lambda h: h["probability"], reverse=True) if hypothesis_space else []
    top = ranked[0] if ranked else None
    # 归一化陷阱: 全部假设都没拿到支持证据时, 唯一没被打成反证的那个会靠 softmax
    # 浮到 top（web-c86594b3 实测 0.695，其支持证据数为 0）。这种"只是没被否定"
    # 不能当成结论。
    top_has_support = _hypothesis_has_support(top)
    top_unsupported = top_has_support is False

    # 结构化元数据(供程序消费,不渲染): 证据充分性状态 + 结论类型 + 判定结果。
    # 以 Markdown HTML 注释块嵌入报告头部,人类阅读不受影响,程序可用正则/JSON 提取。
    if top is None:
        conclusion_state = "no_hypothesis"
    elif top_unsupported:
        conclusion_state = "no_support"
    elif has_sufficiency_issue:
        conclusion_state = ("insufficient" if top["probability"] < _RESPOND_CONFIDENCE_FLOOR
                            else "conclusive_uncertain")
    elif is_degraded:
        conclusion_state = ("degraded_conclusive" if top["probability"] >= _RESPOND_CONFIDENCE_FLOOR
                            else "uncertain")
    else:
        conclusion_state = "conclusive" if top["probability"] >= _RESPOND_CONFIDENCE_FLOOR else "uncertain"
    diag_meta = {
        "evidence_sufficiency": "degraded" if is_degraded else ("missing" if has_sufficiency_issue else "ok"),
        "note": sufficiency_note or "",
        "conclusion_state": conclusion_state,
        "top_hypothesis": top["name"] if top else None,
        "top_probability": round(top["probability"], 4) if top else None,
        "evidence_sources_missing": missing_sources,
        # 消融自描述: 记录本次运行的机制开关状态,让每次诊断可归因、可复现(供实验归档)
        "ablation": {
            "hypothesis_protection": not settings.ABLATION_DISABLE_HYPOTHESIS_PROTECTION,
            "evidence_gate": not settings.ABLATION_DISABLE_EVIDENCE_GATE,
            "degradation_label": degradation_label,
        },
    }
    report = (
        f"# 诊断结果\n\n"
        f"<!-- diagnostic_meta: {json.dumps(diag_meta, ensure_ascii=False)} -->\n\n"
        f"## 这次要查什么\n{input_text}\n\n"
    )

    # 结论：优先给出根因判定与置信度，避免只给步骤清单不给结论
    if hypothesis_space:
        if top and top_unsupported:
            # 没有正面支持证据，概率只是"别人被否掉"后的相对排序，不能当结论。
            report += (
                f"## 结论（未获支持）\n"
                f"这次没法把根因咬死：**{top['name']}** 虽然排在第一（{top['probability']:.0%}），"
                f"但没有任何观测是支持它的——它只是别的假设被否定后排上来的，"
                f"这个排序不是根因结论。建议补齐能区分这几类问题的观测后再判断。\n\n"
            )
        elif top and top["probability"] >= _RESPOND_CONFIDENCE_FLOOR and not has_sufficiency_issue:
            # 正常或"降级但证据充分":都输出结论;降级时附加可审计标注
            if is_degraded:
                report += (
                    f"## 结论\n"
                    f"查下来，最像是 **{top['name']}**（把握 {top['probability']:.0%}）。\n\n"
                    f"> ⚠️ 说明：{sufficiency_note}。日志用的是本地副本而非实时采集，"
                    f"这个结论在该来源下依然成立，建议日志服务恢复后再复核一遍。\n\n"
                )
            else:
                report += (
                    f"## 结论\n"
                    f"查下来，最像是 **{top['name']}**（把握 {top['probability']:.0%}）。依据在下面。\n\n"
                )
        elif top and top["probability"] >= _RESPOND_CONFIDENCE_FLOOR and has_sufficiency_issue:
            # 证据缺失但概率已达阈值:不伪装确定,如实标注为推测
            report += (
                f"## 结论（推测）\n"
                f"目前最像 **{top['name']}**（{top['probability']:.0%}），"
                f"但 {sufficiency_note}——这个结论先当推测，补齐观测后需要再核对。\n\n"
            )
        elif top and not has_sufficiency_issue and top["probability"] < _RESPOND_CONFIDENCE_FLOOR:
            # 降级但 top 未达阈值:标注来源 + 未锁定根因
            degraded_note = f"（{sufficiency_note}）" if is_degraded else ""
            report += (
                f"## 结论\n"
                f"这次没法把根因咬死：**{top['name']}** 的把握只有 {top['probability']:.0%}{degraded_note}，"
                f"几条线索互相纠缠，证据还不够把它们区分开。\n\n"
            )
        elif top and has_sufficiency_issue:
            report += (
                f"## 结论（证据不足）\n"
                f"定位不了：{sufficiency_note}，各条假设都没有拿出有区分度的观测，"
                f"把握最高也只有 {top['probability']:.0%}——先不硬下结论。\n\n"
            )

    # 关键证据：清洗后的步骤摘要（先解包工具原始返回并按已知形态生成人话摘要，
    # 再做可读化截断；剥离标题井号、在原始表格管道处截断）
    if past_steps:
        steps_md = "\n".join(
            f"- **{s}**——{_clean_step_result(summarize_step_result(r))}" for s, r in past_steps
        )
        report += f"## 关键证据\n{steps_md}\n\n"

    report += format_knowledge_references(state.get("raw_evidence"))

    # 候选根因排序。top 自己不能再列进"证据不支持"——否则同一假设既当结论
    # 又被标注为不支持（web-844ed79e 的真实报告就出现了这种自相矛盾）。
    # 排序按"特异性支持质量 - 反证惩罚"，不是只看归一化概率；低概率但无反证的
    # 候选保留为待查，避免把可能并存的第二个原因提前丢掉。
    candidate_rows = rank_candidates(hypothesis_space, k=3)
    if hypothesis_space and top:
        others = [row for row in candidate_rows if row["id"] != top["id"]][:3]
        if others:
            lines = "\n".join(
                f"- **{row['name']}**（把握 {row['probability']:.0%}；"
                f"支持 {row['support_count']} / 反证 {row['contradict_count']}）"
                f"——{row['retention_reason']}"
                for row in others
            )
            # top 自己也没到阈值时，别把并列候选说成"证据不支持"——那等于宣称已排除它们。
            heading = (
                "## 其他可能（当前并列，尚未区分）"
                if top["probability"] < _RESPOND_CONFIDENCE_FLOOR
                else "## 其他可能（目前证据不支持）"
            )
            report += (
                f"{heading}\n"
                f"> 以下候选按证据质量排序，彼此不互斥；若多条同时有支持，"
                f"可能是并发/耦合故障，需要分别核实。\n"
                f"{lines}\n\n"
            )
    # 证据来源标注: 明确本次可用/缺席的证据源,让结论的可信边界可见(静默失效可见化)
    report += format_availability_note(availability)
    # 没有任何可核对数据时不能宣称"基于本次真实采集的证据"——本轮就没有证据。
    # 观测都不为空、却没有任何一条能支持 top 时同样不能说"都基于真实证据"：
    # 那种结论是归一化排出来的，不是证据推出来的（round9 实测）。
    if past_steps and all(_observation_is_empty(result) for _, result in past_steps):
        report += "_——以上判断没有拿到可核对的现场数据，把握来自症状先验，请补齐观测后再复核。_"
    elif top_unsupported:
        report += (
            "_——本次观测已经采集到，但没有一条指向上面的排序；"
            "该排序只是排除法之后剩下的候选，不是根因结论。_"
        )
    else:
        report += "_——以上判断都基于本次真实采集的证据，可在证据时间线里逐条核对。_"
    # 兜底分支原本只回 response,前端因此拿不到 diagnosis/investigation,
    # 报告页退化成"等待诊断结果"。这里补上结构化结论(不做引用核验,如实标为未确认)。
    localized = bool(top) and not top_unsupported and top["probability"] >= _RESPOND_CONFIDENCE_FLOOR \
        and not has_sufficiency_issue
    diagnosis, memory = _fallback_diagnosis(
        state, ranked, top, localized=localized, sufficiency_note=sufficiency_note,
        availability=availability)
    diagnosis["candidate_ranking"] = candidate_rows
    return {"response": report, "diagnosis": diagnosis, "investigation_memory": memory}


def _fallback_hypothesis_rows(ranked: List[dict]) -> List[dict]:
    """把假设空间快照映射成前端可读的候选行（结论未核验，只标关系与状态）。"""
    rows: List[dict] = []
    for hypothesis in ranked:
        detail = rank_candidates([hypothesis], k=1)[0]
        support = _hypothesis_has_support(hypothesis)
        raw_status = hypothesis.get("status")
        if raw_status == "falsified":
            status = "excluded"
        elif raw_status == "confirmed":
            status = "confirmed"
        elif support:
            status = "supported"
        else:
            status = "unresolved"
        contradicted = not support and hypothesis.get("falsified_step") is not None
        rows.append({
            "id": hypothesis["id"],
            "explanation": hypothesis.get("name") or hypothesis.get("description", ""),
            "status": status,
            "relation": "support" if support else ("contradict" if contradicted else "neutral"),
            "birth_step": hypothesis.get("birth_step") or 0,
            "probability": round(float(hypothesis.get("probability") or 0.0), 4),
            # 候选排序的可见依据：支持/反证条数、特异性支持数、保留原因。
            "support_count": detail["support_count"],
            "contradict_count": detail["contradict_count"],
            "specific_support_count": detail["specific_support_count"],
            "retention_reason": detail["retention_reason"],
        })
    return rows


def _fallback_diagnosis(
    state: PlanExecuteState, ranked: List[dict], top: Optional[dict], *,
    localized: bool, sufficiency_note: Optional[str], availability: List[dict],
) -> tuple[Dict[str, Any], Dict[str, Any]]:
    """构造与 diagnosis_result 同形的兜底结论；本分支没有引用级核验，故 evidence 为空。"""
    missing = [item.get("label") for item in availability if not item.get("available")]
    alternatives = _fallback_hypothesis_rows(ranked)[:5]
    if localized and top:
        conclusion = f"最像 {top['name']}（把握 {top['probability']:.0%}），直接原因尚待核验"
    elif top and top.get("name"):
        conclusion = "未定位根因：现有观测不足以确认任何一条假设"
    else:
        conclusion = "未定位根因：本次没有形成可区分的假设"
    limitations = ["本结论由本地兜底策略生成，未做引用级核验，不包含可逐条引用的证据编号。"]
    if sufficiency_note:
        limitations.insert(0, sufficiency_note)
    if missing:
        limitations.append("本次缺少以下证据源：" + "、".join(missing) + "。")
    questions: List[dict] = []
    if top and not localized:
        questions.append({
            "id": "gap-unverified-cause",
            "question": f"「{top['name']}」的把握只有 {top['probability']:.0%}，还需要哪些观测才能确认或排除它？",
            "limitation": sufficiency_note or "当前步骤没有取得能区分这几类问题的观测。",
        })
    if missing:
        questions.append({
            "id": "gap-missing-sources",
            "question": "补齐缺失的证据源后，结论是否会改变？",
            "limitation": "缺少证据源：" + "、".join(missing) + "。",
        })
    stop_reason = "排查在根因未确认时结束：报告只给出候选排序与步骤摘要，未经核验。"
    diagnosis = {
        "version": 1, "kind": "localized_fault" if localized else "unlocated",
        "root_cause_code": "", "cause_subject": "",
        "target_id": settings.PROBE_TARGET_ID,
        "hypothesis_id": top["id"] if localized and top else "",
        "scope": state.get("input", ""),
        "conclusion": conclusion,
        "evidence": [], "alternatives": alternatives,
        "observed_findings": [], "observation_notes": [],
        "observation_conflicts": [], "recommendations": [],
        "unresolved_questions": questions,
        "validation_issues": [], "contradictions": [],
        "limitations": limitations, "stop_reason": stop_reason,
    }
    tracking = {"version": 4, "config": {}, "leading_id": top["id"] if top else "",
                "identity_issues": [], "candidates": alternatives, "events": []}
    memory = {
        "hypothesis_tracking": tracking, "alternatives": alternatives,
        "unresolved_questions": questions, "validation_issues": [],
        "observed_findings": [], "evidence_summaries": [],
        "blocked_reason": sufficiency_note or "", "stop_reason": stop_reason,
    }
    return diagnosis, memory


def _maybe_create_judge_llm() -> Any | None:
    """按 settings 创建证据裁判用的 LLM；未开启或缺失 key 时返回 None（走规则）。"""
    if not settings.ENABLE_LLM_EVIDENCE_JUDGE:
        return None
    if not settings.DASHSCOPE_API_KEY:
        logger.warning("[dynamic_class] 未配置 DASHSCOPE_API_KEY，LLM 证据裁判禁用，回退规则")
        return None
    try:
        from src.agent.aiops_llm import create_agent_llm

        return create_agent_llm(model=settings.EVIDENCE_LLM_MODEL, temperature=0)
    except Exception:
        logger.exception("[dynamic_class] 创建证据裁判 LLM 失败，回退规则")
        return None


def _belief_temperature() -> float:
    """按 settings 返回 softmax 温度（置信度校准，2026-10-12）。

    未开启校准 → 1.0（旧行为，softmax 原样）；开启 → settings.BELIEF_SOFTMAX_TEMPERATURE
    （>1 平滑，抑制证据真空下的虚高置信度）。非法值兜底为 1.0。
    """
    if not getattr(settings, "ENABLE_CONFIDENCE_CALIBRATION", False):
        return 1.0
    t = float(getattr(settings, "BELIEF_SOFTMAX_TEMPERATURE", 3.0))
    return t if t > 1e-6 else 1.0


class DynamicClassificationStrategy(BaseReplanStrategy):
    """旁开式动态分类 Replanner 策略。

    维护显式假设空间，每步根据证据更新信念，矛盾触发旁开式 replan。

    Args:
        judge: 可注入 EvidenceJudge（如带 mock LLM 的测试实例）；
               不传则按 settings.ENABLE_LLM_EVIDENCE_JUDGE 决定是否启用 LLM 语义裁判。
    """

    def __init__(self, judge: Optional[EvidenceJudge] = None) -> None:
        self.manager = HypothesisManager(
            support_strength=1.5,
            contradiction_strength=2.5,
            strong_contradiction_threshold=0.7,
            softmax_temperature=_belief_temperature(),
        )
        self.judge = judge or EvidenceJudge(llm=_maybe_create_judge_llm())
        self._step_count = 0
        self._last_top_prob: float | None = None
        self.sidebar_engine = SidebarEngine()
        self._sidebar_branches: List[SidebarBranch] = []
        self.hypothesis_generator = HypothesisGenerator()
        self.reinterpreter = HypothesisReinterpreter()
        self._belief_history: List[dict] = []
        # 是否已观测到非中性证据(孵化门控依据,见 _incubate_allowed)
        self._evidence_seen = False
        self._consumed_steps = 0
        # 变更层裁定：观测到变更记录时定性并沿用，避免同一次诊断里在
        # "变更层是根因"和"症状层是根因"之间随裁判措辞摇摆。
        self._change_layer_verdict: Optional[str] = None
        self._change_layer_concepts: List[str] = []

    def reset(self) -> None:
        """清空策略内部状态，供每次新诊断前复用同一实例。"""
        self.manager = HypothesisManager(
            support_strength=1.5,
            contradiction_strength=2.5,
            strong_contradiction_threshold=0.7,
            softmax_temperature=_belief_temperature(),
        )
        self._step_count = 0
        self._last_top_prob = None
        self._sidebar_branches = []
        self._belief_history = []
        self._evidence_seen = False
        self._consumed_steps = 0
        self._change_layer_verdict = None
        self._change_layer_concepts = []

    def checkpoint(self) -> dict:
        return {
            "hypotheses": [h.model_dump() for h in self.manager.get_all_hypotheses()],
            "last_top_prob": self._last_top_prob,
            "sidebar_branches": [b.model_dump() for b in self._sidebar_branches],
            "belief_history": self._belief_history,
            "evidence_seen": self._evidence_seen,
            "consumed_steps": self._consumed_steps,
            "change_layer_verdict": self._change_layer_verdict,
            "change_layer_concepts": self._change_layer_concepts,
        }

    def restore_checkpoint(self, data: dict) -> None:
        self.reset()
        self.manager.add_hypotheses([Hypothesis.model_validate(h) for h in data.get("hypotheses", [])])
        self._last_top_prob = data.get("last_top_prob")
        self._sidebar_branches = [SidebarBranch.model_validate(b) for b in data.get("sidebar_branches", [])]
        self._belief_history = list(data.get("belief_history", []))
        self._evidence_seen = bool(data.get("evidence_seen"))
        self._change_layer_verdict = data.get("change_layer_verdict")
        self._change_layer_concepts = list(data.get("change_layer_concepts") or [])
        # 旧检查点没有游标；已记录的信念轮次之前不能再次施加证据。
        self._consumed_steps = int(data.get("consumed_steps", max(
            (item.get("step", 0) for item in self._belief_history), default=0
        )))

    async def decide(self, state: PlanExecuteState) -> Dict[str, Any]:
        SidebarEngine.update_branch_status(self._sidebar_branches, {s for s, _ in state.get('past_steps', [])})
        result = await self._decide(state)
        if result.get('response'):
            for branch in self._sidebar_branches:
                if branch.status == 'running':
                    branch.status = 'abandoned'
        # 孵化、复活和终结均已完成，再保存同一时刻的公开投影。
        self._record_belief()
        result.update(hypothesis_space=self._snapshot(), belief_history=self._belief_history,
                      sidebar_branches=[b.model_dump() for b in self._sidebar_branches])
        return result

    async def _decide(self, state: PlanExecuteState) -> Dict[str, Any]:
        logger.info("=== [role=replanner] DynamicClassificationStrategy:评估 ===")

        input_text = state.get("input", "")
        plan = state.get("plan", [])
        past_steps = state.get("past_steps", [])
        self._step_count = len(past_steps)

        # 1. 初始化假设空间（首步或需要快照时）
        if not self.manager.get_active_hypotheses():
            self._init_hypotheses(input_text, state)
            logger.info("[dynamic_class] 初始化 %d 条假设", len(self.manager.get_active_hypotheses()))

        # 2. 消费本批新增结果；游标随策略检查点保存，恢复后不重复施加证据。
        latest_contradiction = False
        has_new_results = len(past_steps) > self._consumed_steps
        for index in range(self._consumed_steps, len(past_steps)):
            latest_step, latest_result = past_steps[index]
            self._step_count = index + 1
            # 修复(时序 bug)：必须在信念更新**前**记录当前领先假设。
            # 若在 update_beliefs 后再查 top，矛盾证据已把原 top 压下去，
            # 导致"领先假设被矛盾 → 旁开 replan"永远检测不到（test_contradiction_triggers_replan）。
            pre_top = self.manager.get_top_hypotheses(k=1)
            pre_top_id = pre_top[0].id if pre_top else None

            # 证据裁判的观测文本来源（2026-10-12 命中率根因修复）：
            #   past_steps 存的是 executor 让 LLM 写的自然语言总结，原始日志的鉴别关键词
            #   （kubelet/evicted/dial tcp 等）会在转述时被稀释成中文通用词，导致规则裁判
            #   关键词匹配失效、全倒向"外部依赖故障"（实测命中率 25%）。
            #   ENABLE_RAW_EVIDENCE_FOR_JUDGE 开启时**只**采信未加工的原始工具返回；
            #   取不到原文（旧状态、工具无返回）时才回退到转述文本。
            #   2026-12-08 修正：原先把转述作为"补充"拼接，但转述里含
            #   「线程池耗尽 / GC 停顿 / 5xx」这类**假设清单与待排查项**，不是现场观测，
            #   规则裁判会把它当支持证据（round8 健康现场因此判出应用层异常 70%）。
            #   摘要是"模型对观测的解释"，让解释与观测一起进裁判等于自证，故不再拼接。
            judge_observation = latest_result
            raw_for_step = self._raw_evidence_for(latest_step, state, index)
            if getattr(settings, "ENABLE_RAW_EVIDENCE_FOR_JUDGE", False):
                if raw_for_step:
                    judge_observation = raw_for_step

            if _is_summary_step(latest_step) or _is_knowledge_step(latest_step):
                # 汇总/结论步骤是模型自述，知识库是参考资料；两者都不是现场观测。
                # 但变更记录是**工具返回的确定性观测**：真实后端出现过"检索知识库…
                # 结合变更情况给出结论"这一步里确实查到了变更，整步丢弃会让变更层
                # 裁定永远不触发，所以只保留变更事件这条确定性证据。
                evidences = []
                change_evs = _change_conflict_evidences(
                    latest_step, raw_for_step or latest_result, pre_top_id, self._step_count, latest_step
                )
            else:
                evidences = await self.judge.judge_async(
                    (self.manager.get_active_hypotheses() if settings.ABLATION_DISABLE_HYPOTHESIS_PROTECTION
                     else self.manager.get_all_hypotheses()),
                    judge_observation,
                    step=self._step_count,
                    source=latest_step,
                )
                # 事件边界优先用对应原文，助手总结不能把空查询改写成实际命中。
                change_evs = _change_conflict_evidences(
                    latest_step, raw_for_step or latest_result, pre_top_id, self._step_count, latest_step
                )
            if change_evs:
                if self.manager.get_hypothesis(_CHANGE_HYPOTHESIS.id) is None:
                    self.manager.add_hypotheses([_CHANGE_HYPOTHESIS.model_copy(deep=True)])
                evidences = evidences + change_evs
            # 记录是否观测到真实证据(孵化门控依据)。505 误孵化根因:前几步观测全 neutral
            # (步骤文本/时间戳/错误回显), top 停在先验 0.20 < 0.35 就触发孵化,凭空扩展
            # 假设空间——必须等默认假设被真实证据检验过才允许"现有假设解释不了"的判断。
            if any(ev.relation != "neutral" and ev.strength > 0 for ev in evidences):
                self._evidence_seen = True
            logger.info(
                "[dynamic_class] 证据: %s",
                [(ev.target_hypothesis_id, ev.relation, round(ev.strength, 2),
                  ev.description)
                 for ev in evidences if ev.relation != "neutral"],
            )
            self.manager.update_beliefs(evidences)
            # 变更层裁定：只在第一次观测到变更记录时定性，后续步骤沿用同一裁定，
            # 避免"同一条变更在日志步骤后才被抬成根因"这类跨步摇摆。
            if self._change_layer_verdict is None and change_evs:
                verdict, concepts = _change_layer_verdict(
                    raw_for_step or latest_result, state.get("input", "")
                )
                if verdict:
                    self._change_layer_verdict = verdict
                    self._change_layer_concepts = concepts
                    logger.info(
                        "[dynamic_class] 变更层裁定: %s, 共同概念=%s",
                        ("因果确认 → 变更层为根因层" if verdict == "confirmed"
                         else "仅时间共现 → 变更层为候选（不夺根因位）"),
                        concepts or "无",
                    )
            if self._change_layer_verdict:
                adjusted = _apply_change_layer_arbitration(
                    self.manager, self._change_layer_verdict, self._change_layer_concepts
                )
                if adjusted:
                    logger.info(
                        "[dynamic_class] 按层裁定调整概率: h_change %.3f → %.3f",
                        adjusted["old"], adjusted["new"],
                    )
            # 消融(关假设保护): 不施加弱信号保护性抬升,让低概率假设直接参与淘汰竞争。
            if not settings.ABLATION_DISABLE_HYPOTHESIS_PROTECTION:
                self._incubate_weak_signals(evidences)
            latest_contradiction |= self._hypothesis_contradicted(pre_top_id, evidences)
            self._consumed_steps = index + 1
        self._step_count = len(past_steps)

        # 3. 获取当前领先假设
        top_list = self.manager.get_top_hypotheses(k=2)
        top = top_list[0] if top_list else None
        runner_up = top_list[1] if len(top_list) > 1 else None
        current_top_prob = top.probability if top else 0.0

        logger.info(
            "[dynamic_class] top=%s(%.3f) runner=%s contradiction=%s plan_remain=%d",
            top.name if top else "N/A",
            current_top_prob,
            runner_up.name if runner_up else "N/A",
            latest_contradiction,
            len(plan),
        )

        # 快照必须在信念更新后计算，确保返回的假设空间反映最新证据
        snapshot = self._snapshot()

        # 证据充分性门控: 关键证据源(日志)整体缺失(工具故障/服务不可达)时记下说明,
        # 供 _local_respond 在报告中诚实标注"证据不足", 不把并列猜测伪装成锁定根因。
        # 消融(关证据门控): 不再计算该说明 → 报告一律给出确定性结论(诚实性关闭)。
        # 门控要看"概率最高的假设是否已有正向支持"，不能用 snapshot[0]
        # （它是假设定义顺序，不是概率顺序；1212 曾因此把 99% 的外部依赖误判成无支持）。
        top_for_gate = (
            max(snapshot, key=lambda row: float(row.get("probability") or 0))
            if snapshot else None
        )
        sufficiency_note = (
            None if settings.ABLATION_DISABLE_EVIDENCE_GATE
            else _evidence_sufficiency_problem(
                past_steps,
                state.get("evidence_source_availability"),
                has_support_evidence=bool(_hypothesis_has_support(top_for_gate)),
            )
        )
        if sufficiency_note:
            logger.info("[dynamic_class] 证据门控: %s", sufficiency_note)
        # 消融开关透传给报告层(降级标注)
        degradation_label = not settings.ABLATION_DISABLE_DEGRADATION_LABEL

        # 4. 决策
        # 4.0 兼容旧常规诊断的安全兜底。自主终端调查不以固定步数认定完成。
        if self._step_count >= _MAX_STEPS and not state.get("autonomous_investigation"):
            logger.warning("[dynamic_class] 已达步数上限, 强制 respond")
            return {
                **_local_respond(state, snapshot, sufficiency_note, degradation_label=degradation_label),
                "hypothesis_space": snapshot,
                "belief_history": self._belief_history,
            }

        # 4.1 深度回溯重解释：已淘汰假设在后续观测中出现净支持证据时复活。
        # 置于"计划执行完毕/高置信 respond"之前——否则原计划耗尽的那一轮，
        # 回溯信号会被 4.x 的出报告分支吞掉，漏掉被错杀的真根因。
        # 消融(关假设保护): 不做回溯复活,被淘汰的假设不再有机会被救回。
        reactivated = (
            [] if settings.ABLATION_DISABLE_HYPOTHESIS_PROTECTION or not has_new_results
            else self._maybe_reactivate_hypotheses(past_steps)
        )
        if reactivated:
            snapshot = self._snapshot()  # 复活后重新快照，包含被激活假设
            self._last_top_prob = current_top_prob  # 防跃迁检测失效
            logger.info(
                "[dynamic_class] 深度回溯重解释 → replan: %s",
                [h.name for h in reactivated],
            )
            return self._build_replan_with_reactivated(
                past_steps, plan, snapshot, latest_contradiction, reactivated
            )

        # 4.2 计划执行完毕 → respond
        if not plan and past_steps:
            logger.info("[dynamic_class] 计划执行完毕, 出报告")
            return {
                **_local_respond(state, snapshot, sufficiency_note, degradation_label=degradation_label),
                "hypothesis_space": snapshot,
                "belief_history": self._belief_history,
            }

        # 4.2 高置信度 → respond
        if top and current_top_prob >= _RESPOND_THRESHOLD and current_top_prob >= _RESPOND_CONFIDENCE_FLOOR:
            runner_gap = current_top_prob - (runner_up.probability if runner_up else 0.0)
            # 修复(对抗测试 early_respond)：仅 gap 大还不够——次选假设必须已被充分排除
            # （绝对概率低于阈值），否则继续收集证据，避免在"症状"层过早收敛。
            runner_up_excluded = (
                runner_up is None or runner_up.probability < _RUNNER_UP_EXCLUDED_THRESHOLD
            )
            # 修复(对抗测试 late_surge)：剩余计划还有 >=2 步时，即使次选暂时被排除
            # 也不提前 respond——后续步骤可能带来翻转证据（如 app 日志 NullPointerException）。
            # 再收紧(对抗测试 early_respond)：**至少 3 轮独立观测**且在计划收尾
            # (剩 <=1 步) 时才允许高置信提前 respond；仅 2 步资源证据不足以盖棺
            # (len(plan)==1 时 step_count<3 不得 respond)，避免在"症状"层过早收敛
            # 而漏掉真根因(app 死循环导致的 CPU 高)。step_count>=4 兜底另见下方。
            plan_almost_done = len(plan) <= 1 and self._step_count >= 3
            if (
                runner_gap >= _MIN_GAP_FOR_RESPOND
                and runner_up_excluded
                and plan_almost_done
            ) or (self._step_count >= 4 and not state.get("autonomous_investigation")):
                logger.info(
                    "[dynamic_class] 高置信度(%.3f), gap=%.3f, runner_up_excluded=%s, plan_remain=%d → respond",
                    current_top_prob, runner_gap, runner_up_excluded, len(plan),
                )
                return {
                    **_local_respond(state, snapshot, sufficiency_note, degradation_label=degradation_label),
                    "hypothesis_space": snapshot,
                    "belief_history": self._belief_history,
                }

        # 4.3 对领先假设的强矛盾 → replan（旁开）
        if latest_contradiction and (
            state.get("autonomous_investigation") or self._step_count < _NO_REPLAN_AFTER
        ):
            logger.info("[dynamic_class] 矛盾触发 → replan")
            # 记录当前 top，供下一轮概率跃迁检测使用（否则矛盾 replan 后
            # _last_top_prob 保持 None，跃迁检测永久失效）
            self._last_top_prob = current_top_prob
            return self._build_replan_with_sidebar(past_steps, plan, snapshot, latest_contradiction)

        # 4.4 概率显著跃迁 → replan
        if self._significant_shift(current_top_prob):
            logger.info("[dynamic_class] 概率显著变化 → replan")
            return self._build_replan_with_sidebar(past_steps, plan, snapshot, latest_contradiction)

        # 4.5 隐藏假设孵化：top 持续偏低且已有证据积累 → 可能存在未覆盖的隐藏根因。
        # 门控:无任何非中性证据(所有观测全 neutral, top 停在先验)且输入也未携带隐藏线索时
        # 不孵化——此时只是"默认假设还没被检验",不是"默认假设解释不了观测"。
        if (
            self._step_count >= _INCUBATE_AFTER_STEPS
            and has_new_results
            and current_top_prob < _INCUBATE_TOP_THRESHOLD
            and self._incubate_allowed(input_text)
        ):
            spawned = self._maybe_spawn_hypotheses(input_text, past_steps)
            if spawned:
                snapshot = self._snapshot()  # 孵化后重新快照，包含新假设
                logger.info(
                    "[dynamic_class] 孵化隐藏假设 → replan: %s",
                    [h.name for h in spawned],
                )
                return self._build_replan_with_spawned(
                    past_steps, plan, snapshot, latest_contradiction, spawned
                )

        # 4.7 默认继续
        logger.info("[dynamic_class] 继续执行")
        self._last_top_prob = current_top_prob
        return {"hypothesis_space": snapshot, "belief_history": self._belief_history}

    def _snapshot(self) -> List[dict]:
        """返回当前假设空间的可序列化快照。"""
        return [h.model_dump() for h in self.manager.get_active_hypotheses()]

    def _record_belief(self) -> None:
        """记录当前轮各假设概率，供可视化信念变化曲线。"""
        if self._belief_history and self._belief_history[-1]['step'] == self._step_count:
            self._belief_history.pop()
        self._belief_history.append(
            {
                "step": self._step_count,
                "probabilities": {
                    h.id: h.probability for h in self.manager.get_active_hypotheses()
                },
            }
        )

    def _init_hypotheses(self, input_text: str, state: PlanExecuteState) -> None:
        """从输入和初始计划生成默认假设列表，并根据输入关键词微调先验。"""
        hypotheses = [h.model_copy(deep=True) for h in _DEFAULT_HYPOTHESES]
        text = input_text.lower()
        for h in hypotheses:
            hits = sum(1 for p in h.expected_findings if p.lower() in text)
            if hits:
                # 输入中提及相关线索时，给该假设一个微弱的先验抬头
                boost = min(0.08 * hits, 0.16)
                h.probability = max(0.01, min(h.probability + boost, 0.50))
        self.manager.add_hypotheses(hypotheses)

    def _incubate_weak_signals(self, evidences: List[Evidence]) -> None:
        """弱信号孵化：对获得支持但概率仍偏低的假设给予小幅鼓励。

        避免简单假设因先验低、证据弱而被过早淘汰，体现"旁开式"策略中对
        弱信号的容忍与孵化。
        """
        for ev in evidences:
            if ev.relation != "support" or ev.strength <= 0:
                continue
            h = self.manager.get_hypothesis(ev.target_hypothesis_id)
            if h is None or h.status != "active":
                continue
            if h.probability < 0.35:
                # 小幅抬升，避免一步登天；上限 0.35 防止过度自信
                h.probability = max(0.01, min(h.probability + 0.06, 0.35))

    def _raw_evidence_for(self, step_label: str, state: PlanExecuteState, step_index: int) -> str:
        """取当前步骤对应的工具原始返回（未加工的原始日志）。

        与 past_steps 同步追加、按同标签的执行次序对应。
        找不到（旧状态/无工具/工具无返回）返回空串，调用方自动回退到转述文本。
        """
        raw = state.get("raw_evidence", []) or []
        if not raw:
            return ""
        occurrence = sum(1 for s, _ in state.get("past_steps", [])[:step_index + 1] if s == step_label)
        matches = [r for s, r in raw if s == step_label]
        if 0 < occurrence <= len(matches):
            return str(matches[occurrence - 1] or "")
        return ""

    def _hypothesis_contradicted(
        self, hypothesis_id: str | None, evidences: List[Evidence]
    ) -> bool:
        """判断最新证据是否对指定假设构成矛盾。"""
        if not hypothesis_id:
            return False
        return any(
            ev.target_hypothesis_id == hypothesis_id and ev.relation == "contradict" and ev.strength > 0
            for ev in evidences
        )

    def _significant_shift(self, current_top_prob: float) -> bool:
        """与上一步最高概率比较，判断是否有显著跃迁。"""
        if self._last_top_prob is None:
            self._last_top_prob = current_top_prob
            return False
        shifted = abs(current_top_prob - self._last_top_prob) >= _REPLAN_TRIGGER_DELTA
        self._last_top_prob = current_top_prob
        return shifted

    def _build_replan(self, past_steps: list, current_plan: List[str]) -> List[str]:
        """基于当前假设排序生成验证计划。

        计划层仍以概率 >= 0.10 的候选为准：把低概率候选也塞进计划会引入大量
        泛化验证步骤，挤掉日志/指标取证，实测会让证据充分性从 ok 掉到 missing。
        低概率候选只在报告的候选排序里保留，不进入取证计划。
        """
        done = {s for s, _ in past_steps}
        candidates: List[str] = []
        for h in self.manager.get_top_hypotheses(k=3):
            if h.probability < 0.10 or h.status == "falsified":
                continue
            verify = f"验证 {h.name}"
            if verify not in done:
                candidates.append(verify)
            detail = f"深入排查 {h.name}"
            if detail not in done:
                candidates.append(detail)
        if not candidates:
            candidates = ["收集更多诊断信息", "交叉验证当前假设"]
        # 变更核查是因果层证据，replan 重建计划时必须保留，不能被"验证某假设"
        # 挤出计划——真实后端实测：初始计划含变更步骤，但两步后的 replan 把它
        # 丢掉，结论就落回症状层，同一故障两次归因不一致。
        change_markers = ("变更", "发布", "回滚", "扩缩容", "上线")
        pending_change = [
            step for step in current_plan
            if step not in done
            and any(marker in str(step) for marker in change_markers)
            and not _is_summary_step(step)  # 总结句里提到"变更"不等于要查变更
        ]
        for step in pending_change:
            if step not in candidates:
                candidates.insert(0, step)
        # 保留原 plan 中未执行的步骤作为补充，但不超过 4 步
        for step in current_plan:
            if step not in done and step not in candidates:
                candidates.append(step)
        return candidates[:4]

    def _build_replan_with_sidebar(
        self,
        past_steps: list,
        current_plan: List[str],
        snapshot: List[dict],
        latest_contradiction: bool,
    ) -> Dict[str, Any]:
        """构建 replan 计划，并按需开辟旁开验证支线（伪并行）。

        旁开验证步骤优先执行，执行后产生的观测与其他观测一样进入证据裁判与
        信念更新（全局证据池共享 = 合并）；分支状态在后续 decide 中更新。
        """
        done = {s for s, _ in past_steps}
        SidebarEngine.update_branch_status(self._sidebar_branches, done)

        base = self._build_replan(past_steps, current_plan)
        decision = self.sidebar_engine.decide(
            self.manager.get_active_hypotheses(),
            step_count=self._step_count,
            latest_contradiction=latest_contradiction,
            existing_branches=self._sidebar_branches,
        )

        plan = base
        if decision.should_sidebar:
            self._sidebar_branches.append(
                SidebarBranch(
                    id=f"sb-{self._step_count}-{decision.target_hypothesis_id}",
                    target_hypothesis_id=decision.target_hypothesis_id,
                    target_hypothesis_name=decision.target_hypothesis_name,
                    plan=decision.verification_steps,
                    status="running",
                    trigger_reason=decision.trigger_reason,
                    created_step=self._step_count,
                )
            )
            logger.info(
                "[dynamic_class] 旁开支线 → %s (原因: %s)",
                decision.target_hypothesis_name,
                decision.trigger_reason,
            )
            extra = [s for s in decision.verification_steps if s not in done]
            plan = (extra + base)[: _SIDEBAR_PLAN_CAP]

        return {
            "plan": plan,
            "hypothesis_space": snapshot,
            "sidebar_branches": [b.model_dump() for b in self._sidebar_branches],
            "belief_history": self._belief_history,
        }

    def _incubate_allowed(self, input_text: str) -> bool:
        """孵化门控：只有"默认假设确实被检验过仍解释不了"才允许孵化隐藏假设。

        判断条件(满足其一)：
          - 已观测到至少一条非中性证据：说明默认假设被真实证据检验过，
            top 仍低 → "现有假设解释不了观测"的孵化前提成立；
          - 输入文本本身携带隐藏故障线索：用户原始诉求直接点名
            (如"定时任务重叠导致卡顿")，此时无需等证据即可信任该线索。

        不加门控的后果(505 误孵化根因)：executor 步骤文本/计划回显常含泛词
        (如"构造最近 15 分钟的**时间窗口**"、"**调度**范围")，前几步观测全会被
        判成 neutral，top 停在先验 0.20(< 0.35)直接触发孵化，凭空扩展假设空间；
        孵化出的假设随后被"验证 <假设名>"步骤自证自答，盖过真实根因。
        """
        if self._evidence_seen:
            return True
        text = (input_text or "").lower()
        return any(
            kw in text
            for clue in self.hypothesis_generator.catalog
            for kw in clue.keywords
        )

    def _maybe_spawn_hypotheses(self, input_text: str, past_steps: list) -> List[Hypothesis]:
        """检测并孵化隐藏故障假设，返回新假设（已加入假设空间）。"""
        observations = [r for _, r in past_steps]
        spawned = self.hypothesis_generator.generate(
            self.manager.get_active_hypotheses(),
            observations,
            input_text=input_text,
            birth_step=self._step_count,
        )
        if spawned:
            self.manager.add_hypotheses(spawned)
        return spawned

    def _maybe_reactivate_hypotheses(self, past_steps: list) -> List[Hypothesis]:
        """深度回溯复查：对已淘汰假设在后续证据支持下重新激活。"""
        reactivated = []
        for h in self.reinterpreter.examine(
            self.manager.get_all_hypotheses(),
            current_step=self._step_count,
        ):
            restored = self.manager.reactivate(
                h.id,
                new_probability=self.reinterpreter.revival_probability,
                protection_rounds=self.reinterpreter.revival_protection_rounds,
            )
            if restored is not None:
                reactivated.append(restored)
        return reactivated

    def _build_replan_with_reactivated(
        self,
        past_steps: list,
        current_plan: List[str],
        snapshot: List[dict],
        latest_contradiction: bool,
        reactivated: List[Hypothesis],
    ) -> Dict[str, Any]:
        """在旁开 replan 基础上，把复活假设的验证步骤置顶。"""
        result = self._build_replan_with_sidebar(
            past_steps, current_plan, snapshot, latest_contradiction
        )
        done = {s for s, _ in past_steps}
        names = [h.name for h in reactivated]
        result["plan"] = _prepend_verification(result["plan"], names, done)
        return result

    def _build_replan_with_spawned(
        self,
        past_steps: list,
        current_plan: List[str],
        snapshot: List[dict],
        latest_contradiction: bool,
        spawned: List[Hypothesis],
    ) -> Dict[str, Any]:
        """在旁开 replan 基础上，把新孵化假设的验证步骤置顶。"""
        result = self._build_replan_with_sidebar(
            past_steps, current_plan, snapshot, latest_contradiction
        )
        done = {s for s, _ in past_steps}
        names = [h.name for h in spawned]
        result["plan"] = _prepend_verification(result["plan"], names, done)
        return result


def _prepend_verification(
    plan: List[str], names: List[str], done: set
) -> List[str]:
    """把指定假设的验证步骤置顶（未执行过），总长不超过计划上限。"""
    extra = [f"验证 {name}" for name in names if f"验证 {name}" not in done]
    return (extra + plan)[: _SIDEBAR_PLAN_CAP]
