#!/usr/bin/env python3
"""
Class Hierarchy — Cache-backed type inheritance analysis.

Builds a directed graph of class inheritance relationships from the
pre-indexed AST cache. Enables:

- subclasses_of(ClassName): find all descendants (transitive)
- superclasses_of(ClassName): find the full inheritance chain above
- hierarchy_tree(ClassName): full subtree rooted at a class
- hierarchy_impact(ClassName): risk analysis for modifying a base class

CodeGraph parity: equivalent to CodeGraph's type-hierarchy feature.
"""

from __future__ import annotations

import json
import logging
from collections import defaultdict, deque
from dataclasses import dataclass, field
from graphlib import CycleError, TopologicalSorter
from typing import Any

logger = logging.getLogger(__name__)


@dataclass
class ClassInfo:
    name: str
    file: str
    line: int
    end_line: int
    language: str
    parents: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "name": self.name,
            "file": self.file,
            "line": self.line,
            "end_line": self.end_line,
            "language": self.language,
        }
        if self.parents:
            d["parents"] = self.parents
        return d


@dataclass
class HierarchyImpact:
    target_class: str
    direct_subclass_count: int
    total_subclass_count: int
    affected_files: list[str]
    risk_level: str
    risk_score: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "target_class": self.target_class,
            "direct_subclass_count": self.direct_subclass_count,
            "total_subclass_count": self.total_subclass_count,
            "affected_files": self.affected_files,
            "risk_level": self.risk_level,
            "risk_score": self.risk_score,
        }


