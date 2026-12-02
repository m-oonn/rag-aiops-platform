"""Probe 源码指纹：让部署物能自证与源码一致。

背景：`scripts/windows_probe.py` 过去只把 `src/probe` 拷进受保护的运行时目录，
部署完就再也无法判断「跑在服务里的代码是不是当前仓库的代码」。11-13 那次部署
比仓库落后两个文件（缺 docker_readonly.py / spring_readonly.py，collector.py 少
7 KB），直到 2026-12-02 手工对比文件大小才发现。版本号 `probe_version = "1.0.1"`
是常量，改了代码也不会变，所以它不能充当这个证据。

这里用「文件相对路径 + 文件内容 sha256」排序后整体哈希，得到源码指纹。它只依赖
文件内容，不依赖 mtime 或路径分隔符，因此仓库里算出的值与部署目录里算出的值可以
直接比较。
"""
from __future__ import annotations

import hashlib
from functools import lru_cache
from pathlib import Path


def _probe_files(root: Path) -> list[Path]:
    return sorted(
        path for path in root.rglob("*.py")
        if "__pycache__" not in path.parts
    )


def fingerprint_tree(root: Path) -> tuple[str, int]:
    """返回 (指纹, 参与计算的文件数)。root 是 `src/probe` 这一层。"""
    entries = []
    for path in _probe_files(Path(root)):
        relative = path.relative_to(root).as_posix()
        entries.append(relative + "\0" + hashlib.sha256(path.read_bytes()).hexdigest())
    blob = "\n".join(entries).encode("utf-8")
    return hashlib.sha256(blob).hexdigest(), len(entries)


def _probe_root() -> Path:
    return Path(__file__).resolve().parent


@lru_cache(maxsize=8)
def _cached_fingerprint(root: str) -> tuple[str, int]:
    return fingerprint_tree(Path(root))


def source_fingerprint() -> str:
    """本进程所加载的 probe 源码指纹（同一进程内缓存）。"""
    return _cached_fingerprint(str(_probe_root()))[0]


def source_file_count() -> int:
    return _cached_fingerprint(str(_probe_root()))[1]
