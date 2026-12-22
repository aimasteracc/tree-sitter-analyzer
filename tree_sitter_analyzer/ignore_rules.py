"""Ignore-rule matching shared by the filesystem discovery paths.

Discovery that honors ``.gitignore`` must draw the rules from one place: the
index paths and ``source_lines`` previously disagreed about which directories
are part of a project. A rule file applies to the directory that declares it
and to every directory below, and a later rule with an opinion overrides an
earlier one, which is what makes ``!`` negation work.
"""

from __future__ import annotations

import os
import re
import stat
import threading
import time
from typing import cast

import pathspec

# Rule files honored per directory, in increasing precedence.
IGNORE_RULE_FILES = (".gitignore", ".ignore", ".rgignore")

# Collected rules: each entry pairs the directory that declared a rule file
# (relative to the walk root, "" for the root) with its compiled spec.
IgnoreRules = list[tuple[str, pathspec.GitIgnoreSpec]]


def load_ignore_rules(
    project_root: str,
    rel_dir: str,
    inherited: IgnoreRules,
) -> IgnoreRules:
    """Return ``inherited`` plus the ignore specs declared in ``rel_dir``.

    ``rel_dir`` is relative to ``project_root``; the empty string is the root.
    A symlinked or unreadable rule file is skipped rather than fatal, so
    discovery never fails because of an ignore file.
    """
    rules = list(inherited)
    base = os.path.join(project_root, rel_dir) if rel_dir else project_root
    for name in IGNORE_RULE_FILES:
        path = os.path.join(base, name)
        try:
            if os.path.islink(path) or not os.path.isfile(path):
                continue
            spec = _compiled_spec(path)
        except OSError:
            continue
        rules.append((rel_dir.replace(os.sep, "/"), spec))
    return rules


#: #1737：规则文件内容 -> 编译后的规则。一次刷新要扫描源码树数次，每次都重新编译
#: 同一批规则文件；按内容（而非 stat）复用，任何改写都会换键重编。
_SPEC_CACHE: dict[tuple[str, str], pathspec.GitIgnoreSpec] = {}
_SPEC_LOCK = threading.Lock()
_SPEC_CACHE_LIMIT = 4096


def _compiled_spec(path: str) -> pathspec.GitIgnoreSpec:
    with open(path, encoding="utf-8", errors="replace") as handle:
        text = handle.read()
    return _compile_text(path, text)


def _compile_text(path: str, text: str) -> pathspec.GitIgnoreSpec:
    """候选发现和认证使用相同的解析器，只有规则内容相同时才复用编译结果。"""
    key = (path, text)
    with _SPEC_LOCK:
        cached = _SPEC_CACHE.get(key)
    if cached is not None:
        return cached
    spec = pathspec.GitIgnoreSpec.from_lines(text.splitlines())
    with _SPEC_LOCK:
        if len(_SPEC_CACHE) >= _SPEC_CACHE_LIMIT:
            _SPEC_CACHE.clear()
        _SPEC_CACHE[key] = spec
    return spec


_UNSET = object()
_NAMED_GROUP = re.compile(r"\(\?P<[A-Za-z_][A-Za-z0-9_]*>")


def _any_pattern(spec: pathspec.GitIgnoreSpec) -> re.Pattern[str] | None:
    """规则中任一模式的合并正则：不命中即可断定该规则对路径没有意见。

    命中时仍由 ``check_file`` 按 gitignore 的“最后一条有意见的规则生效”判定，
    合并正则只用来跳过绝大多数与任何模式都不相干的路径（#1737）。命名分组改为
    非捕获分组以便合并；无法合并时返回 ``None``（总是走 ``check_file``）。
    """
    cached = getattr(spec, "_tsa_any_pattern", _UNSET)
    if cached is not _UNSET:
        return cast("re.Pattern[str] | None", cached)
    parts = []
    combined: re.Pattern[str] | None
    try:
        for pattern in spec.patterns:
            regex = getattr(pattern, "regex", None)
            if getattr(pattern, "include", None) is None or regex is None:
                continue
            source = regex.pattern
            if not isinstance(source, str) or regex.flags & ~re.UNICODE:
                raise ValueError("unsupported pattern")
            parts.append("(?:" + _NAMED_GROUP.sub("(?:", source) + ")")
        combined = re.compile("|".join(parts)) if parts else re.compile(r"(?!)")
    except (re.error, ValueError, AttributeError):
        combined = None
    try:
        spec._tsa_any_pattern = combined  # type: ignore[attr-defined]
    except AttributeError:
        pass
    return combined


