"""私有版本内生成的轻量一跳目录（#2081）。只序列化静态字段。"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from collections import defaultdict
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

from .cache import graph_input_rows
from .cache.generation_routing import resolve_index_location
from .cache.helpers import _build_function_entry
from .cached_reexport_binding import _BindingIndex, _load_index, _Reexport
from .call_graph import FunctionRef
from .call_graph_self_dispatch import collect_anonymous
from .class_mro import ClassKey, Hierarchy, load_hierarchy
from .navigation_java import JavaNavigation
from .overload_stubs import drop_overload_stubs
from .synapse_resolver._java_imports import _PACKAGE_MARKER

_FORMAT = 2


def _blocks(conn: sqlite3.Connection) -> Iterator[tuple[str, Any]]:
    from .navigation_graph import _extra_names

    relations: list[tuple[str, str]] = []
    extends: list[tuple[str, str]] = []
    yield "extras", _extra_names(conn, relations, extends)
    yield "relations", relations
    binding = _load_index(conn, extends)
    yield "modules", binding.module_to_file
    yield "exports", [
        (path, name, item.module_path, item.is_relative, item.alias_of)
        for (path, name), item in binding.reexports.items()
    ]
    yield "classes", sorted(binding.classes)
    yield "bases", list(binding.bases.items())
    del binding
    # 通用接收者解析也会查 Python 的 MRO。保留外部基类文本和声明顺序。
    hierarchy = load_hierarchy(conn)
    yield "parents", [
        (
            key.file,
            key.name,
            [
                parent if isinstance(parent, str) else (parent.file, parent.name)
                for parent in parents
            ],
        )
        for key, parents in hierarchy.parents.items()
    ]
    yield "methods", [
        (key.file, key.name, methods) for key, methods in hierarchy.methods.items()
    ]
    del hierarchy
    java = JavaNavigation()
    java.directory(conn)
    yield "types", {path: list(names) for path, names in java.index.classes.items()}
    yield "packages", dict(
        conn.execute(
            "SELECT file_path, module_path FROM ast_imports "
            "WHERE local_name = ? AND language = 'java' ORDER BY id",
            (_PACKAGE_MARKER,),
        )
    )
    files: list[tuple[str, str]] = []
    postings: dict[str, list[tuple[Any, ...]]] = defaultdict(list)
    for path, raw, language in conn.execute(
        graph_input_rows.FUNCTION_ROWS_SQL + " ORDER BY rowid"
    ):
        payload = json.loads(raw)
        if language == "java":
            collect_anonymous(java.anonymous, path, payload)
        entries = drop_overload_stubs(
            _build_function_entry(s, path, language)
            for s in payload.get("symbols", [])
            if s.get("kind") in graph_input_rows._FUNCTION_KINDS
        )
        if entries:
            file_id = len(files)
            files.append((path, language))
            for ordinal, entry in enumerate(entries):
                postings[entry["name"]].append(
                    (
                        file_id,
                        ordinal,
                        entry["line"],
                        entry["end_line"],
                        entry.get("class"),
                    )
                )
    yield "files", files
    yield "anonymous", java.anonymous
    for name, items in postings.items():
        yield "f:" + name, items


def _update(digest: Any, label: str, data: bytes) -> None:
    for part in (label.encode(), data):
        digest.update(len(part).to_bytes(8, "big"))
        digest.update(part)


def prepare(database: Path, generation: str) -> None:
    """只写入即将封存的私有库。中断时旧目录仍受版本号隔离。"""
    from .navigation_graph import MIN_INDEX_BYTES

    if database.stat().st_size < MIN_INDEX_BYTES:
        return
    try:
        _write(database, generation)
    except (sqlite3.Error, ValueError, TypeError, KeyError) as exc:
        logging.getLogger(__name__).warning("跳过可选导航目录 %s", exc)


def _write(database: Path, generation: str) -> None:
    from .navigation_graph import _has_projection

    with (
        closing(sqlite3.connect(database.as_uri() + "?mode=rw", uri=True)) as conn,
        conn,
    ):
        if not _has_projection(conn):
            return
        conn.execute("BEGIN")
        conn.execute("DROP TABLE IF EXISTS navigation_index")
        conn.execute(
            "CREATE TABLE navigation_index(id INTEGER PRIMARY KEY, label TEXT, data BLOB)"
        )
        digest = hashlib.sha256()
        for label, block in _blocks(conn):
            data = json.dumps(block, separators=(",", ":")).encode()
            _update(digest, label, data)
            conn.execute(
                "INSERT INTO navigation_index(label,data) VALUES (?,?)", (label, data)
            )
        conn.execute(
            "INSERT INTO navigation_index VALUES (0,?,?)",
            (generation, json.dumps([_FORMAT, digest.hexdigest()])),
        )


class Directory:
    """函数条目保持为按名分组的字节串，命中的候选按文件和声明序号归并。"""

    def __init__(self, blocks: dict[str, bytes]) -> None:
        def take(key: str) -> Any:
            return json.loads(blocks.pop(key))

        self.files = take("files")
        self.extras = take("extras")
        self.relations = [(a, b) for a, b in take("relations")]
        self.java = JavaNavigation()
        self.java.packages = take("packages")
        for path, names in take("types").items():
            self.java.index.classes[path] = {name: [] for name in names}
        for base, spans in take("anonymous").items():
            self.java.anonymous[base] = [(p, a, b) for p, a, b in spans]
        self.binding = _BindingIndex(
            take("modules"),
            {(p, n): _Reexport(m, r, a) for p, n, m, r, a in take("exports")},
            {(p, n) for p, n in take("classes")},
            {(p, n): [(a, b) for a, b in parents] for (p, n), parents in take("bases")},
        )
        self.hierarchy = Hierarchy(
            parents={
                ClassKey(path, name): [
                    parent if isinstance(parent, str) else ClassKey(*parent)
                    for parent in parents
                ]
                for path, name, parents in take("parents")
            },
            methods={
                ClassKey(path, name): methods for path, name, methods in take("methods")
            },
        )
        self.postings = blocks

    def definitions(self, names: set[str]) -> Iterator[FunctionRef]:
        ordered = sorted(
            (file_id, ordinal, name, line, end, receiver)
            for name in names
            if "f:" + name in self.postings
            for file_id, ordinal, line, end, receiver in json.loads(
                self.postings["f:" + name]
            )
        )
        for file_id, _, name, line, end, receiver in ordered:
            path, language = self.files[file_id]
            yield FunctionRef(path, name, line, language, receiver, end)


def read(root: str, conn: sqlite3.Connection) -> Directory | None:
    """仅使用本连接对应的已发布版本。摘要不符时整个目录作废。"""
    location = resolve_index_location(root)
    if not location.published or location.selector is None:
        return None
    try:
        if Path(conn.execute("PRAGMA database_list").fetchone()[2]) != location.path:
            return None
        header = conn.execute(
            "SELECT label,data FROM navigation_index WHERE id=0"
        ).fetchone()
        if not header or header[0] != location.selector.generation_id:
            return None
        digest = hashlib.sha256()
        blocks = {}
        for label, data in conn.execute(
            "SELECT label,data FROM navigation_index WHERE id<>0 ORDER BY id"
        ):
            _update(digest, label, data)
            blocks[label] = data
        if json.loads(header[1]) != [_FORMAT, digest.hexdigest()]:
            return None
        return Directory(blocks)
    except (sqlite3.Error, ValueError, TypeError, KeyError, AttributeError):
        return None
