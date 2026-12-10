"""上传相关的共用安全策略：大小上限与文件名消毒。

原先三处各写一份（`knowledge_base.py` 拒绝式、`loadfile.py` 清洗式、
`storage.py` 内联），同一份安全逻辑有副本就迟早会漂移。这里只保留两种
**语义不同**的策略，实现共用：

- `assert_safe_filename`：严格拒绝，命中路径穿越直接 400（知识库上传走这条，
  因为接口约定是"非法文件名报错"，不是静默改名）。
- `sanitize_filename`：清洗改写，尽量保留可用名字（legacy 上传与对象存储走这条）。

大小上限只保留一个常量，两个上传入口共用。
"""

import os
import re
from pathlib import Path

from fastapi import HTTPException

# 所有上传入口的唯一上限。改这里即全站生效。
MAX_UPLOAD_SIZE = 50 * 1024 * 1024  # 50 MB

# 跨平台都不该出现在文件名里的字符（Windows 保留字符 + 分隔符 + 通配符）。
_UNSAFE_CHARS = re.compile(r'[\\/*?:"<>|\x00-\x1f]')
_TRAVERSAL = re.compile(r"\.\.")


def sanitize_filename(filename: str) -> str:
    """清洗文件名：去掉路径穿越与危险字符，返回可用名字。

    不抛异常——调用方（对象存储 key、legacy 落盘）只需要一个安全的名字。
    """
    if not filename:
        return "unnamed"
    # 先去掉 ..，再统一分隔符，避免 a/../b 这类组合绕过。
    safe = _TRAVERSAL.sub("", filename).replace("\\", "_").replace("/", "_")
    safe = _UNSAFE_CHARS.sub("", safe).strip()
    # 上限 255 字节量级，保留扩展名。
    if len(safe) > 255:
        name, ext = os.path.splitext(safe)
        safe = name[: 255 - len(ext)] + ext
    return safe or "unnamed"


def assert_safe_filename(filename: str) -> str:
    """严格校验文件名：空名、路径分隔符、`..` 一律拒绝（400）。

    用于上传接口的对外契约：非法输入应当报错，而不是被悄悄改名后接受。
    """
    if not filename:
        raise HTTPException(status_code=400, detail="Filename cannot be empty")

    if ".." in filename or "/" in filename or "\\" in filename:
        raise HTTPException(
            status_code=400, detail="Invalid filename: path traversal detected"
        )

    base_name = Path(filename).name
    if not base_name or base_name in (".", ".."):
        raise HTTPException(status_code=400, detail="Invalid filename")

    return _UNSAFE_CHARS.sub("", base_name)
