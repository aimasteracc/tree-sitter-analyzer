"""#2221 一次性诊断（只在 perf/elasticsearch-2218-diag 分支上）：在建好的 ES 索引上追踪
两处 createShard 调用点的类型解析，打印每一步的结果与同名类的位置。不改索引。"""

import sys

import tree_sitter_analyzer.synapse_resolver._java_scope as sc
from tree_sitter_analyzer.ast_cache import ASTCache
from tree_sitter_analyzer.synapse_resolver import build_resolver_context
from tree_sitter_analyzer.synapse_resolver._java_typed import java_type_index

root = sys.argv[1]
cache = ASTCache(root)
ctx = build_resolver_context(cache)
jctx = ctx.lang_context("java")
index = java_type_index(ctx)
print("java files with spans:", len(index.class_spans))

trace: list[str] = []
seen_none: set[str] = set()


def _name(file_path, i):
    table = sc.scope_table(index, file_path)
    return table.spans[i].name if table is not None and i is not None else str(i)


orig_lookup = sc._lookup


def lookup(name, file_path, chain, jctx_, index_, depth):
    result = orig_lookup(name, file_path, chain, jctx_, index_, depth)
    shown = (result[0], _name(result[0], result[1])) if result else None
    trace.append(f"{'  ' * depth}lookup {name!r} @{file_path} chain={[_name(file_path, i) for i in chain]} d={depth} -> {shown}")
    if result is None:
        seen_none.add(name.split("<", 1)[0].strip().rpartition(".")[2])
    return result


sc._lookup = lookup
orig_sd = sc._supertypes_declare


def sd(file_path, start, outer, jctx_, index_, declares, depth):
    result = orig_sd(file_path, start, outer, jctx_, index_, declares, depth)
    trace.append(f"{'  ' * depth}supertypes_declare {_name(file_path, start)} @{file_path} d={depth} -> {result}")
    return result


sc._supertypes_declare = sd

SITES = [
    ("server/src/main/java/org/elasticsearch/indices/IndicesService.java", 991, "IndexService"),
    ("test/framework/src/main/java/org/elasticsearch/indices/cluster/AbstractIndicesClusterStateServiceTestCase.java", 276, "MockIndexService"),
]
for file_path, line, type_name in SITES:
    trace.clear()
    table = sc.scope_table(index, file_path)
    chain = table.enclosing(line) if table is not None else None
    print(f"== {file_path}:{line} type={type_name} table={'yes' if table else 'no'} "
          f"enclosing={[_name(file_path, i) for i in chain] if chain is not None else None}")
    hint = {"source": "local", "type": type_name}
    result = sc.resolve_hint_type(hint, "indexService.createShard", file_path, line, jctx, index)
    print("\n".join(trace))
    print("RESULT", result)

names = sc._span_names(index)
print("== unresolved names and where a class of that name is declared")
for name in sorted(seen_none):
    where = [(f, s.start) for f, spans in index.class_spans.items() for s in spans if s.name == name]
    print(name, "in_span_names=", name in names, "declared_at=", where[:10], "count=", len(where))
