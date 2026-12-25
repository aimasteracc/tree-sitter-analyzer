"""私有版本内生成的轻量一跳目录（#2081）。只序列化静态字段。"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import zlib
from collections import defaultdict
from collections.abc import Iterator
from itertools import groupby
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from . import navigation_call_inputs
from .cache import graph_input_rows
from .cache.generation_routing import resolve_index_location
from .cache.helpers import _build_function_entry
from .cached_reexport_binding import _BindingIndex, _load_index, _Reexport
from .call_graph import FunctionRef
from .call_graph_self_dispatch import SubclassIndex, collect_anonymous
from .class_mro import ClassKey, Hierarchy, load_hierarchy
from .navigation_java import JavaNavigation
from .navigation_java_inputs import JavaInputs
from .overload_stubs import drop_overload_stubs
from .synapse_resolver._java_imports import _PACKAGE_MARKER

_FORMAT = 4
_CHUNK_BYTES = 512 * 1024


def _group(name: str) -> str:
    # 固定分组免去冷读时逐行处理十几万个名称。组内仍按完整名称查找。
    return "g:" + str(zlib.crc32(name.encode()) % 4096)


def _blocks(conn: sqlite3.Connection) -> Iterator[tuple[str, Any]]:
    from .navigation_graph import _extra_names

    relations: list[tuple[str, str]] = []
    extends: list[tuple[str, str]] = []
    yield "extras", _extra_names(conn, relations, extends)
    subclasses = SubclassIndex(SimpleNamespace(get_conn=lambda: conn))
    subclasses.relations = relations
    yield "children", {k: sorted(v) for k, v in subclasses.build_children().items()}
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
    inputs = JavaInputs(conn)
    for path, raw, language in conn.execute(
        graph_input_rows.FUNCTION_ROWS_SQL + " ORDER BY rowid"
    ):
        payload = json.loads(raw)
        if language == "java":
            collect_anonymous(java.anonymous, path, payload)
            inputs.add(path, payload.get("symbols", []))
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
    groups: dict[str, dict[str, Any]] = defaultdict(dict)
    for name, items in postings.items():
        groups[_group(name)][name] = items
    yield from groups.items()
    del postings, groups
    manifest = inputs.finish()
    yield "java_inputs", manifest
    yield "call_inputs", navigation_call_inputs.build(conn, manifest)


def _update(digest: Any, label: str, data: bytes) -> None:
    for part in (label.encode(), data):
        digest.update(len(part).to_bytes(8, "big"))
        digest.update(part)


def prepare_private(root: str, conn: sqlite3.Connection) -> None:
    """完整索引与独立增量同步仅在已绑定的私有版本中生成目录，随后由主索引一并认证。"""
    from .navigation_graph import MIN_INDEX_BYTES

    location = resolve_index_location(root)
    if location.published or location.verify is None:
        return
    location.verify()
    if Path(conn.execute("PRAGMA database_list").fetchone()[2]) != location.path:
        return
    # 包括未合并的 WAL 页。
    pages = conn.execute("PRAGMA page_count").fetchone()[0]
    size = conn.execute("PRAGMA page_size").fetchone()[0]
    if pages * size < MIN_INDEX_BYTES:
        return
    prepare(conn, location.path.parent.name)


def _insert_chunks(conn: sqlite3.Connection, values: list[int | str | bytes]) -> None:
    """按序号对照本轮重算值。相同切片不写入，也不触发认证变更记录。"""
    placeholders = ",".join(["(?,?,?)"] * (len(values) // 3))
    conn.execute(
        "INSERT INTO navigation_index(id,label,data) VALUES "  # nosec B608
        + placeholders
        + " ON CONFLICT(id) DO UPDATE SET label=excluded.label, data=excluded.data "
        "WHERE label IS NOT excluded.label OR data IS NOT excluded.data",
        values,
    )


def prepare(conn: sqlite3.Connection, generation: str) -> None:
    """中断时仅回滚可选目录，旧目录仍受版本号隔离。"""
    from .navigation_graph import _has_projection

    if not _has_projection(conn):
        return
    conn.execute("SAVEPOINT tsa_navigation")
    try:
        # 一跳查询还要查找改名导入的调用。只索引有来源的别名和 ES 模块，
        # 避免 Java 项目为稀疏的跨语言证据反复扫描所有导入。
        conn.execute(
            "CREATE INDEX IF NOT EXISTS tsa_nav_alias ON ast_imports(is_star,alias_of,local_name) "
            "WHERE is_star=0 AND alias_of <> ''"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS tsa_nav_es ON ast_imports(language,local_name,file_path) "
            "WHERE language IN ('javascript','jsx','typescript','tsx')"
        )
        # 零调用方答复需要限时复核全部文件，读取戳记时避免遍历带大段 AST 的数据页。
        conn.execute(
            "CREATE INDEX IF NOT EXISTS tsa_nav_stamps "
            "ON ast_index(file_path,mtime_ns,file_size,content_hash)"
        )
        # 保留父代目录表和变更跟踪触发器，重算结果和本轮代号一起认证。
        conn.execute(
            "CREATE TABLE IF NOT EXISTS navigation_index("
            "id INTEGER PRIMARY KEY, label TEXT, data BLOB)"
        )
        chunk_id = 0
        digest = hashlib.sha256()
        values: list[int | str | bytes] = []
        batch_bytes = 0
        for label, block in _blocks(conn):
            data = json.dumps(block, separators=(",", ":")).encode()
            _update(digest, label, data)
            # 全局类型表可能超过认证单元格预算，按字节切分，同名块连续存放。
            for i in range(0, len(data), _CHUNK_BYTES):
                chunk = data[i : i + _CHUNK_BYTES]
                # 每批最多 128 行、两个完整切片的数据量。只拼接占位符。
                if (
                    len(values) == 3 * 128
                    or batch_bytes + len(chunk) > 2 * _CHUNK_BYTES
                ):
                    _insert_chunks(conn, values)
                    values.clear()
                    batch_bytes = 0
                chunk_id += 1
                values.extend((chunk_id, label, chunk))
                batch_bytes += len(chunk)
        if not values:
            # 即使没有符号也应有目录元数据。空生成器不能覆盖父代目录。
            raise ValueError("empty navigation directory")
        _insert_chunks(conn, values)
        # 新目录可能更短。旧表头保留到所有切片都写入成功为止。
        conn.execute("DELETE FROM navigation_index WHERE id<0 OR id>?", (chunk_id,))
        _insert_chunks(conn, [0, generation, json.dumps([_FORMAT, digest.hexdigest()])])
    except (sqlite3.Error, ValueError, TypeError, KeyError) as exc:
        conn.execute("ROLLBACK TO tsa_navigation")
        logging.getLogger(__name__).warning("跳过可选导航目录 %s", exc)
    finally:
        conn.execute("RELEASE tsa_navigation")


class Directory:
    """函数条目保持为按名分组的字节串，命中的候选按文件和声明序号归并。"""

    def __init__(self, blocks: dict[str, bytes]) -> None:
        def take(key: str) -> Any:
            return json.loads(blocks.pop(key))

        self.files = take("files")
        self.extras = take("extras")
        self.children: dict[str, set[str]] | None = None
        self.relations: list[tuple[str, str]] = []
        if "children" in blocks:
            self.children = {k: set(v) for k, v in take("children").items()}
        else:
            self.relations = [(a, b) for a, b in take("relations")]
        self.call_inputs = take("call_inputs") if "call_inputs" in blocks else {}
        self.java = JavaNavigation()
        if "java_inputs" in blocks:
            self.java.inputs = take("java_inputs")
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
        selected = {}
        for key in {_group(name) for name in names}:
            if key in self.postings:
                selected.update(json.loads(self.postings[key]))
        for name in names:
            if "f:" + name in self.postings:
                selected[name] = json.loads(self.postings["f:" + name])
        ordered = sorted(
            (file_id, ordinal, name, line, end, receiver)
            for name in names
            for file_id, ordinal, line, end, receiver in selected.get(name, ())
        )
        for file_id, _, name, line, end, receiver in ordered:
            path, language = self.files[file_id]
            yield FunctionRef(path, name, line, language, receiver, end)


def read(
    root: str, conn: sqlite3.Connection, *, certified_copy: bool = False
) -> Directory | None:
    """仅使用本连接对应的已发布版本。摘要不符时整个目录作废。"""
    location = resolve_index_location(root)
    if not location.published or location.selector is None:
        return None
    try:
        # 认证快照是已核过主库指纹的只读内存副本，没有磁盘路径，仍须匹配代号与摘要。
        if (
            not certified_copy
            and Path(conn.execute("PRAGMA database_list").fetchone()[2])
            != location.path
        ):
            return None
        header = conn.execute(
            "SELECT label,data FROM navigation_index WHERE id=0"
        ).fetchone()
        if not header or header[0] != location.selector.generation_id:
            return None
        digest = hashlib.sha256()
        blocks = {}
        rows = conn.execute(
            "SELECT label,data FROM navigation_index WHERE id<>0 ORDER BY id"
        )
        for label, chunks in groupby(rows, key=lambda row: row[0]):
            data = b"".join(row[1] for row in chunks)
            _update(digest, label, data)
            blocks[label] = data
        # 旧目录仍含完整类型信息，只缺可选的逐文件输入。
        if json.loads(header[1]) not in (
            [3, digest.hexdigest()],
            [_FORMAT, digest.hexdigest()],
        ):
            return None
        return Directory(blocks)
    except (sqlite3.Error, ValueError, TypeError, KeyError, AttributeError):
        return None
