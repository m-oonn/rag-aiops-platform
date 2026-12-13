# -*- coding: utf-8 -*-
"""采集器用例的 mock 隔离工具（2026-12-12 修复"全量跑偶发变红"）。

背景：``test_fault_rules_*`` 的采集器用例用 mock 替换**模块级**函数，并假设
"只有本用例会调用它，且调用次数固定"。但 ``unittest.mock`` 的 patch 是**进程级**
的：同一进程里任何残留的后台线程（诊断/巡检里 ``asyncio.to_thread`` 起的采集线程
在任务取消后仍会跑完当前一轮）都会调到同一个 mock，于是
  - 一次性迭代器被抢先消费：用例在第二个采样点抛 ``StopIteration``；
  - URL 白名单遇到别的采集目标：抛 ``AssertionError`` 并混进 ``notes``。
实测复现：后台线程先调一次 ``_exec_sql``，``collect_mysql`` 的第二个 ``_scalars``
立刻抛 ``StopIteration``，与全量跑偶发失败的调用栈完全一致。

这两个工具让桩只在**创建它的线程**里生效：其它线程拿到中性值且不消耗预设序列，
用例本身因此与执行顺序、并发线程无关；同线程多调一次仍会明确报错，不会被掩盖。
"""

from __future__ import annotations

import threading
from typing import Any, Callable, Sequence


def per_thread_sequence(items: Sequence[Any]) -> Callable[..., Any]:
    """按线程隔离的序列桩：只有创建它的线程按顺序消费 ``items``。

    Args:
        items: 预设返回值序列（按调用顺序）。

    Returns:
        可直接用作 ``side_effect`` 的桩。其它线程每次都返回最后一项（中性值），
        不会抢占本用例的样本；本线程取完后再次调用会抛 ``AssertionError``，
        把"采集器多调了一次"暴露成明确的失败而不是含糊的 ``StopIteration``。
    """
    owner = threading.get_ident()
    position = {"n": 0}
    lock = threading.Lock()
    last = items[-1]

    def take(*_args: Any, **_kwargs: Any) -> Any:
        if threading.get_ident() != owner:
            return last
        with lock:
            index = position["n"]
            position["n"] = index + 1
        if index >= len(items):
            raise AssertionError(
                f"采集器在本用例线程里被调用了 {index + 1} 次，超过预设的 {len(items)} 次"
            )
        return items[index]

    return take


def on_owner_thread(stub: Callable[..., Any],
                    neutral: Callable[..., Any] | None = None) -> Callable[..., Any]:
    """只在创建它的线程执行 ``stub``，其它线程返回中性值。

    用于"URL 白名单"型桩（``fake_get``/``respond``）：后台线程请求别的地址时
    不应触发本用例的断言，否则失败信息会指向与用例无关的采集目标。

    Args:
        stub: 真正的桩（内部可自由断言）。
        neutral: 其它线程的返回值，默认空 dict。
    """
    owner = threading.get_ident()
    fallback = neutral or (lambda *_args, **_kwargs: {})

    def wrapper(*args: Any, **kwargs: Any) -> Any:
        if threading.get_ident() != owner:
            return fallback(*args, **kwargs)
        return stub(*args, **kwargs)

    return wrapper