def is_gitignored(
    rel_path: str,
    rules: IgnoreRules,
    *,
    directory: bool,
) -> bool:
    """Whether ``rules`` exclude ``rel_path``; later specs override earlier ones.

    ``rel_path`` is relative to the same root the rules were collected from.
    ``directory`` appends the trailing slash gitignore patterns use to anchor a
    rule to directories.
    """
    ignored = False
    posix = rel_path.replace(os.sep, "/")
    for base, spec in rules:
        if base:
            prefix = base + "/"
            if not posix.startswith(prefix):
                continue
            target = posix[len(prefix) :]
        else:
            target = posix
        if not target:
            continue
        candidate = target + ("/" if directory else "")
        quick = _any_pattern(spec)
        if quick is not None and quick.search(candidate) is None:
            continue  # 没有任何模式命中：本规则对该路径没有意见
        result = spec.check_file(candidate)
        if result.include is not None:
            ignored = bool(result.include)
    return ignored


class SnapshotIgnoreRules:
    """仅在一遍认证中继承规则。第二遍重新读取，让范围变化使认证失效。"""

    def __init__(self, root: str, deadline: float, byte_budget: int) -> None:
        self.root = root
        self.deadline = deadline
        self.remaining = byte_budget
        self._lock = threading.Lock()
        self._directories: dict[str, IgnoreRules] = {}
        self._files: list[tuple[str, os.stat_result]] = []

    def revalidate(self) -> bool:
        """扫描结束后复核已读取的规则，原地写入不会改变目录时间。"""
        for path, before in self._files:
            if time.monotonic() > self.deadline:
                raise TimeoutError
            after = os.stat(path, follow_symlinks=False)
            if (
                before.st_dev != after.st_dev
                or before.st_ino != after.st_ino
                or before.st_mode != after.st_mode
                or before.st_size != after.st_size
                or before.st_mtime_ns != after.st_mtime_ns
                or before.st_ctime_ns != after.st_ctime_ns
                or getattr(after, "st_file_attributes", 0) & 0x400
            ):
                return False
        return True

    def for_directory(
        self, relative: str, *, has_rules: bool = True
    ) -> IgnoreRules | None:
        """按祖先顺序加载规则；显式子树也要应用上级规则。None 表示整棵子树被忽略。"""
        target = relative
        pending = []
        while relative not in self._directories:
            pending.append(relative)
            if not relative:
                break
            relative = relative.rpartition("/")[0]
        rules = self._directories.get(relative, [])
        for prefix in reversed(pending):
            if is_gitignored(prefix, rules, directory=True):
                return None
            # 已枚举完的目录可以排除不存在的规则文件，未枚举的祖先仍需检查。
            if prefix != target or has_rules:
                rules = self._load(prefix, rules)
            self._directories[prefix] = rules
        return rules

    def _load(self, prefix: str, inherited: IgnoreRules) -> IgnoreRules:
        from .source_oracle import SourceOracleError, safe_index_source_path

        rules = inherited
        for name in IGNORE_RULE_FILES:
            relative = f"{prefix}/{name}" if prefix else name
            path = os.path.join(self.root, relative)
            try:
                info = os.stat(path, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if (
                not stat.S_ISREG(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & 0x400
            ):
                continue
            # 路径检查只用于跳过不存在的规则。实际读取重新固定祖先和文件，拒绝链接替换。
            with self._lock:
                self.remaining -= info.st_size
                if self.remaining < 0:
                    raise OverflowError
                self._files.append((path, info))
            try:
                captured = safe_index_source_path(
                    self.root, relative, deadline=self.deadline, limit=info.st_size
                )
            except SourceOracleError as exc:
                if str(exc) == "DIFF_SNAPSHOT_TIMEOUT":
                    raise TimeoutError from exc
                raise OSError("ignore rule unavailable") from exc
            if captured.kind != "file" or captured.data is None:
                raise OSError("ignore rule changed during capture")
            text = captured.data.decode("utf-8", errors="replace")
            try:
                spec = _compile_text(path, text)
            except ValueError as exc:
                raise OSError("invalid ignore rule") from exc
            rules = [*rules, (prefix, spec)]
        return rules
