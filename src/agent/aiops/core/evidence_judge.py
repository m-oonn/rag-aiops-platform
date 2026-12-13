"""证据裁判：将观测文本映射为对假设的 Evidence。

两级设计：
  1. LLM 语义裁判（judge_async，首选）：理解同义词/否定句/隐含证据，
     输出结构化判定；失败或未配置 LLM 时自动降级到规则。
  2. 规则裁判（judge，确定性兜底）：关键词模式匹配。
     - 优先使用假设自身定义的 expected_findings / contradictions 模式
     - 未定义时回退到内置关键词表
     - 同一条观测中可同时产生 support 与 contradict 证据（代理上报不一致场景）
"""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any, List, Literal, Optional

from pydantic import BaseModel, Field

from src.agent.aiops.core.hypothesis import Evidence, Hypothesis
from src.utils.logger import logger

if TYPE_CHECKING:
    from langchain_openai import ChatOpenAI

# 内置 fallback 关键词表：假设名称 -> (support_keywords, contradict_keywords)
_FALLBACK_KEYWORDS: dict[str, tuple[list[str], list[str]]] = {
    "基础设施/资源瓶颈": (
        ["cpu", "memory", "disk", "load", "资源", "性能", "负载", "使用率高", "fd", "文件描述符", "inode", "句柄", "oom", "耗尽"],
        ["cpu 正常", "memory 正常", "资源充足", "负载正常", "fd 正常", "inode 充足"],
    ),
    "应用层异常": (
        ["error", "exception", "crash", "应用", "服务", "业务异常", "死锁", "deadlock", "线程", "thread", "gc", "停顿", "stw", "jstack", "rejectedexecution", "端口冲突",
         "堆栈", "线程池", "死循环", "请求超时"],
        ["app 正常", "应用正常", "无错误", "线程正常", "无死锁"],
    ),
    "网络/连通性问题": (
        ["dial tcp", "connection refused", "connection reset", "tcp connect", "handshake",
         "握手失败", "网络不可达", "路由不可达", "无法解析域名", "域名解析失败", "dns 解析",
         "防火墙", "mtu", "分片", "丢包", "重传", "拥塞", "ssl", "tls", "证书过期", "icmp",
         "网络超时", "连接超时", "连接失败", "连接中断"],
        ["网络正常", "连接正常", "无超时", "ping 正常", "路由正常"],
    ),
    "配置错误": (
        ["config", "setting", "permission", "配置", "权限", "配置项", "阈值", "threshold", "超时设置", "时钟偏移"],
        ["配置正确", "配置正常", "配置匹配", "默认配置正常"],
    ),
    "外部依赖故障": (
        ["database", "redis", "api", "外部", "依赖", "第三方", "mq", "消息队列", "kafka", "replication", "主从", "同步", "不一致", "降级", "熔断", "慢查询", "锁等待", "连接池",
         "hikari", "connection pool", "slow query", "lock wait"],
        ["依赖正常", "外部服务正常", "database 正常", "redis 正常"],
    ),
    "服务接口异常": (
        ["endpoint", "p99", "circuit", "fallback", "熔断", "降级", "接口 错误率", "接口 耗时",
         "upstream connect", "reset before headers", "http 503", "503+upstream"],
        ["接口正常", "接口恢复", "无熔断"],
    ),
}

# ── 证据特异性（两级匹配：对象/复合信号 > 泛化症状词）──────────────
# 规则裁判是子串匹配，`api`、`依赖`、`超时`、`503` 这类泛词会在几乎每类故障里
# 出现。若与具体组件词同等计分，多个假设会同时被抬起，排序被"最泛的类别"吸收。
# 这里对命中的模式做特异性分级：具体组件/复合信号记 1.0，纯泛词记 0.45，
# 中间态记 0.8。特异性乘进支持证据的 log-odds，不改变已落盘证据原文。
_GENERIC_PATTERNS = frozenset({
    "error", "exception", "api", "依赖", "上游", "超时", "连接", "服务",
    "异常", "错误", "timeout", "503", "不可用", "不可达", "降级", "熔断",
    "同步", "不一致", "负载", "资源", "oom", "耗尽", "使用率高", "性能",
    "thread", "线程", "gc", "5xx", "端口", "请求", "响应", "失败",
})

_SPECIFIC_TERMS = frozenset({
    "redis", "database", "kafka", "kubelet", "oomkilled", "crashloopbackoff",
    "dns", "tls", "ssl", "inode", "deadlock", "connection refused",
    "connection reset", "connection timed out", "dial tcp", "reset by peer",
    "handshake", "堆栈", "线程池", "死循环", "连接池", "慢查询", "锁等待",
    "主从", "缓存集群", "消息队列", "文件描述符", "端口冲突", "证书过期",
    "握手失败", "丢包", "重传", "限流", "配置项", "阈值设置", "时钟偏移",
    # 英文实证症状(真实 ES 日志原文)：这些是组件/类名级的确定信号，
    # 与中文同义词(慢查询/锁等待/连接池)同等对待。
    "hikari", "connection pool", "slow query", "lock wait",
    "connection is not available", "rejectedexecution", "nullpointerexception",
    "upstream connect", "reset before headers", "no healthy upstream",
    "http 503", "endpoint latency", "error rate on",
})


