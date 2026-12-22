"""把 TSA 自己的目录写进 git 实际读取的 info/exclude。"""

from __future__ import annotations

import os
from pathlib import Path

_TOOL_DIR_EXCLUDES = (".tsa/", ".ast-cache/", ".tree-sitter-cache/")


def _git_dir_from_pointer(root: Path, entry: Path) -> Path | None:
    """解析工作树 .git 文件，并在有 commondir 时回到公共 git 目录。"""
    try:
        payload = entry.read_bytes()
    except OSError:
        return None
    git_dir: Path | None = None
    for line in payload.splitlines():
        if not line.startswith(b"gitdir:"):
            continue
        raw = os.fsdecode(line[len(b"gitdir:") :].strip())
        if not raw:
            return None
        candidate = Path(raw)
        git_dir = candidate if candidate.is_absolute() else root / candidate
        break
    if git_dir is None or not (git_dir / "commondir").is_file():
        return git_dir
    try:
        relative = os.fsdecode((git_dir / "commondir").read_bytes()).strip()
    except OSError:
        return git_dir
    if not relative:
        return git_dir
    common = Path(relative)
    base = common if common.is_absolute() else git_dir / common
    return Path(os.path.normpath(base))


def _resolved_git_dir(project_root: str) -> Path | None:
    """普通仓库返回 .git；链接工作树返回公共 git 目录。"""
    root = Path(project_root)
    entry = root / ".git"
    if entry.is_dir():
        return entry
    if entry.is_file():
        return _git_dir_from_pointer(root, entry)
    return None


def _exclude_tool_dirs(project_root: str) -> None:
    """把工具目录追加进 exclude，并保留文件里已有的非 UTF-8 字节。"""
    git_dir = _resolved_git_dir(project_root)
    if git_dir is None:
        return
    exclude = git_dir / "info" / "exclude"
    try:
        exclude.parent.mkdir(parents=True, exist_ok=True)
        existing = exclude.read_bytes() if exclude.exists() else b""
        present = set(existing.splitlines())
        missing = [
            item.encode("ascii")
            for item in _TOOL_DIR_EXCLUDES
            if item.encode("ascii") not in present
        ]
        if not missing:
            return
        prefix = b"" if not existing or existing.endswith(b"\n") else b"\n"
        exclude.write_bytes(existing + prefix + b"\n".join(missing) + b"\n")
    except OSError:
        return


def keep_tool_dirs_out_of_git_status(project_root: str) -> None:
    """缓存目录创建后的统一入口（#1993）：写不进 git 配置时静默保持原样。"""
    try:
        _exclude_tool_dirs(project_root)
    except Exception:  # nosec B110 - git 配置不可写不影响索引
        return
