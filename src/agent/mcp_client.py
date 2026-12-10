"""MCP 客户端统一封装（全局单例 + per-config 缓存）。

提供两层 API：
  - 固定配置层（AIOps 用）：get_mcp_client() / load_mcp_tools_safe()
    全局单例，读 settings.MCP_SERVERS。整个应用只建一次。
  - 动态配置层（用户 Agent 用）：get_mcp_client_for_config() / load_tools_for_config()
    按 tools_config 字典缓存 MultiServerMCPClient，不同配置不共享连接。

设计原则：
  - 超时、错误处理、失败后重置逻辑只在此文件，不散落到各消费方。
  - 加载失败返回 (空列表, 错误信息) 而非抛异常，上游自行决定是否降级。
"""

import asyncio
import inspect
import json
import logging
import hashlib
from functools import partial
import httpx
from typing import Any, Optional

from langchain_core.tools import BaseTool
from langchain_mcp_adapters.client import MultiServerMCPClient

from src.settings import settings

logger = logging.getLogger("mcp_client")

# ── 全局单例（固定配置，AIOps 用） ──────────────────────────────
_mcp_client: Optional[MultiServerMCPClient] = None

# ── per-config 缓存（动态配置，用户 Agent 用） ────────────────────
_config_clients: dict[str, MultiServerMCPClient] = {}

# ── 默认超时（秒） ─────────────────────────────────────────────
_DEFAULT_MCP_LOAD_TIMEOUT = 10.0


async def _with_timeout(coro, timeout: float, description: str):
    """包装协程，增加超时保护。超时时抛出可读异常。"""
    try:
        return await asyncio.wait_for(coro, timeout=timeout)
    except asyncio.TimeoutError as e:
        raise asyncio.TimeoutError(f"{description} 超时({timeout}s)") from e