def pattern_specificity(pattern: str) -> float:
    """返回单个命中模式的特异性权重。

    两级口径：
      1. 具体对象/复合失败信号（组件名、协议名、带数字或分隔符的复合词）→ 1.0；
      2. 纯泛化症状词（`api`、`依赖`、`超时`、`503`）→ 0.45，避免"谁都能命中"的词
         把某个类别抬成吸铁石；
      3. 其余短词 → 0.8，保留一定区分力但不与复合信号同权。

    `a+b` 是**复合模式**（要求同时出现），本身即高特异性信号 → 1.0。
    """
    value = str(pattern or "").strip().lower()
    if not value:
        return 0.4
    if _COMPOSITE_SEP in value:
        return 1.0
    if value in _SPECIFIC_TERMS:
        return 1.0
    if value in _GENERIC_PATTERNS:
        return 0.45
    if (any(ch.isdigit() for ch in value) or len(value) >= 6
            or any(sep in value for sep in (" ", "-", "_", "/", ":"))):
        return 1.0
    return 0.8


# ── 严重级权重（1a 机制收口）────────────────────────────────────
# 故障日志常按严重级标注 [ERROR]/[WARN]/[INFO]。主治症状以 ERROR/WARN 出现，
# 干扰/次生/噪声多为 INFO。这里按行解析严重级，对某一假设的**支持证据**按其
# 证据行的严重级加权：ERROR 主治强度保留、WARN 略降、仅来自 INFO 的干扰被压制，
# 从代码层强制"主治 > 干扰"，不依赖 LLM 是否自觉遵守 prompt。
_SEVERITY_WEIGHT = {"ERROR": 1.0, "WARN": 0.9, "INFO": 0.45}
_SEVERITY_UNKNOWN = 0.7  # 观察文本无严重级标注时给一个中性折扣

# 证据累计（1010 修复）：同一步内的额外具体症状按 0.6^k 递减累计，
# 最多追加 3 条（0.6/0.36/0.216，总增量≈1.18），避免单批日志无限抬置信度。
_EXTRA_SUPPORT_DECAY = 0.6
_MAX_EXTRA_SUPPORTS = 3


def _iter_log_entries(value: Any, depth: int = 0):
    """从结构化日志返回里逐条产出 (level, message)；解析不了则什么都不产出。"""
    if depth > 8:
        return
    if isinstance(value, str):
        stripped = value.strip()
        if stripped[:1] not in ("{", "["):
            return
        try:
            value = json.loads(stripped)
        except ValueError:
            return
    if isinstance(value, dict):
        level = value.get("level") or value.get("severity")
        message = value.get("message") or value.get("msg") or value.get("text")
        if isinstance(level, str) and isinstance(message, str):
            yield level.upper(), message
        for item in value.values():
            yield from _iter_log_entries(item, depth + 1)
    elif isinstance(value, list):
        for item in value:
            yield from _iter_log_entries(item, depth + 1)

# 严重级归属用关键词：比"判定关键词"更宽，用于判断某条日志行"关系到哪个假设"，
# 从而只对确实来自 INFO 干扰行的支持证据做压制（不削弱 ERROR 主治）。
_ATTR_KEYWORDS: dict[str, list[str]] = {
    "基础设施/资源瓶颈": [k.lower() for k in _FALLBACK_KEYWORDS["基础设施/资源瓶颈"][0]]
    + ["cpu 使用", "内存使用", "线程池", "gc pause", "负载", "排队", "worker pool"],
    "应用层异常": ["exception", "error", "stacktrace", "堆栈", "oom", "outofmemory",
                "nullpointer", "rejected", "rejected execution", "crash", "崩溃",
                "死锁", "deadlock", "线程", "thread", "st str", "stall", "gc", "5xx"],
    "网络/连通性问题": ["connect", "timed out", "timeout", "超时", "connection",
                   "连接", "丢包", "handshake", "握手", "dial tcp", "refused",
                   "reset", "网络", "dns", "routing", "路由", "icmp", "重传", "tls", "ssl"],
    "配置错误": ["config", "配置", "阈值", "threshold", "429", "限流", "routing",
              "permission", "权限", "时钟偏移", "timeout setting", "revision", "rate limit"],
    "外部依赖故障": ["database", "redis", "mq", "kafka", "api", "503", "依赖",
                 "fallback", "降级", "熔断", "慢查询", "锁等待", "replication",
                 "主从", "cache cluster", "消息队列", "consumer", "消费", "上游",
                 "hikari", "connection pool", "slow query", "lock wait"],
    "服务接口异常": ["endpoint", "p99", "5xx", "upstream", "circuit", "fallback",
                 "接口", "熔断", "降级", "reset before headers"],
}

_LEVEL_TAG_RE = re.compile(r"\[(error|warn|info)\]\s*", flags=re.IGNORECASE)

# ── 复合模式（同一批观测里必须同时出现）─────────────────────────
# 单个 `503` 是泛词(外部依赖/应用层都会命中)，单看它会把"网关对外 5xx、上游转发
# 失败"读成依赖故障；`503+upstream` 这种组合只在接口层出现，是高特异性信号。
_COMPOSITE_SEP = "+"

# 条件矛盾：某条矛盾模式只在该观测**缺少更明确的同类根因信号**时才算数。
# `gc pause` 本是 707(资源瓶颈) 用来排除应用层的旁证；但当同一批日志里已有
# ERROR 级的应用层主治(NullPointerException / RejectedExecutionException)时，
# GC 停顿是它的**次生症状**，不能再抵消应用层支持(search-service 实测评测：
# NPE 堆栈 + WARN "GC pause 1.2s" 曾因这条矛盾把应用层压下去)。
_CONDITIONAL_CONTRADICTIONS: dict[str, dict[str, tuple[str, ...]]] = {
    "应用层异常": {
        "gc pause": ("nullpointer", "rejectedexecution", "stacktrace", "outofmemory",
                     "thread dump", "deadlock", "死锁", "堆栈"),
    },
}


