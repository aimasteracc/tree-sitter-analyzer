"""从固定 Elasticsearch 源码包核对已发布索引的文件和调用关系。"""

from __future__ import annotations

import argparse
import json
import sqlite3
import tarfile
from collections import Counter, defaultdict
from collections.abc import Iterator
from contextlib import closing
from itertools import groupby
from pathlib import Path
from typing import Any

import tree_sitter_java
from tree_sitter import Language, Parser, Query, QueryCursor

from scripts.verify_elasticsearch_dispatch import REVISION as _REVISION
from tree_sitter_analyzer.cache.generation_routing import resolve_index_location

_TARGET = "server/src/main/java/org/elasticsearch/common/Strings.java"


def source_expectations(archive: Path) -> tuple[set[str], list[tuple[str, int]]]:
    """只读官方归档，按本次固定快照的源码写法定位声明和调用。"""
    prefix = f"elasticsearch-{_REVISION}/"
    paths: set[str] = set()
    sites: list[tuple[str, int]] = []
    declarations = []
    with tarfile.open(archive, mode="r|gz") as source:
        if source.pax_headers.get("comment") != _REVISION:
            raise ValueError("Elasticsearch 源码版本不匹配")
        for member in source:
            if not member.isfile() or not member.name.endswith(".java"):
                continue
            path = member.name.removeprefix(prefix)
            if path == member.name or path in paths:
                raise ValueError(f"归档路径异常：{member.name}")
            paths.add(path)
            stream = source.extractfile(member)
            if stream is None:
                raise ValueError(f"无法读取：{path}")
            with stream:
                data = stream.read()
            if b"cleanTruncate(" not in data:
                continue
            for number, line in enumerate(data.splitlines(), 1):
                if b"public static String cleanTruncate(String s, int length)" in line:
                    declarations.append((path, number))
                elif b"cleanTruncate(" in line:
                    sites.append((path, number))
    if len(paths) != 29833 or len(sites) != 22 or declarations != [(_TARGET, 952)]:
        raise ValueError("源码包的 Java 清单、调用点或声明与已审核的快照不一致")
    return paths, sites


def check_index(
    db: sqlite3.Connection,
    result: dict[str, Any],
    generation: str,
    java: set[str],
    sites: list[tuple[str, int]],
    target: str,
) -> dict[str, int]:
    """用独立清单和调用点验证本次发布，遇到失败就中止。"""
    phase = result["phases"]["ast_cache"]
    if not (
        result["success"]
        and result["published"]
        and result["scope_complete"]
        and not result["manifest_certification_failed"]
        and result["certification_errors"] == 0
        and phase["errors"] == phase["backfill_errors"] == 0
        and generation
        and result["generation_id"] == generation
    ):
        raise ValueError("发布、范围、提取或认证异常")
    total = result["total_files"]
    counts = phase["files_indexed"], phase["files_cached"]
    expected = {"full": (total, 0), "incremental": (0, total)}
    if expected.get(result["mode"]) != counts:
        raise ValueError(f"文件复用情况异常：{counts}")
    indexed = db.execute("SELECT file_path FROM ast_index WHERE language='java'")
    paths = {row[0] for row in indexed}
    if paths != java:
        raise ValueError(
            f"Java 路径缺失 {sorted(java - paths)[:5]}，多收 {sorted(paths - java)[:5]}"
        )
    actual = Counter(
        db.execute(
            "SELECT e.file_path, e.callee_line, e.callee_resolved_file, "
            "s.file_path, s.name, s.line FROM edges e "
            "LEFT JOIN ast_symbol_rows s ON s.id=e.callee_symbol_id "
            "WHERE e.kind='calls' AND e.callee_name='cleanTruncate'"
        )
    )
    wanted = Counter(
        (path, line, target, target, "cleanTruncate", 952) for path, line in sites
    )
    if actual != wanted:
        raise ValueError(
            f"调用不匹配，缺少 {list(wanted - actual)[:3]}，多出 {list(actual - wanted)[:3]}"
        )
    calls = db.execute("SELECT COUNT(*) FROM edges WHERE kind='calls'").fetchone()[0]
    return {"java": len(paths), "calls": calls, "checked_calls": len(sites)}


def check_queries(
    db: sqlite3.Connection, nav: dict[str, Any], uql: dict[str, Any]
) -> dict[str, int | str]:
    """多个调用点可以来自同一方法，方法集合一致也保留各查询的完整性。"""
    expected = {
        f"{path}:{line} {name}"
        for path, line, name in db.execute(
            "SELECT file_path, caller_line, caller_name FROM edges "
            "WHERE kind='calls' AND callee_name='cleanTruncate'"
        )
    }
    confirmed = [
        f"{row['file']}:{row['line']} {row['name']}"
        for row in nav["callers"]
        if row["confidence_tier"] == "proven"
    ]
    if not (
        nav["success"]
        and uql["success"]
        and len(confirmed) == len(nav["callers"])
        and sorted(confirmed) == sorted(expected) == sorted(uql["results"]["callers"])
    ):
        raise ValueError("普通查询或 UQL 的调用方与持久化索引不一致")
    return {
        "methods": len(expected),
        "callers_status": nav["completeness"],
        "uql_status": uql["completeness"],
    }


_Lines = dict[tuple[int, str, str], list[int]]


