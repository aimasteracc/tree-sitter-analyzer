"""索引、认证、轮询与图遍历共用的目录剪枝规则。"""

from __future__ import annotations

import os
from collections.abc import Container

_JAVA_PACKAGES = frozenset({"build", "target", "vendor"})


def prune_directory(name: str, relative: str, excluded: Container[str]) -> bool:
    """只对默认构建目录与 Java 包名冲突的情况检查完整的项目相对路径。"""
    if name.startswith("."):
        return True
    if name not in excluded:
        return False
    if name not in _JAVA_PACKAGES:
        return True
    path = "/" + relative.replace(os.sep, "/")
    return "/src/main/java/" not in path and "/src/test/java/" not in path


def prune_child(root: str, path: str, name: str, excluded: Container[str]) -> bool:
    """已有绝对路径的遍历器只为歧义名称计算相对路径。"""
    relative = os.path.relpath(path, root) if name in _JAVA_PACKAGES else ""
    return prune_directory(name, relative, excluded)