def _pattern_hit(text: str, pattern: str) -> bool:
    """模式是否在 text 中成立（支持 `a+b` 复合模式与 `503 未复现` 这类否定语境）。"""
    parts = [p.strip() for p in str(pattern or "").split(_COMPOSITE_SEP) if p.strip()]
    if len(parts) > 1:
        return all(_has_affirmed_hit(text, p) for p in parts)
    return _has_affirmed_hit(text, pattern)


# ── 否定语境识别（规则裁判，2026-12-08）──────────────────────────
# 规则裁判是裸子串匹配：`503 未复现`、`与下游依赖不可用无关` 都会命中支持词，
# 把「否定了这个现象」读成「观察到了这个现象」。真实页面复跑（web-844ed79e）
# 在健康现场就是这样被推成「外部依赖故障 92.6%」。这里在命中处取**同一分句内**
# 的短窗口，一旦出现否定标记就认为该次命中不成立，不产生支持证据。
#
# 刻意只收「明确表达未观察到/无关」的多字短语：
#   - 不收裸 `不`/`无`：`依赖不可用`、`无法连接` 本身是正向故障证据；
#   - 不收英文 `not` / `failed to`：`failed to connect to database` 是依赖故障的正证；
#   - 窗口按标点切分，避免 `未发现异常，依赖不可用` 的否定串到下一个分句。
_NEGATION_MARKERS = (
    "未复现", "未出现", "未发生", "未发现", "未检测到", "未观察到", "未被发现", "未见", "未找到",
    # 裸「没有」「未有」本身即「无此现象」，不撞「无法连接」这类故障正证；
    # 裸「无」仍不收（「无响应」「无法连接」是故障表述）。
    "没有", "未有",
    "没有复现", "没有出现", "没有发生", "没有发现", "并未",
    "不存在", "未能", "无任何",
    "无关", "不相关", "不相干",
    "已恢复正常", "已恢复", "已排除", "不成立", "误报",
    "not reproduced", "not observed", "was not observed", "no evidence of",
    "no longer", "ruled out", "did not occur", "does not occur",
)
# 命中点前后各取多长文本来找否定标记（按分句截断后再判断）。
_NEGATION_WINDOW = 12
_CLAUSE_SPLIT_RE = re.compile(r"[，。；;、:：!?！？\n]")
# 另起一行：顿号 **不是** 另起一个否定作用域。中文的并列项共享同一个前缀否定：
#   「未发现线程池耗尽、堆栈异常或请求超时」
# 里的「堆栈异常」「请求超时」同样被「未发现」管辖。
# 第 7 次真实运行（default-3e45ec4c）在健康现场就是这样把这句读成了 h_app 的 support 1.0。
# 转折词（但/却/然而/不过）算断开：「未发现异常，但接口又 503」的后半句不能被前半句否定。
# 値得注意：这里**不**把裸「无」当否定标记。「无法连接」「服务无响应」是故障正证，
# 把它们读成否定就是反向误伤。「无 A、无 B」形式建议写成「未发现 A、B」或「均无异常」。
_CLAUSE_BREAK_RE = re.compile(r"[，。；;：：!?！？\n]|但|却|然而|不过")
# 并列项共享前缀否定时，向左回溯的最大字符数。
_NEGATION_LOOKBACK = 80


def _clause_tail(text: str, start: int, width: int) -> str:
    """取 start 之前、同一分句内的最后 width 个字符。"""
    chunk = text[max(0, start - width):start]
    return _CLAUSE_SPLIT_RE.split(chunk)[-1]


def _clause_prefix(text: str, start: int, width: int = _NEGATION_LOOKBACK) -> str:
    """取 start 之前、同一分句内的文本（顿号不算分句边界）。

    命中点在并列串的后几项时也要能回溯到整串的否定前缀，
    所以这里用 80 字的宽度，不用 12 字的短窗口。
    """
    chunk = text[max(0, start - width):start]
    return _CLAUSE_BREAK_RE.split(chunk)[-1]


def _clause_head(text: str, end: int, width: int) -> str:
    """取 end 之后、同一分句内的前 width 个字符。"""
    chunk = text[end:end + width]
    return _CLAUSE_SPLIT_RE.split(chunk)[0]


def _is_negated(text: str, start: int, end: int) -> bool:
    """命中区间 [start, end) 是否处在否定语境中。

    中文的否定标记可在词前（「未复现 503」）也可在词后（「503 未复现」「依赖不可用无关」），
    所以前后都要看；英文只收明确的"未观察到"型短语，不看裸 not。
    """
    before = _clause_prefix(text, start)
    after = _clause_head(text, end, _NEGATION_WINDOW)
    return any(m in before for m in _NEGATION_MARKERS) or any(
        m in after for m in _NEGATION_MARKERS
    )


def _has_affirmed_hit(text: str, pattern: str) -> bool:
    """pattern 在 text 中是否至少有一处未被否定语境修饰。"""
    needle = pattern.lower()
    if not needle:
        return False
    start = 0
    while True:
        idx = text.find(needle, start)
        if idx < 0:
            return False
        if not _is_negated(text, idx, idx + len(needle)):
            return True
        start = idx + 1