def _by_file(db: sqlite3.Connection) -> Iterator[tuple[str, _Lines]]:
    """按文件流式比较，不把数百万条调用边一次读入内存。"""
    rows = db.execute(
        "SELECT file_path, caller_line, caller_name, callee_name, callee_line "
        "FROM edges WHERE kind='calls' ORDER BY file_path"
    )
    for path, group in groupby(rows, key=lambda row: row[0]):
        lines: _Lines = defaultdict(list)
        for _, declaration, caller, callee, line in group:
            lines[declaration, caller, callee].append(line)
        yield path, lines


def compare_positions(
    before: sqlite3.Connection, after: sqlite3.Connection, root: Path
) -> dict[str, int]:
    """从语法树核对位置变化，不据此推断目标绑定或调用点总数正确。"""
    language = Language(tree_sitter_java.language())
    parser = Parser(language)
    query = Query(language, "(method_invocation name: (identifier) @name)")
    stats = {"changed_files": 0, "moved_groups": 0, "split_rows": 0, "merged_rows": 0}
    root = root.resolve()
    for (path, old), (other, new) in zip(
        _by_file(before), _by_file(after), strict=True
    ):
        if path != other or old.keys() != new.keys():
            raise ValueError(f"调用分组变化，无法解释：{path} / {other}")
        changed = [k for k in old if sorted(old[k]) != sorted(new[k])]
        if not changed:
            continue
        file = (root / path).resolve()
        if file.suffix != ".java" or not file.is_relative_to(root):
            raise ValueError(f"无法解释非项目 Java 文件的位置变化：{path}")
        stats["changed_files"] += 1
        tree = parser.parse(file.read_bytes())
        by_start: dict[tuple[str, int], set[int]] = defaultdict(set)
        for token in QueryCursor(query).captures(tree.root_node).get("name", []):
            if token.parent is None or token.text is None:
                raise ValueError(f"缺少调用表达式：{path}")
            start = token.parent.start_point[0] + 1
            by_start[token.text.decode(), start].add(token.start_point[0] + 1)
        for key in changed:
            expected = {
                line
                for start in old[key]
                for line in by_start.get((key[2], start), {start})
            }
            if sorted(expected) != sorted(new[key]):
                raise ValueError(f"无法解释调用位置变化：{path} {key}")
            delta = len(new[key]) - len(old[key])
            if delta == 0:
                stats["moved_groups"] += 1
            elif delta > 0:
                stats["split_rows"] += delta
            else:
                stats["merged_rows"] -= delta
    return stats


def check_same_line(
    db: sqlite3.Connection, root: Path, paths: set[str]
) -> dict[str, int]:
    """独立读取方法名的字节列，按文件逐组核对，排除构造调用。"""
    language = Language(tree_sitter_java.language())
    parser = Parser(language)
    query = QueryCursor(Query(language, "(method_invocation name: (identifier) @name)"))
    groups = sites = 0
    root = root.resolve()
    for path in sorted(paths):
        file = (root / path).resolve()
        if not file.is_relative_to(root):
            raise ValueError(f"源码路径超出项目：{path}")
        expected: dict[tuple[int, str], list[int]] = defaultdict(list)
        tree = parser.parse(file.read_bytes())
        for token in query.captures(tree.root_node).get("name", []):
            line, column = token.start_point
            expected[line + 1, (token.text or b"").decode()].append(column + 1)
        repeated = {key for key, cols in expected.items() if len(cols) > 1}
        actual: dict[tuple[int, str], list[int]] = defaultdict(list)
        for line, name, col in db.execute(
            "SELECT callee_line, callee_name, json_extract(metadata, '$.callee_column') "
            "FROM edges WHERE file_path=? AND kind='calls' AND language='java' "
            "AND callee_full != 'new ' || callee_name",
            (path,),
        ):
            actual[line, name].append(col if type(col) is int else -1)
        for key in repeated | {k for k, cols in actual.items() if len(cols) > 1}:
            if sorted(actual[key]) != sorted(expected[key]):
                raise ValueError(
                    f"同行调用列不匹配：{path} {key} {actual[key]} / {expected[key]}"
                )
            groups += 1
            sites += len(actual[key])
    return {"repeated_method_groups": groups, "repeated_method_sites": sites}


def main() -> None:
    """在另一次同步切换发布指针前运行，不计入建库耗时。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("root", type=Path)
    parser.add_argument("report", type=Path)
    parser.add_argument("--queries", nargs=2, type=Path, metavar=("CALLERS", "UQL"))
    parser.add_argument("--baseline-root", type=Path, help="与旧版已发布的调用位置对照")
    parser.add_argument(
        "--same-line", action="store_true", help="从 Java 源码核对所有同行同名方法调用"
    )
    args = parser.parse_args()
    result = json.loads(args.report.read_bytes())
    location = resolve_index_location(str(args.root.resolve()))
    if not location.published or not location.selector:
        raise ValueError("未找到已发布索引")
    paths, sites = source_expectations(args.archive)
    with closing(sqlite3.connect(location.path.as_uri() + "?mode=ro", uri=True)) as db:
        summary: dict[str, Any] = check_index(
            db, result, location.selector.generation_id, paths, sites, _TARGET
        )
        if args.same_line:
            summary.update(check_same_line(db, args.root, paths))
        if args.queries:
            nav, uql = (json.loads(path.read_bytes()) for path in args.queries)
            summary.update(check_queries(db, nav, uql))
        if args.baseline_root:
            baseline = resolve_index_location(str(args.baseline_root.resolve()))
            if not baseline.published:
                raise ValueError("未找到已发布的基线索引")
            uri = baseline.path.as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True)) as old:
                summary.update(compare_positions(old, db, args.root))
    print(json.dumps(summary))


if __name__ == "__main__":
    main()
