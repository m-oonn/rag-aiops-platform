"""部署物自证：源码指纹必须能区分「同一份代码」与「落后一版的部署」。"""
from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from src.probe.fingerprint import fingerprint_tree, source_file_count, source_fingerprint


def _tree(root: Path, files: dict[str, str]) -> Path:
    for relative, text in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def test_same_content_in_two_directories_has_the_same_fingerprint(tmp_path):
    """指纹只依赖文件内容，不依赖目录位置、mtime 或路径分隔符。"""
    first = _tree(tmp_path / "checkout", {"probe/__init__.py": "", "probe/collector.py": "x = 1\n"})
    second = _tree(tmp_path / "runtime" / "app", {"probe/__init__.py": "", "probe/collector.py": "x = 1\n"})

    assert fingerprint_tree(first) == fingerprint_tree(second)


def test_one_changed_byte_changes_the_fingerprint(tmp_path):
    """少一个文件、或改一个字节，指纹都必须变——这正是 11-13 那次部署落后的形状。"""
    base = _tree(tmp_path / "base", {"probe/a.py": "x = 1\n", "probe/b.py": "y = 2\n"})
    edited = _tree(tmp_path / "edited", {"probe/a.py": "x = 2\n", "probe/b.py": "y = 2\n"})
    missing = _tree(tmp_path / "missing", {"probe/a.py": "x = 1\n"})

    assert fingerprint_tree(base)[0] != fingerprint_tree(edited)[0]
    assert fingerprint_tree(base)[0] != fingerprint_tree(missing)[0]
    assert fingerprint_tree(base)[1] == 2
    assert fingerprint_tree(missing)[1] == 1


def test_bytecode_cache_does_not_change_the_fingerprint(tmp_path):
    """__pycache__ 是运行产物，不能算进指纹，否则同一份源码会因跑过而变指纹。"""
    tree = _tree(tmp_path / "probe", {"a.py": "x = 1\n"})
    before = fingerprint_tree(tree)
    (tree / "__pycache__").mkdir()
    (tree / "__pycache__" / "a.cpython-313.pyc").write_bytes(b"\x00\x01")

    assert fingerprint_tree(tree) == before


def test_deployed_copy_matches_the_checkout_after_a_faithful_copy(tmp_path):
    """按 _deploy_runtime 的方式复制 src/probe 后，两边指纹必须相等。"""
    checkout = Path(__file__).resolve().parents[1] / "src" / "probe"
    deployed = tmp_path / "app" / "src" / "probe"
    shutil.copytree(checkout, deployed, ignore=shutil.ignore_patterns("__pycache__"))

    assert fingerprint_tree(deployed) == fingerprint_tree(checkout)


def test_loaded_module_reports_the_same_fingerprint_as_its_tree():
    """进程内加载的那份源码，报出来的指纹要和按目录算出来的一致。"""
    root = Path(__file__).resolve().parents[1] / "src" / "probe"
    expected, count = fingerprint_tree(root)

    assert source_fingerprint() == expected
    assert source_file_count() == count
    assert len(expected) == 64


@pytest.mark.parametrize("name", ["docker_readonly.py", "spring_readonly.py"])
def test_missing_module_is_visible_in_the_fingerprint(tmp_path, name):
    """11-13 部署恰好缺这两个文件；删掉它们必须改变指纹。"""
    checkout = Path(__file__).resolve().parents[1] / "src" / "probe"
    deployed = tmp_path / "probe"
    shutil.copytree(checkout, deployed, ignore=shutil.ignore_patterns("__pycache__"))
    (deployed / "windows" / name).unlink()

    assert fingerprint_tree(deployed) != fingerprint_tree(checkout)