# ── 原始工具返回的结构清洗（规则裁判，2026-12-08）───────────────
# 打开 ENABLE_RAW_EVIDENCE_FOR_JUDGE 后，规则裁判第一次看到工具返回原文，
# 于是也第一次看到包裹日志正文的 JSON 外壳。实测（web-844ed79e）三类污染：
#   1. `search_log` 把查询词原样回显在 `"query"` 里，裁判把用户/模型自己
#      写的 `database OR redis OR connection reset` 当成现场证据；
#   2. `"id": "lc_2487431b-fd65-..."` 的 UUID 片段命中基础设施裸词 `fd`；
#   3. 键名 `"endpoint"` 命中服务接口的裸词 `endpoint`。
# 清洗只作用于关键词匹配的输入，不影响落盘审计与 LLM 裁判看到的原文。
_SHELL_KEYS = (
    "query", "id", "call_uid", "tool_call_id",
    # 指标查询的字段名与白名单是"我们查了什么"，不是现场观测：
    # `allowed_fields` 会把 fd / inode / oom 等全部字段名带进匹配文本，
    # 曾让 909 容器场景在"验证容器问题"步骤被基础设施假设以 1.0 抢走。
    "metric", "metric_name", "allowed_fields", "promql", "expression",
)
# ── 非观测返回的整行剔除（2026-12-09）──────────────────────────
# 原始返回里混着三类"不是现场观测"的东西，规则裁判却把它们当现场：
#   1. 工具调用失败的回显（`工具 'x' 调用超时(>15s)，请检查该服务是否正常运行`）：
#      这是"我们没能采集"，不是"现场出了故障"；
#   2. `data_source=unavailable` 的返回：同样表示该项没能采到，正文里的
#      `unavailable`/`无有效指标` 会被依赖/应用假设当成命中；
#   3. `data_source=knowledge_base` 的正文：运维手册与官方文档是**参考资料**，
#      里面天然写满 redis/连接池/慢查询/线程池/死锁——按关键词匹配必然全假设
#      一起涨，等于用教科书给每个假设发一张支持票（run26 实测：单步知识库
#      就把 4 条假设同时抬到 1.0）。
# 只剔除这三类整行，真实日志/指标/端口/健康探测的正文不受影响。
_DROP_DATA_SOURCES = frozenset({"unavailable", "knowledge_base", "tool_execution"})
# 探测层：结果只描述"探测目标"，不直接等于被诊断服务的故障层。
# 目标地址往往是执行器自己猜的（127.0.0.1 / 服务名），refused、DNS 失败甚至
# 超时都可能只是"目标没部署/目标名不可解析"，不能据此判服务的网络故障。
# 健康现场实测：端口探测 refused/超时被读成网络故障 53%~57% 并给出确定性结论。
_PROBE_DATA_SOURCE = "probe_target"
_TOOL_FAILURE_ECHO_RE = re.compile(r"^工具 '[^']*' 调用(超时|失败|连接失败)")


def _decode_layers(value: Any, depth: int = 0) -> Any:
    """把多层 `json.dumps` 包裹的字符串逐层解开，解不动就原样返回。

    除了 `{`/`[` 结构，还要解掉 `json.dumps` 出来的字符串字面量——executor
    落盘的原文是 `json.dumps(content)`，失败回显因此带着一层引号。
    """
    while depth < 4 and isinstance(value, str):
        stripped = value.strip()
        if not stripped or stripped[0] not in ("{", "[", '"'):
            return value
        try:
            decoded = json.loads(stripped)
        except ValueError:
            return value
        if decoded == value:
            return value
        value = decoded
        depth += 1
    return value


def _iter_payload_dicts(value: Any, depth: int = 0):
    """遍历返回结构里的全部 dict（含字符串中的嵌套 JSON）。"""
    if depth > 8:
        return
    if isinstance(value, dict):
        yield value
        for item in value.values():
            yield from _iter_payload_dicts(item, depth + 1)
    elif isinstance(value, list):
        for item in value:
            yield from _iter_payload_dicts(item, depth + 1)
    elif isinstance(value, str):
        nested = _decode_layers(value, depth)
        if isinstance(nested, (dict, list)):
            yield from _iter_payload_dicts(nested, depth + 1)


def _line_is_non_observational(line: str) -> bool:
    """判断一行原始返回是否属于"非现场观测"（失败回显/未采到/知识库/探测目标不可用）。"""
    stripped = line.strip()
    if not stripped:
        return True
    decoded = _decode_layers(stripped)
    if isinstance(decoded, str):
        return bool(_TOOL_FAILURE_ECHO_RE.match(decoded.strip()))
    nodes = list(_iter_payload_dicts(decoded))
    # 探测结果描述的是"探测目标"而不是被诊断服务：目标地址常由执行器猜测，
    # 连接被拒绝/解析失败/超时都可能是"目标没部署"，不能判服务的故障层。
    if any(str(node.get("data_source") or "").strip().lower() == _PROBE_DATA_SOURCE
           for node in nodes):
        return True
    for node in nodes:
        source = node.get("data_source")
        if isinstance(source, str) and source.strip().lower() in _DROP_DATA_SOURCES:
            return True
    return False


def _drop_non_observational(text: str) -> str:
    """剔除失败回显、`unavailable` 与知识库正文，只留现场观测。"""
    if not text:
        return text
    kept = [line for line in text.splitlines() if not _line_is_non_observational(line)]
    return "\n".join(kept)
_SHELL_PAIR_RE = re.compile(
    r'\\*"(?:%s)\\*"\s*:\s*(?:\\*"(?:[^"\\]|\\.)*\\*"|[-+0-9.eE]+|true|false|null)' % "|".join(_SHELL_KEYS)
)
# 解析不了（被截断）时只能按行正则兜底。此时不仅要删 `query`/`id` 这些值，
# 连**键名本身**也要删：`"endpoint": "http://…/health"` 的键名 `endpoint` 会命中
# 服务接口假设的裸词，制造一条毫无现场依据的支持（web-c86594b3 报告第 8 步实测）。
_KEY_NAME_RE = re.compile(r'\\*"[A-Za-z_][A-Za-z0-9_]*\\*"\s*:')
# 助手的转述摘要会把查询语句原样回显成「搜索词「database OR redis」」（report_text.py
# 的空结果模板）。那是我们怎么问的，不是现场观测，同样要在匹配前剥掉。
_QUERY_ECHO_RE = re.compile(r"[，,]?\s*搜索词「[^」]*」")