def _tools_config_key(tools_config: dict) -> str:
    """把 tools_config 转成可哈希的字符串 key，用于 client 缓存。"""
    return hashlib.sha256(json.dumps(tools_config, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _http_client(*, verify: bool, headers=None, timeout=None, auth=None):
    return httpx.AsyncClient(verify=verify, headers=headers,
                             timeout=timeout or httpx.Timeout(30, read=300),
                             auth=auth, follow_redirects=True)


def _client_connections(config: dict) -> dict:
    connections = {}
    for name, original in config.items():
        connection = dict(original)
        if 'tls_verify' in connection:
            verify = connection.pop('tls_verify')
            if not isinstance(verify, bool):
                raise ValueError('tls_verify must be a boolean')
            connection['httpx_client_factory'] = partial(_http_client, verify=verify)
        connections[name] = connection
    return connections


# ═══════════════════════════════════════════════════════════════
# 固定配置层——全局单例（AIOps 消费）
# ═══════════════════════════════════════════════════════════════


def get_mcp_client() -> MultiServerMCPClient:
    """获取全局唯一的 MCP 客户端（单例）。读 settings.MCP_SERVERS。"""
    global _mcp_client
    if _mcp_client is None:
        logger.info("创建新的 MultiServerMCPClient 连接 MCP 服务: %s", list(settings.MCP_SERVERS))
        _mcp_client = MultiServerMCPClient(_client_connections(settings.MCP_SERVERS))
    return _mcp_client


async def load_mcp_tools_safe() -> tuple[list[BaseTool], Optional[str]]:
    """加载全局单例 MCP 工具；失败时返回 (空列表, 错误信息)，不抛异常。

    容错策略（2026-10-09 加固）：
      1) 先整体加载（一次连所有服务，最快）；
      2) 若整体失败（例如某台服务未启动 → TaskGroup 抛错），**降级为逐服务加载**，
         能连上几个就返回几个，并在 error 里说明哪些服务不可用。
    背景：知识库服务(8105)是可选的，它没起来时不应把指标/日志工具一起拖下水
    （旧行为：任一服务不可达 → 全部工具加载失败 → 诊断链路整体降级）。

    Returns:
        (tools, error): 全部成功时 error 为 None；部分/全部失败时 error 为可读信息。
    """
    try:
        client = get_mcp_client()
        tools = await _with_timeout(
            client.get_tools(),
            timeout=_DEFAULT_MCP_LOAD_TIMEOUT,
            description="加载 MCP 工具",
        )
        logger.info("成功加载 %d 个 MCP 工具", len(tools))
        return tools, None
    except Exception as e:
        logger.warning("整体加载 MCP 工具失败，降级为逐服务加载: %s", f"{type(e).__name__}: {e}")

    # —— 降级：逐个服务独立加载 ——
    collected: list[BaseTool] = []
    failed_servers: list[str] = []
    for name, cfg in settings.MCP_SERVERS.items():
        sub_client = None
        try:
            sub_client = MultiServerMCPClient(_client_connections({name: cfg}))
            sub_tools = await _with_timeout(
                sub_client.get_tools(),
                timeout=_DEFAULT_MCP_LOAD_TIMEOUT,
                description=f"加载 {name} 工具",
            )
            collected.extend(sub_tools)
            logger.info("[逐服务] %s: %d 个工具", name, len(sub_tools))
        except Exception as se:
            failed_servers.append(name)
            logger.warning("[逐服务] %s 不可用: %s", name, f"{type(se).__name__}: {se}")
        finally:
            # 逐个建的子 client 不进缓存，判完即弃，别让引用悬着。
            if sub_client is not None:
                _close_client(sub_client, f"degrade({name})")

    reset_mcp_client()  # 让下次重试重新整体建连
    if collected:
        err = f"部分服务不可用: {', '.join(failed_servers)}" if failed_servers else None
        logger.info("逐服务加载成功: %d 个工具（缺失: %s）", len(collected), failed_servers or "无")
        return collected, err
    error_msg = f"全部 MCP 服务不可用: {', '.join(failed_servers) or '无配置'}"
    logger.warning("加载 MCP 工具失败(已降级): %s", error_msg)
    return [], error_msg


def reset_mcp_client() -> None:
    """重置全局单例，下次 get_mcp_client() 会重新创建连接。"""
    global _mcp_client
    _mcp_client = None
    logger.info("全局 MCP 客户端单例已重置，下次调用将重新建连")


# ═══════════════════════════════════════════════════════════════
# 动态配置层——per-config 缓存（用户 Agent 消费）
# ═══════════════════════════════════════════════════════════════


def get_mcp_client_for_config(tools_config: dict) -> MultiServerMCPClient:
    """获取指定 tools_config 对应的 MCP 客户端（有缓存则复用）。

    同一份 tools_config（JSON 序列化相同）共享同一个 MultiServerMCPClient，
    避免重复建连。不同配置各拥有独立连接。
    """
    if not tools_config:
        raise ValueError("tools_config 为空，无法创建 MCP 客户端")
    cache_key = _tools_config_key(tools_config)
    client = _config_clients.get(cache_key)
    if client is None:
        logger.info("创建 per-config MultiServerMCPClient: %s", list(tools_config))
        client = MultiServerMCPClient(_client_connections(tools_config))
        _config_clients[cache_key] = client
    return client


def close_client_for_config(tools_config: dict) -> None:
    """关闭指定 tools_config 对应的 MCP client（若存在）并清除缓存。"""
    cache_key = _tools_config_key(tools_config)
    client = _config_clients.pop(cache_key, None)
    if client is not None:
        _close_client(client, f"tools_config({cache_key[:40]})")


async def load_tools_for_config(
    tools_config: dict,
    timeout: float = _DEFAULT_MCP_LOAD_TIMEOUT,
) -> tuple[list[BaseTool], Optional[str]]:
    """按 tools_config 加载 MCP 工具。

    与 load_mcp_tools_safe() 行为一致，区别在于使用 per-config 客户端。
    返回 (tools, error)，不抛异常。
    """
    if not tools_config:
        return [], None
    cache_key = _tools_config_key(tools_config)
    try:
        client = get_mcp_client_for_config(tools_config)
        tools = await _with_timeout(
            client.get_tools(),
            timeout=timeout,
            description=f"加载 per-config MCP 工具",
        )
        logger.info("per-config 加载 %d 个 MCP 工具 (key=%s)", len(tools), cache_key[:40])
        return tools, None
    except Exception as e:
        error_msg = f"{type(e).__name__}: {e}"
        logger.warning("per-config 加载 MCP 工具失败(key=%s): %s", cache_key[:40], error_msg)
        # 加载失败时清掉缓存，下次重试会重新建连
        stale = _config_clients.pop(cache_key, None)
        if stale is not None:
            _close_client(stale, f"failed({cache_key[:40]})")
        return [], error_msg


# ═══════════════════════════════════════════════════════════════
# 公共清理
# ═══════════════════════════════════════════════════════════════


def _close_client(client: Any, label: str) -> None:
    """释放一个 MCP client。

    注意：MultiServerMCPClient 本身不持有长连接——每次 get_tools / 工具调用
    都在内部 `create_session()` 里按需建连、退出即拆。因此这里的「关闭」只是
    丢弃缓存引用；仅当上层换成了带 `aclose`/`close` 的实现时才真的调用它。
    """
    close_fn = getattr(client, "aclose", None) or getattr(client, "close", None)
    if close_fn is None:
        logger.debug("MCP client (%s) 无长连接，仅丢弃引用", label)
        return
    try:
        result = close_fn()
    except Exception as e:
        logger.warning("关闭 MCP client (%s) 时出错: %s", label, e)
        return
    if inspect.isawaitable(result):
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # 没有运行中的 loop（例如解释器退出阶段）：关掉协程避免警告。
            result.close()
            logger.debug("MCP client (%s) 在无事件循环环境跳过异步关闭", label)
            return
        try:
            loop.create_task(result)
        except Exception as e:
            logger.warning("调度 MCP client (%s) 关闭任务失败: %s", label, e)
            return
    logger.debug("已释放 MCP client (%s)", label)


def close_mcp_client() -> None:
    """关闭并清空全局单例 MCP 客户端。"""
    global _mcp_client
    if _mcp_client is not None:
        _close_client(_mcp_client, "全局单例")
        _mcp_client = None


def close_all_clients() -> None:
    """关闭所有 MCP 客户端（全局单例 + per-config 缓存）。应用退出时调用。"""
    close_mcp_client()
    for cache_key in list(_config_clients.keys()):
        client = _config_clients.pop(cache_key, None)
        if client is not None:
            _close_client(client, f"config({cache_key[:40]})")
    logger.info("所有 MCP 客户端已关闭")