class ClassHierarchy:
    """Cache-backed class inheritance hierarchy analysis.

    Reads class definitions (with parent class names) from the AST
    cache's ``symbols_json`` column and builds a bidirectional graph
    of inheritance relationships.

    Usage::

        from tree_sitter_analyzer.ast_cache import ASTCache
        from tree_sitter_analyzer.class_hierarchy import ClassHierarchy

        cache = ASTCache("/path/to/project")
        hierarchy = ClassHierarchy(cache)
        hierarchy.build()

        subs = hierarchy.subclasses_of("BaseWidget")
        chain = hierarchy.superclasses_of("MyWidget")
        impact = hierarchy.hierarchy_impact("BaseWidget")
    """

    def __init__(self, cache: Any) -> None:
        self._cache = cache
        self._classes: dict[str, list[ClassInfo]] = defaultdict(list)
        self._children: dict[str, list[str]] = defaultdict(list)
        self._parent_map: dict[str, list[str]] = defaultdict(list)
        # Parent name → {(file, class_name)} confirmed as real children by the
        # edge store.  Keyed per-parent to disambiguate same-name collisions
        # where two same-named children inherit different bases (#659).
        self._confirmed_child_files: dict[str, set[tuple[str, str]]] = defaultdict(set)
        self._built = False

    def build(self) -> None:
        if self._built:
            return
        self._load_from_cache()
        if not self._build_edges_from_edge_store():
            self._build_edges()
        self._built = True

    def _load_from_cache(self) -> None:
        try:
            conn = self._cache.get_conn()
            # #1625：同名类的候选顺序不能依赖行插入顺序（增量运行改由候选快照
            # 驱动后，插入顺序随平台的目录遍历顺序变化），按路径排序保持确定。
            rows = conn.execute(
                "SELECT file_path, symbols_json, language FROM ast_index "
                "ORDER BY file_path"
            ).fetchall()
        except Exception:
            return

        for row in rows:
            file_path = row["file_path"]
            language = row["language"]
            try:
                symbols = json.loads(row["symbols_json"])
            except (json.JSONDecodeError, TypeError):
                continue
            for sym in symbols.get("symbols", []):
                if sym.get("kind") != "class":
                    continue
                name = sym.get("name", "")
                if not name:
                    continue
                parents = sym.get("parents", [])
                info = ClassInfo(
                    name=name,
                    file=file_path,
                    line=sym.get("line", 0),
                    end_line=sym.get("end_line", 0),
                    language=language,
                    parents=parents,
                )
                self._classes[name].append(info)
                if parents:
                    self._parent_map[name] = parents

    def _build_edges(self) -> None:
        for child_name, parent_names in self._parent_map.items():
            for parent_name in parent_names:
                base = parent_name.rsplit(".", 1)[-1]
                if base in self._classes or parent_name in self._classes:
                    self._children[parent_name].append(child_name)
                    if base != parent_name and base not in self._children:
                        pass
                    self._children.setdefault(base, []).append(child_name)

        for key in self._children:
            self._children[key] = sorted(set(self._children[key]))

    def _build_edges_from_edge_store(self) -> bool:
        try:
            from .graph.edge_store import EdgeKind, EdgeStore, parse_node_id
            from .graph.path_ids import decode_node_id

            store = EdgeStore(self._cache.get_conn(), ensure_schema=False)
            rows = store.conn.execute(
                "SELECT * FROM edges WHERE kind IN (?, ?)",
                (EdgeKind.EXTENDS.value, EdgeKind.IMPLEMENTS.value),
            ).fetchall()
        except Exception:
            return False
        if not rows:
            return False

        parent_map: dict[str, list[str]] = defaultdict(list)
        children: dict[str, list[str]] = defaultdict(list)
        # Keyed by PARENT name → {(child_file, child_name)} so subclasses_of
        # can confirm a same-named child belongs to THIS specific base, not
        # just to some base (Codex P2 on #659: Worker(Base) vs Worker(Other)).
        confirmed_child_files: dict[str, set[tuple[str, str]]] = defaultdict(set)
        from .graph.path_ids import decode_node_id

        for row in rows:
            # 节点 id 里的路径以 ``#id`` 存储；先换回路径，``source_ref.file_path``
            # 才能和 ``ast_index.file_path`` 对上（同#659 的同名类消歧依赖它）。
            source_ref = parse_node_id(
                decode_node_id(store.conn, row["source_node_id"])
            )
            child = source_ref.name
            parent = str(row["metadata"] or "")
            try:
                parent_meta = json.loads(row["metadata"] or "{}")
                parent = str(parent_meta.get("parent") or "")
            except (TypeError, json.JSONDecodeError):
                parent = ""
            if not parent:
                parent = parse_node_id(
                    decode_node_id(store.conn, row["target_node_id"])
                ).name
            if not child or not parent:
                continue
            parent_map[child].append(parent)
            base = parent.rsplit(".", 1)[-1]
            children[parent].append(child)
            children[base].append(child)
            # Record (file, child) under BOTH the qualified parent and its bare
            # base, so same-name collisions resolve per-base (#659).
            if source_ref.file_path:
                confirmed_child_files[parent].add((source_ref.file_path, child))
                confirmed_child_files[base].add((source_ref.file_path, child))

        if not parent_map:
            return False
        self._parent_map = defaultdict(
            list,
            {name: sorted(set(parents)) for name, parents in parent_map.items()},
        )
        self._children = defaultdict(
            list,
            {name: sorted(set(child_names)) for name, child_names in children.items()},
        )
        self._confirmed_child_files = confirmed_child_files
        return True

    def has_class(self, class_name: str) -> bool:
        """Whether ``class_name`` is a known, defined class in the project.

        Lets callers distinguish "class does not exist" from "class exists but
        has no subclasses" — both otherwise present as an empty subclass list.
        """
        self.build()
        return class_name in self._classes

    def subclasses_of(
        self,
        class_name: str,
        max_depth: int = 10,
    ) -> list[dict[str, Any]]:
        """Find all classes that inherit from ``class_name`` (transitively).

        Returns list of dicts with name, file, line, depth, and language.
        """
        self.build()
        visited: set[str] = set()
        result: list[dict[str, Any]] = []
        queue: deque[tuple[str, int]] = deque([(class_name, 0)])

        while queue:
            current, depth = queue.popleft()
            if depth >= max_depth:
                continue
            for child_name in self._children.get(current, []):
                if child_name in visited:
                    continue
                visited.add(child_name)
                confirmed_for_current = self._confirmed_child_files.get(current, set())
                for info in self._classes.get(child_name, []):
                    # Guard against same-name collision (#659 + Codex P2): a
                    # same-named class may be parentless, OR inherit a DIFFERENT
                    # base. _classes is keyed by bare name so all land here.
                    # Only emit when this specific ClassInfo is a real child of
                    # ``current``, confirmed by EITHER:
                    #  (a) the edge store recorded (file, name) under this parent
                    #      (authoritative — handles stripped symbols_json), or
                    #  (b) the ClassInfo's own bases include ``current`` by bare
                    #      name (symbols_json source, no edge).
                    info_bases = {p.rsplit(".", 1)[-1] for p in info.parents}
                    if (
                        info.file,
                        child_name,
                    ) in confirmed_for_current or current in info_bases:
                        result.append({"depth": depth + 1, **info.to_dict()})
                queue.append((child_name, depth + 1))

        return result

    def superclasses_of(self, class_name: str) -> list[dict[str, Any]]:
        """Find the inheritance chain above ``class_name``.

        Returns list of dicts with name, file, line, depth, and language.
        """
        self.build()
        visited: set[str] = set()
        result: list[dict[str, Any]] = []
        queue: deque[tuple[str, int]] = deque([(class_name, 0)])

        while queue:
            current, depth = queue.popleft()
            for parent_name in self._parent_map.get(current, []):
                base = parent_name.rsplit(".", 1)[-1]
                candidates = self._classes.get(parent_name, []) or self._classes.get(
                    base, []
                )
                for info in candidates:
                    key = f"{info.name}:{info.file}"
                    if key in visited:
                        continue
                    visited.add(key)
                    result.append({"depth": depth + 1, **info.to_dict()})
                    queue.append((info.name, depth + 1))

        return result

    def hierarchy_tree(self, class_name: str) -> dict[str, Any]:
        """Get the full subtree rooted at ``class_name``.

        Returns a nested dict with the class and all its descendants.
        """
        self.build()
        return self._build_tree(class_name, set(), max_depth=15)

    def _build_tree(
        self, class_name: str, visited: set[str], max_depth: int = 15
    ) -> dict[str, Any]:
        if class_name in visited or max_depth <= 0:
            return {"name": class_name, "circular": True}
        visited = visited | {class_name}

        infos = self._classes.get(class_name, [])
        children_names = self._children.get(class_name, [])

        node: dict[str, Any] = {
            "name": class_name,
            "instances": len(infos),
        }
        if infos:
            first = infos[0]
            node["file"] = first.file
            node["line"] = first.line
            node["language"] = first.language
            if first.parents:
                node["parents"] = first.parents

        child_nodes: list[dict[str, Any]] = []
        for child_name in children_names:
            child_nodes.append(self._build_tree(child_name, visited, max_depth - 1))
        if child_nodes:
            node["subclasses"] = child_nodes
        return node

    def hierarchy_impact(self, class_name: str) -> HierarchyImpact:
        """Risk analysis for modifying a class.

        Counts direct and transitive subclasses, affected files, and
        computes a risk score (0-100).
        """
        self.build()

        direct = self._children.get(class_name, [])
        all_subs = self.subclasses_of(class_name, max_depth=15)
        total = len(all_subs)

        affected_files_set: set[str] = set()
        for info in self._classes.get(class_name, []):
            affected_files_set.add(info.file)
        for sub in all_subs:
            affected_files_set.add(sub.get("file", ""))

        score = 0
        if len(direct) >= 10:
            score += 40
        elif len(direct) >= 5:
            score += 25
        elif len(direct) >= 2:
            score += 10
        score += min(30, total * 3)
        if len(affected_files_set) >= 5:
            score += 20
        elif len(affected_files_set) >= 2:
            score += 10
        score = min(100, score)

        if score >= 60:
            level = "critical"
        elif score >= 40:
            level = "high"
        elif score >= 20:
            level = "medium"
        else:
            level = "low"

        return HierarchyImpact(
            target_class=class_name,
            direct_subclass_count=len(direct),
            total_subclass_count=total,
            affected_files=sorted(f for f in affected_files_set if f),
            risk_level=level,
            risk_score=score,
        )

    def all_classes(self) -> list[dict[str, Any]]:
        """Return all discovered class definitions."""
        self.build()
        result: list[dict[str, Any]] = []
        for _name, infos in sorted(self._classes.items()):
            for info in infos:
                result.append(info.to_dict())
        return result

    def summary(self) -> dict[str, Any]:
        """Return hierarchy summary statistics."""
        self.build()
        total_classes = sum(len(v) for v in self._classes.values())
        roots = [name for name in self._classes if not self._parent_map.get(name)]
        leaves = [name for name in self._classes if not self._children.get(name)]
        return {
            "total_classes": total_classes,
            "unique_class_names": len(self._classes),
            "root_classes": len(roots),
            "leaf_classes": len(leaves),
            "max_inheritance_depth": self._max_inheritance_depth(),
            "classes_with_parents": sum(1 for v in self._parent_map.values() if v),
        }

    def _max_inheritance_depth(self) -> int:
        """从叶子向上计算深度，共享子树的每条入边都要计入完整的剩余深度。"""
        order = TopologicalSorter(self._children)
        try:
            order.prepare()
        except CycleError:
            # 仍可取出所有不依赖环的节点。只有受环影响的起点沿用原有截断规则。
            logger.debug("继承图存在环，受影响的起点将按已访问节点截断")

        depths: dict[str, int] = {}
        while order.is_active():
            ready = order.get_ready()
            for name in ready:
                children = self._children.get(name, ())
                depths[name] = max((1 + depths[c] for c in children), default=0)
            order.done(*ready)

        # 外部父类可能在边表里出现，但只有项目内定义的类才可作为起点。
        deepest = 0
        for name in self._classes:
            if name not in depths and self._children.get(name):
                depths[name] = self._measure_depth(name, set())
            deepest = max(deepest, depths.get(name, 0))
        return deepest

    def _measure_depth(self, name: str, visited: set[str]) -> int:
        """继承深度。已见过的节点按 0 计，不把环再展开。"""
        if name in visited:
            return 0

        def start(node: str) -> int | None:
            if node in visited:
                return 0
            visited.add(node)
            children = list(self._children.get(node, []))
            if not children:
                return 0
            frames.append([children, 0, 0])
            return None

        frames: list[list[Any]] = []
        done = start(name)
        if done is not None:
            return done
        while frames:
            children, index, best = frames[-1]
            if index >= len(children):
                frames.pop()
                value = 1 + int(best)
                if not frames:
                    return value
                frames[-1][2] = max(frames[-1][2], value)
                frames[-1][1] += 1
                continue
            child_done = start(children[index])
            if child_done is not None:
                frames[-1][2] = max(frames[-1][2], child_done)
                frames[-1][1] += 1
        return 0