def _payload_leaves(value: Any, depth: int = 0) -> List[str]:
    """把工具返回的 JSON 结构拆成"叶子文本"：只留内容，不留键名。"""
    if depth > 8:
        return []
    if isinstance(value, dict):
        # MCP 包装层 [{"type": "text", "text": "<真正的返回>"}]：只取 text。
        if isinstance(value.get("text"), str):
            return _payload_leaves(value["text"], depth + 1)
        out: List[str] = []
        for key, item in value.items():
            if str(key) in _SHELL_KEYS:
                continue
            out.extend(_payload_leaves(item, depth + 1))
        return out
    if isinstance(value, list):
        out = []
        for item in value:
            out.extend(_payload_leaves(item, depth + 1))
        return out
    if isinstance(value, str):
        stripped = value.strip()
        if stripped[:1] in ("{", "["):
            try:
                return _payload_leaves(json.loads(stripped), depth + 1)
            except ValueError:
                pass
        return [value]
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        # 数值样本（指标点、耗时、条数）不参与关键词匹配：真实数据里 `1.503`
        # 这类采样值会被裸词 `503` 命中，把正常指标读成外部依赖故障。
        return []
    return []


def _strip_payload_shell(text: str) -> str:
    """剥掉工具返回的 JSON 外壳：键名、`query` 回显与调用标识。

    工具返回通常是 `[{"type": "text", "text": "<json 字符串>"}]` 被多层转义后
    的形态，键名与 `query` 属"我们怎么问的"，不是"现场是什么样"。可解析时
    按结构取叶子文本；解析不了（截断/非 JSON）时退回正则只删键值对。
    多个工具返回是以换行拼接的，按行处理，避免整块解析失败后全部走正则。
    """
    if not text:
        return text
    text = _QUERY_ECHO_RE.sub("", text)
    lines: List[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            parsed = json.loads(stripped)
        except ValueError:
            # 先删 query/id 的键值对，再删剩下的键名；顺序反了会让值失去键名可锚点。
            lines.append(_KEY_NAME_RE.sub(" ", _SHELL_PAIR_RE.sub(" ", stripped)))
            continue
        leaves = _payload_leaves(parsed)
        if not leaves:
            # 结构能解析但全是布尔/空值：仍要把键名去掉再交给关键词匹配。
            lines.append(_KEY_NAME_RE.sub(" ", _SHELL_PAIR_RE.sub(" ", stripped)))
            continue
        lines.append("\n".join(leaves))
    return "\n".join(lines) if lines else text


def _strip_severity_tags(text: str) -> str:
    """剥离行首的严重级标记 [ERROR]/[WARN]/[INFO]。

    此类标记是日志的严重级元数据而非证据内容。关键词匹配若不剥离，会误判
    例如假设模式 `error` 命中 `[ERROR]` 行，凭空给应用层假设判出支持证据
    （303 场景误判的确定性复现根因）。严重级仍保留在原文本中被
    _severity_multiplier_for 解析使用，这里只影响 evidence 的关键词匹配。
    """
    if not text:
        return text
    return _LEVEL_TAG_RE.sub("", text)


# ── LLM 语义裁判 ──────────────────────────────────────────
# 让 LLM 理解同义词、否定句与隐含证据，输出对每个假设的判定。
_EVIDENCE_SYSTEM_PROMPT = (
    "你是故障诊断领域的证据裁判。给定一段观测文本和一组诊断假设，"
    "判断该观测对**每个**假设是 support(支持)、contradict(矛盾) 还是 neutral(无关)。\n"
    "要求：\n"
    "1. 正确理解否定句与语义（例如「cpu 高的情况并未出现」应判定基础设施为 contradict，"
    "而非把其中的『cpu 高』当成支持）；\n"
    "2. 正确识别同义表述（例如「处理器满载 / CPU 使用率接近 100%」应支持资源瓶颈）；\n"
    "3. 仅根据观测文本本身判断，不要臆测未提供的信息；\n"
    "4. strength 表示证据强度：0~1，明确命中给 0.6~1.0，弱线索给 0.3~0.5。\n"
    "5. 观测中的『未找到 / 不存在 / 无可用资源』（如未找到日志主题、无知识库、"
    "服务未注册）是环境资源缺失，**不应**据此判定为配置错误，应判 neutral 或"
    "结合上下文支持更相关的假设；指标峰值超过阈值属于资源/性能问题，"
    "不要把它解读为阈值配置错误。\n"
    "6. 因果链/级联场景中，链首的触发事件（如 DNS 解析失败、故障注入、DDoS 流量、"
    "变更/发布操作）通常是根因；后续观测多为级联症状，症状证据不应覆盖根因证据。"
    "当观测同时指向链首触发事件与级联症状时，链首对应假设必须判 support 且 strength≥0.6，"
    "级联症状对应假设判 neutral 或低强度，不得因症状证据更多/更靠后就把根因反转。\n"
    "7. 消息中间件（Kafka/MQ）的消费端问题（lag 积压、rebalance、消费者处理变慢、"
    "消费组异常）属于应用层异常；外部依赖故障仅指依赖方本身不可用或响应超时。"
    "若观测**只**提到 MQ/Kafka 消费 lag/积压/rebalance/消费者处理变慢，判应用层 support(strength≥0.6)。"
    "但若观测**同时**包含依赖方本身不可用的强证据（如第三方 API 持续 503、缓存集群节点不可达、"
    "数据库/Redis 连接失败、消息队列本身不可用、连接池耗尽），则依赖方不可用是链首根因，"
    "MQ consumer lag 只是级联次生症状——此时必须判外部依赖故障 support(strength≥0.6)、"
    "应用层判 neutral 或弱支持(strength≤0.3)，不得被 MQ lag 的主观测带偏。"
    "（遵循第 6 条因果链原则：链首触发事件优先，级联症状不覆盖根因。）\n"
    "8. 混沌工程、演练平台或故障注入只是背景信息，不能据此决定故障层级。"
    "只有具体的链路观测才能支持网络假设；注入CPU负载、应用异常或配置错误时，"
    "应分别核对相应假设。未启用的注入或平台正常状态不构成业务故障证据。\n"
    "9. 由版本升级/回滚/降级直接触发并通过回退版本解决的问题（如 SDK 行为变更、"
    "客户端协议不兼容）属于应用层异常，而不是配置变更；『回退/回滚版本』是验证手段，"
    "不要把动作本身判为配置变更。但灰度发布/滚动发布/部署操作直接触发的故障"
    "（如部分节点配置不一致、新版本参数/环境变量错误）属于配置变更/部署问题，"
    "『回滚灰度』同样只是验证手段。区分标准：SDK/客户端/服务端软件版本的行为变更→"
    "应用层异常；发布/部署/灰度/配置动作本身导致的故障→配置变更/部署问题。\n"
    "10. 同一条观测通常只指向最相关的 1~2 个假设：只对其明确相关的假设给出"
    "support/contradict（strength≥0.5），其余假设若无明确关联判 neutral(strength=0)；"
    "避免为覆盖全部假设而对多条假设同时给出高强度判定，那会稀释证据信号。\n"
    "11. 周期性/有规律的故障（如整点、固定时间点触发）是真实故障的强信号，"
    "不应判为『无故障/监控误报』；『无故障』假设只适用于监控/告警/采集链路本身"
    "被证实有误（如误报、采集脚本 bug）的场景。『某时段指标正常』只说明故障是间歇性的，"
    "不能作为无故障的证据。\n"
    "12. 定位层级区分（重要）：『timeout / 超时 / connect / 连接失败』是**通用症状词**，"
    "出现它们**并不自动**判给网络。必须先判断故障被定位到哪一层："
    "观测明确指出链路/传输层证据（TCP 握手未完成、connection reset、dial tcp 失败、"
    "connection refused、丢包、重传、DNS 解析失败、路由/网络不可达、防火墙拦截、证书过期）"
    "才判网络/连通性问题 support；指向数据库/Redis/MQ/依赖调用超时→外部依赖或应用层；"
    "出现异常堆栈/进程/线程/队列→应用层异常；只出现资源指标波动→基础设施。"
    "示例：『请求 database 超时，SqlTimeoutException』应判外部依赖或应用层，**不是**网络；"
    "『dial tcp 10.0.4.55:443 ... handshake stalled』才是网络。\n"
    "13. 主治 vs 干扰：若观测中的多条日志带有严重级别(ERROR/WARN/INFO)，级别为 ERROR/WARN 的"
    "主治信号证据强度应**显著高于** INFO 级别的弱干扰信号；无关/弱干扰信号判 neutral 或低强度，"
    "不得让一条弱干扰推翻多条强主治。\n"
    "14. 容器层信号锁定：观测出现 kubelet / pod 驱逐(evict) / OOMKilled / CrashLoopBackOff / "
    "容器重启等容器编排层明确信号时，即使同时出现 node memory pressure / disk pressure / "
    "节点资源压力 等表述，也应判定容器问题 support(strength≥0.6)，基础设施/资源瓶颈判 neutral "
    "或弱支持(strength≤0.3)——node/disk pressure 是容器被驱逐的触发条件，属容器层现象，"
    "不是泛资源瓶颈，不得把容器场景判成基础设施/资源瓶颈。\n"
    "15. GC/内存分配阻塞属资源瓶颈（707 修复）：观测出现 GC 停顿（GC pause / gc pause / "
    "停顿 lengthening）或内存分配阻塞（blocked on allocation / allocation / 分配阻塞 / 内存分配）时，"
    "即使伴随 'threads blocked' / 'application threads' 等字样，只要上下文是 GC 或内存分配，"
    "也应判定基础设施/资源瓶颈 support(strength≥0.5)，应用层异常判 neutral 或弱支持(strength≤0.3)——"
    "GC 停顿与分配阻塞是内存压力症状，不是应用层线程逻辑问题；不得仅因 'threads blocked' 字样"
    "就把资源瓶颈场景判成应用层异常。"
)


class _EvidenceVerdict(BaseModel):
    """LLM 对单个假设的判定。"""

    target_hypothesis_id: str = Field(description="假设 ID")
    relation: Literal["support", "contradict", "neutral"] = Field(description="support / contradict / neutral")
    strength: float = Field(ge=0.0, le=1.0, description="证据强度 0~1")
    reasoning: str = Field(description="一句话判定理由")


class _EvidenceBatch(BaseModel):
    """LLM 对全部假设的批量判定。"""

    verdicts: List[_EvidenceVerdict] = Field(description="对每个假设的判定")


class EvidenceJudge:
    """两级证据裁判器：LLM 语义优先，规则关键词兜底。

    Args:
        llm: 可选 ChatOpenAI 实例。提供时 judge_async 走 LLM 语义判断；
             失败或未提供时降级到规则 judge()（同步，确定性）。
             生产装配里只有 settings.ENABLE_LLM_EVIDENCE_JUDGE 为真时才会传入 llm
             （dynamic_classification.py 的 _maybe_create_judge_llm）。默认关闭，
             此时本类的规则分支仍在用，只是 _EVIDENCE_SYSTEM_PROMPT 不参与调用。
    """

    def __init__(self, llm: Optional[Any] = None) -> None:
        self._llm = llm

    async def judge_async(
        self,
        hypotheses: List[Hypothesis],
        observation: str,
        step: int = 0,
        source: str = "executor",
    ) -> List[Evidence]:
        """LLM 语义裁判；LLM 不可用或失败时降级到规则裁判。"""
        # 两条分支都必须先剔除非观测来源：否则 LLM 也会把知识库手册里的
        # "redis 慢查询/连接池耗尽" 当成现场证据（规则裁判同样受影响）。
        observation = _drop_non_observational(
            observation if isinstance(observation, str) else str(observation)
        )
        if self._llm is not None:
            try:
                return await self._judge_with_llm(hypotheses, observation, step, source)
            except Exception as e:
                logger.warning(
                    "[evidence_judge] LLM 判定失败,降级规则: %s: %s", type(e).__name__, e
                )
        return self.judge(hypotheses, observation, step, source)

    async def _judge_with_llm(
        self,
        hypotheses: List[Hypothesis],
        observation: str,
        step: int,
        source: str,
    ) -> List[Evidence]:
        """调用 LLM 结构化输出，把观测映射为对每个假设的证据。"""
        hyp_lines = "\n".join(
            f"- id={h.id} name={h.name}: "
            f"若为真,预期出现 {' / '.join(h.expected_findings[:6])};"
            f"不应出现 {' / '.join(h.contradictions[:6])}"
            for h in hypotheses
        )
        messages = [
            ("system", _EVIDENCE_SYSTEM_PROMPT),
            ("human", f"观测文本：\n{observation}\n\n假设列表：\n{hyp_lines}\n\n请为每个假设输出判定。"),
        ]

        structured = self._llm.with_structured_output(_EvidenceBatch, method="function_calling")
        result = await structured.ainvoke(messages)

        expected_ids = {h.id for h in hypotheses}
        returned_ids = [v.target_hypothesis_id for v in result.verdicts]
        if len(returned_ids) != len(expected_ids) or set(returned_ids) != expected_ids:
            raise ValueError("LLM 判定必须与本次假设一一对应")
        evidences: List[Evidence] = []
        for v in result.verdicts:
            evidences.append(
                Evidence(
                    source=source,
                    target_hypothesis_id=v.target_hypothesis_id,
                    relation=v.relation,
                    strength=min(max(v.strength, 0.0), 1.0),
                    description=f"[LLM] {v.reasoning}",
                    step=step,
                )
            )
        if not evidences:
            raise ValueError("LLM 未返回任何判定")

        return self._apply_severity_weighting(hypotheses, observation, evidences)

    def judge(
        self,
        hypotheses: List[Hypothesis],
        observation: str,
        step: int = 0,
        source: str = "executor",
    ) -> List[Evidence]:
        """将 observation 转换为对每个假设的 Evidence 列表。"""
        raw = observation if isinstance(observation, str) else str(observation)
        # 先剔掉"不是现场观测"的行：工具失败回显（`工具 'x' 调用超时…`）、
        # `data_source=unavailable`（没采到）与知识库正文（参考资料）。
        # 它们原来会把"我们没采集到"/"手册里提到的词"读成"现场出现了该故障"。
        text = _drop_non_observational(raw).lower()
        # 关键词匹配用剥离严重级标记后的文本：`[ERROR]` 是日志的严重级元数据，
        # 不是证据内容。否则规则裁判会误以为正文出现了 "error"(303:外部依赖故障场景，
        # 应用层假设被 [ERROR] 标记本身命中 `error` 判出 spurious 支持 0.55)。
        # 严重级仍保留在原 observation 中，供 _apply_severity_weighting 加权。
        # 原始工具返回要先剥掉 JSON 外壳：键名（`"endpoint"`）与查询回显
        # （`"query": "database OR redis"`）会把"我们怎么问的"读成"现场是什么样"。
        # 转述文本基本不含 JSON，此处对其无副作用。
        match_text = _strip_payload_shell(_strip_severity_tags(text))
        evidences: List[Evidence] = []

        for h in hypotheses:
            support_patterns = h.expected_findings or []
            contradict_patterns = h.contradictions or []

            # 若假设没有显式模式，使用 fallback 关键词
            if not support_patterns and not contradict_patterns:
                support_patterns, contradict_patterns = self._fallback_patterns(h.name)

            # 命中必须"未被否定"：`503 未复现` 不算观察到 503；`a+b` 复合模式要求同时出现。
            support_hits = [p for p in support_patterns if _pattern_hit(match_text, p)]
            # 条件矛盾：同一批观测里已有更明确的同类根因信号时，次生症状不再算矛盾
            # （NPE 堆栈 + "GC pause" → GC 停顿是次生，不是"不是应用层"的旁证）。
            conditional = _CONDITIONAL_CONTRADICTIONS.get(h.name, {})
            contradict_hits = [
                p for p in contradict_patterns
                if _pattern_hit(match_text, p)
                and not any(_pattern_hit(match_text, sup)
                            for sup in conditional.get(p.strip().lower(), ()))
            ]

            if support_hits:
                # 两级匹配：具体对象/复合信号与纯泛词命中不同权。support_hits 里只要
                # 有一条具体信号就按 1.0；全是泛词时降到 0.45，避免 `api`/`依赖`/`503`
                # 这类词把多个类别同时抬起。
                specificity = max(pattern_specificity(p) for p in support_hits)
                evidences.append(
                    Evidence(
                        source=source,
                        target_hypothesis_id=h.id,
                        relation="support",
                        strength=self._compute_strength(support_hits, support_patterns),
                        specificity=specificity,
                        description=f"观测命中支持模式: {', '.join(support_hits)}",
                        step=step,
                    )
                )
                # 证据累计（1010 修复）：一步日志里常有多个**互相独立**的症状
                # （p99 升高 / error rate / circuit breaker / fallback）。旧实现把它们
                # 压成一条 strength≤1.0 的证据，7 类假设竞争归一后只能到 ~0.33，
                # 排序正确却判 uncertain。这里对额外命中的具体模式按 0.6^k 递减追加，
                # 只累计 specificity≥0.8 的具体信号，纯泛词仍只算基础那一条。
                extra_patterns = [
                    p for p in sorted(support_hits, key=pattern_specificity, reverse=True)
                    if pattern_specificity(p) >= 0.8
                ][1:]
                for rank, pattern in enumerate(extra_patterns[:_MAX_EXTRA_SUPPORTS], start=1):
                    evidences.append(
                        Evidence(
                            source=source,
                            target_hypothesis_id=h.id,
                            relation="support",
                            strength=round(_EXTRA_SUPPORT_DECAY ** rank, 3),
                            specificity=pattern_specificity(pattern),
                            description=f"追加命中支持模式: {pattern}",
                            pattern=f"rule:{pattern}",
                            step=step,
                        )
                    )

            if contradict_hits:
                evidences.append(
                    Evidence(
                        source=source,
                        target_hypothesis_id=h.id,
                        relation="contradict",
                        strength=self._compute_strength(contradict_hits, contradict_patterns),
                        description=f"观测命中矛盾模式: {', '.join(contradict_hits)}",
                        step=step,
                    )
                )

            # 没有任何命中时，生成一条 neutral 证据占位，便于追踪
            if not support_hits and not contradict_hits:
                evidences.append(
                    Evidence(
                        source=source,
                        target_hypothesis_id=h.id,
                        relation="neutral",
                        strength=0.0,
                        description="观测与假设模式无匹配",
                        step=step,
                    )
                )

        return self._apply_severity_weighting(hypotheses, observation, evidences)

    @staticmethod
    def _fallback_patterns(name: str) -> tuple[list[str], list[str]]:
        """按假设名称返回内置关键词兜底。"""
        for key, (support, contradict) in _FALLBACK_KEYWORDS.items():
            if key in name or name in key:
                return support, contradict
        return [], []

    @staticmethod
    def _severity_multiplier_for(observation: str, hypothesis_name: str) -> float:
        """按观测中"归属于某假设"的日志行的最高严重级，返回支持证据强度乘子。

        归属判定用 _ATTR_KEYWORDS(比判定关键词更宽)。只有该假设有带严重级标注
        [ERROR]/[WARN]/[INFO] 的归属行时才加权，否则不改变原强度：
          - ERROR 主治 → 乘子 1.0(保留)
          - WARN       → 0.9
          - INFO 干扰  → 0.45(被系统性压制)
        从代码层实现「ERROR 主治 > INFO 干扰」，不依赖 LLM 是否自觉遵守 prompt。

        2026-12-12: 真实 CLS/夹具返回是 JSON（`"level": "INFO"`），不是
        `[INFO]` 文本标签；且一批日志压在一行里，按行取"最高级别"会让一条
        ERROR 主治把同批 INFO 干扰也抬到 1.0（606 网络场景因此被 worker pool
        等 INFO 干扰翻成基础设施）。这里先按结构化日志逐条归属，再退回行级标签。
        """
        attrs = _ATTR_KEYWORDS.get(hypothesis_name, [])
        if not attrs:
            return 1.0
        if not isinstance(observation, str):
            observation = str(observation)

        entry_weights = [
            _SEVERITY_WEIGHT[level]
            for level, message in _iter_log_entries(observation)
            if any(kw in message.lower() for kw in attrs)
        ]
        if entry_weights:
            return max(entry_weights)

        found = False
        best = 0.0
        for line in observation.split("\n"):
            m = re.search(r"\[(ERROR|WARN|INFO)\]", line, flags=re.IGNORECASE)
            if not m:
                continue
            low = line.lower()
            if any(kw in low for kw in attrs):
                found = True
                best = max(best, _SEVERITY_WEIGHT[m.group(1).upper()])
        return best if found else 1.0

    @classmethod
    def _apply_severity_weighting(
        cls,
        hypotheses: List[Hypothesis],
        observation: str,
        evidences: List[Evidence],
    ) -> List[Evidence]:
        """仅对**支持证据**按其证据行严重级加权。

        矛盾证据不参与(矛盾任何级别都是强负面信号)；无归属/无严重级标注时保持原强度。
        """
        name_by_id = {h.id: h.name for h in hypotheses}
        adjusted: List[Evidence] = []
        for ev in evidences:
            if ev.relation != "support":
                adjusted.append(ev)
                continue
            w = cls._severity_multiplier_for(observation, name_by_id.get(ev.target_hypothesis_id, ""))
            if w < 1.0:
                ev = ev.model_copy(update={"strength": round(min(ev.strength * w, 1.0), 3)})
            adjusted.append(ev)
        return adjusted

    @staticmethod
    def _compute_strength(hits: list[str], patterns: list[str]) -> float:
        """命中越多强度越高，上限 1.0。不受 patterns 总数稀释。"""
        if not patterns:
            return 0.5
        # 前 3 个 hit 分别贡献 0.35, 0.25, 0.20，后续每个 0.10；保底 +0.20
        tiers = [0.35, 0.25, 0.20]
        base = sum(tiers[: len(hits)]) + 0.10 * max(0, len(hits) - 3) + 0.20
        return min(round(base, 2), 1.0)
