"""把持久化的 CALLS 边绑定到内存调用图中的目标函数（#1559 / #1560）。

旧实现按**裸名**重新解析每条缓存边，全局兜底会匹配所有同名函数，于是
``x.publish()`` 同时挂到 ``GenerationStore.publish`` 和 ``IndexSnapshotRegistry.publish``，
``_FIELD_TOP_N.get`` 挂到项目里每一个 ``get``——这些猜测被当作确定的边返回。

本模块的规则（产品承诺：绝不自信地出错，不确定就说不知道）：

1. 边上带有持久化解析（``callee_resolution`` 为 ``project`` / ``local``，且
   ``callee_resolved_file`` 中存在同名函数）时，只绑定到该文件中的目标；同文件
   多个同名候选时用接收者（``callee_full`` 的限定符）收窄；该文件中没有同名
   函数时，沿包再导出与基类找唯一定义（#1578）。
2. 持久化解析为 ``builtin`` / ``stdlib`` / ``external`` 时不是项目函数，不建边。
3. 其余情况沿用本地 / import 两档高置信解析；全局兜底只在**唯一**候选、且调用
   无接收者、接收者为 ``self`` 一类、或接收者正是候选所属类时才绑定。Python 的
   ``self`` / ``cls`` 例外（#1739）：只有外围类自己的方法或完全已知 MRO 中最近的
   定义是确定目标，唯一的同名候选只是可能目标。
4. 无法确定的边不建边，候选只作为 ``possible``（供死代码可达性保守使用），
   而完整性由 RFC-0028 的未解析计数如实报告。
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from operator import itemgetter
from typing import TYPE_CHECKING, Any, cast

from .cached_annotated_binding import (
    ANNOTATED_RECEIVER,
    bound_definition,
    dispatch_alternatives,
    parse_binding,
)
from .call_graph_kotlin_bare import kotlin_site, kotlin_targets
from .call_graph_possible import CandidateKey
from .call_graph_self_dispatch import (
    OWN_INSTANCE_QUALIFIERS,
    override_candidates,
    own_class_target,
)
from .call_graph_store import MIN_SHARED_TARGETS
from .callee_resolution import CalleeResolver
from .class_mro import ClassKey, Hierarchy
from .languages.language_family import language_from_path, languages_compatible
from .receiver_proof import receiver_type_name, split_receiver

if TYPE_CHECKING:
    from .cached_reexport_binding import PackageReexportBinder
    from .call_graph import FunctionRef
    from .call_graph_self_dispatch import SubclassIndex

#: 持久化解析已确定为非项目目标的取值（RFC-0004/0005/0007）。
_NON_PROJECT_RESOLUTIONS = frozenset({"builtin", "stdlib", "external"})
#: 持久化解析已确定为项目内目标的取值。
_PROJECT_RESOLUTIONS = frozenset({"project", "local"})
#: 指向调用者自身实例 / 类的接收者：唯一的全局候选（如 mixin 方法）可以绑定。
_SELF_QUALIFIERS = frozenset({"self", "cls", "this", "super", "super()"})
#: #1739：Python 方法接收者；``self.m()`` 只经外围类的 MRO 确定。
_PY_OWN_QUALIFIERS = frozenset({"self", "cls"})
#: #1765：JS/TS 源文件后缀（``this.m()`` 只确定绑定外围类自己的方法）。
_JSTS_THIS_SUFFIXES = (".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts")
#: #1765：沿 ``extends`` 链最多走的步数。
_JSTS_CHAIN_MAX = 32
_PY_SUFFIXES = (".py", ".pyi")
#: #1763：JS/TS 源文件后缀（嵌套定义不可从别的文件按名字到达）。
_JSTS_SUFFIXES = (".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts")
#: ``super`` 接收者：指向基类，而不是外围类自己的方法（#1635）。
_SUPER_QUALIFIERS = frozenset({"super", "super()"})
#: ``_static_targets`` 不读取的边字段（只描述调用方与调用点位置），不进入记忆键。
_CALLER_ONLY_EDGE_FIELDS = frozenset(
    {"caller_name", "caller_line", "callee_line", "callee_column"}
)


@dataclass(frozen=True)
class EdgeTargets:
    """一条缓存边的解析结果。

    ``certain`` 是确定的目标，会成为调用图中的边；``possible`` 是无法区分的
    同名候选，不进入调用方 / 被调用方列表。
    """

    certain: list[FunctionRef] = field(default_factory=list)
    possible: list[FunctionRef] = field(default_factory=list)
    #: RFC-0038：经注解绑定的边的来源（``receiver_binding``）；其余为 None。
    binding: dict[str, Any] | None = None


class CachedEdgeResolver:
    """按上面的规则解析 ``get_call_edges`` 返回的一行。"""

    def __init__(
        self,
        *,
        functions_by_name: dict[str, list[FunctionRef]],
        functions_by_file: dict[str, list[FunctionRef]],
        file_import_map: dict[str, dict[str, str]],
        external_imports: dict[str, frozenset[str]] | None = None,
        reexport_binder: PackageReexportBinder | None = None,
        subclasses: SubclassIndex | None = None,
        memoize: bool = False,
        hierarchy: Callable[[], Hierarchy] | None = None,
        jsts_imports: dict[str, dict[str, str]] | None = None,
    ) -> None:
        self._functions_by_file = functions_by_file
        self._functions_by_name = functions_by_name
        self._file_import_map = file_import_map
        #: #1764：JS/TS 文件从包导入的本地名；对它们的裸调用不按项目同名定义确定。
        self._external_imports = external_imports or {}
        self._reexport_binder = reexport_binder
        self._subclasses = subclasses
        # #1677：类层级（有序基类与方法表），惰性读取，只在继承调用时需要。
        self._hierarchy = hierarchy
        #: #1765：JS/TS 文件中按名字导入的绑定 -> 目标文件。
        self._jsts_imports = jsts_imports or {}
        #: #1765：方法所属类名 -> 定义文件（惰性建立）。
        self._receiver_files: dict[str, set[str]] | None = None
        self._resolver = CalleeResolver(
            functions_by_name=functions_by_name,
            functions_by_file=functions_by_file,
            name_to_source=file_import_map,
            memoize_global=memoize,
        )
        # #1657：``_static_targets`` 是边的解析字段与调用方文件的纯函数（索引在构图
        # 期间不变）。18.7 万条边只有约 7 万种不同输入，相同输入只解析一次。
        self._static_memo: dict[tuple[Any, ...], EdgeTargets] | None = (
            {} if memoize else None
        )
        self._wide_candidates: dict[CandidateKey, list[FunctionRef]] = {}
        self._shared_ids: set[int] = set()
        self._global_groups: dict[
            tuple[str, str, bool],
            tuple[dict[str | None, FunctionRef | None], EdgeTargets],
        ] = {}
        #: #1763：定义是否嵌套在同文件另一个函数之内。
        self._nested_memo: dict[FunctionRef, bool] = {}
        #: #2003：Java 继承调用的类型索引，一次构图只建一次。
        self.java_context_loader: Callable[[], tuple[Any, Any]] | None = None
        self._java_call_context: tuple[Any, Any] | None = None
        self._java_call_context_loaded = False

    def release_memos(self) -> None:
        """#1657：构图结束后释放记忆（全局兜底列表约占数十 MB），之后不再记忆。"""
        self._static_memo = None
        self._global_groups.clear()
        self._shared_ids.clear()
        self._wide_candidates.clear()
        self._java_call_context = None
        self.java_context_loader = None
        self._java_call_context_loaded = False
        self._resolver.release_global_memo()

    @property
    def callee_resolver(self) -> CalleeResolver:
        """底层的裸名解析器（与 :class:`CallGraph` 共用）。"""
        return self._resolver

    def resolve(
        self, edge: dict[str, Any], caller_file: str, caller_class: str | None = None
    ) -> EdgeTargets:
        """返回 ``edge`` 的确定目标与模糊候选。

        ``caller_class`` 为调用方的外围类（#1635）：``self.m()`` 绑定到它自己的
        ``m``，其子类的覆写记为可能目标。
        """
        targets = self._memoized_static_targets(edge, caller_file)
        full_name = str(edge.get("callee_full") or "") or str(
            edge.get("callee_name") or ""
        )
        qualifier, base_name = _split_qualifier(full_name)
        # 本类静态方法的裸调用还要核对调用类。该信息不在静态记忆键中。
        if (
            not qualifier
            and caller_class
            and edge.get("language") == "java"
            and edge.get("callee_resolution") == "local"
            and edge.get("callee_resolved_file") == caller_file
            and edge.get("java_static_method_line")
        ):
            local = self._persisted_targets(
                base_name,
                caller_class,
                caller_file,
                caller_file,
                java_static_method_line=edge["java_static_method_line"],
            )
            if local is not None:
                return local
        if (
            qualifier in _PY_OWN_QUALIFIERS
            and caller_file.endswith(_PY_SUFFIXES)
            and self._hierarchy is not None
        ):
            return self._python_self_targets(
                targets, base_name, qualifier, caller_class, caller_file
            )
        if qualifier == "this" and caller_file.endswith(_JSTS_THIS_SUFFIXES):
            return self._jsts_this_targets(
                targets, base_name, caller_class, caller_file
            )
        site = kotlin_site(edge, qualifier, caller_file)
        if site is not None:
            # #1926：Kotlin 裸调用按记录的隐式接收者绑定（lambda 接收者时不猜）。
            picked = kotlin_targets(
                self,
                self._functions_by_name,
                [*targets.certain, *targets.possible],
                site,
                base_name,
                qualifier,
                caller_class,
                caller_file,
            )
            if picked is not None:
                return EdgeTargets(
                    certain=picked[0], possible=picked[1], binding=targets.binding
                )
            return targets
        if not caller_class:
            return targets
        if not qualifier and edge.get("language") == "java":
            # #1743：Java 方法里的裸调用 ``m()`` 是 ``this.m()``：子类覆写同样可能被分派到。
            qualifier = "this"
        if qualifier in _SUPER_QUALIFIERS:
            # ``super().m()`` 从不调用外围类自己的 ``m``。
            certain = [r for r in targets.certain if r.receiver != caller_class]
            possible = [r for r in targets.possible if r.receiver != caller_class]
            nearest = self._super_target(caller_file, caller_class, base_name)
            if nearest is not None:
                # #1699：MRO 完全已知时，外围类之后最近的定义是确定目标。
                rest = [r for r in [*certain, *possible] if r != nearest]
                return EdgeTargets(certain=[nearest], possible=rest)
            return EdgeTargets(certain=certain, possible=possible)
        if qualifier not in OWN_INSTANCE_QUALIFIERS:
            return targets
        return self._self_dispatch(
            targets, base_name, qualifier, caller_class, caller_file
        )

    def _self_dispatch(
        self,
        targets: EdgeTargets,
        base_name: str,
        qualifier: str,
        caller_class: str,
        caller_file: str = "",
    ) -> EdgeTargets:
        """#1635：外围类自己的方法是确定目标，其余同名候选与子类覆写是可能目标。

        #1677：外围类没有该方法时，MRO 完全已知下最近的继承定义是确定目标。
        """
        certain, possible = list(targets.certain), list(targets.possible)
        if len(certain) != 1:
            own = own_class_target(certain + possible, qualifier, caller_class)
            if own is None:
                own = self._inherited_target(caller_file, caller_class, base_name)
            # #2003：Java 的裸调用是 this.m()。Python MRO 没有 Java 方法，
            # 子类里调用父类方法时确定边会丢，影响分析只剩同名匹配。
            if own is None:
                own = self._java_inherited_method(caller_file, caller_class, base_name)
            if own is not None:
                possible = [ref for ref in certain + possible if ref != own]
                certain = [own]
        return EdgeTargets(
            certain=certain,
            possible=self._with_overrides(
                certain, possible, base_name, qualifier, caller_class
            ),
        )

    def _python_self_targets(
        self,
        targets: EdgeTargets,
        base_name: str,
        qualifier: str,
        caller_class: str | None,
        caller_file: str,
    ) -> EdgeTargets:
        """#1739：Python 的 ``self.m()`` 只在 ``m`` 经外围类 MRO 解析到项目定义时确定。

        外围类自己的 ``m``，或完全已知 MRO 中最近的继承定义，是确定目标。其余同名
        候选（唯一的全局 / 同文件定义、另一个类的方法）都只是可能目标：MRO 在找到
        项目定义之前遇到外部基类（``Thread``、``dict``）时，真正的目标是外部方法。
        没有外围类（lambda / 模块级函数的 ``self`` 参数）时没有确定目标。
        """
        candidates = [*targets.certain, *targets.possible]
        if not caller_class:
            return EdgeTargets(possible=candidates, binding=targets.binding)
        own = self._own_method(caller_file, caller_class, base_name)
        if own is None:
            own = self._inherited_target(caller_file, caller_class, base_name)
        certain = [] if own is None else [own]
        possible = [ref for ref in candidates if ref != own]
        return EdgeTargets(
            certain=certain,
            possible=self._with_overrides(
                certain, possible, base_name, qualifier, caller_class
            ),
            binding=targets.binding,
        )

    def _jsts_this_targets(
        self,
        targets: EdgeTargets,
        base_name: str,
        caller_class: str | None,
        caller_file: str,
    ) -> EdgeTargets:
        """#1765：JS/TS 的 ``this.m()`` 按调用方的外围类分派。

        ts1 dogfood（hono）：``class Sub extends RegExpRouter`` 里的
        ``this.buildAllMatchers()`` 被绑定为同文件另一个类
        ``PreparedRegExpRouter.buildAllMatchers`` 的调用，真正的目标
        ``RegExpRouter.buildAllMatchers`` 答 ``complete, 0``。

        * 外围类自己定义 ``m``：它是确定目标；
        * 否则沿 ``extends`` 链（JS/TS 单继承，按类名）找第一个定义 ``m`` 的基类，
          链上每一步都唯一时它是确定目标；链上其余同名方法只是可能目标；
        * 没有继承证据：项目里每个同名方法都只是可能目标；
        * 调用方不在类中（类字段箭头函数、嵌套回调）：沿用 Synapse 的单类文件绑定，
          其余同名方法是可能目标。

        子类覆写始终是可能目标（#1648）。
        """
        methods = [
            ref for ref in self._functions_by_name.get(base_name, []) if ref.receiver
        ]
        static = [*targets.certain, *targets.possible]
        if not caller_class:
            others = [ref for ref in methods if ref not in targets.certain]
            return EdgeTargets(
                certain=list(targets.certain),
                possible=_merged(list(targets.possible), others),
                binding=targets.binding,
            )
        own = self._own_method(caller_file, caller_class, base_name)
        if own is not None:
            certain, possible = [own], []
        else:
            ancestors = (
                None
                if self._subclasses is None
                else self._subclasses.ancestors(caller_class)
            )
            if ancestors is None:
                certain, possible = [], _merged(static, methods)
            else:
                chain = [ref for ref in methods if ref.receiver in ancestors]
                nearest = self._jsts_nearest(
                    caller_class, caller_file, base_name, methods
                )
                certain = [] if nearest is None else [nearest]
                possible = [ref for ref in chain if ref != nearest]
        return EdgeTargets(
            certain=certain,
            possible=self._with_overrides(
                certain, possible, base_name, "this", caller_class
            ),
            binding=targets.binding,
        )

    def _jsts_nearest(
        self,
        caller_class: str,
        caller_file: str,
        base_name: str,
        methods: list[FunctionRef],
    ) -> FunctionRef | None:
        """沿单继承链找第一个定义 ``base_name`` 的基类；任何一步无法确定即放弃。

        每一步的基类按名字定位到文件：所在文件 ``import`` 了它、同文件定义了它，
        或项目里只有一个同名类。zod 的 v3 / v4 各有一个 ``ZodType``，只有导入
        能说明 ``class ZodString extends ZodType`` 指的是哪一个。
        """
        assert self._subclasses is not None  # 调用方已检查。
        current, current_file = caller_class, caller_file
        seen = {(current, current_file)}
        for _ in range(_JSTS_CHAIN_MAX):
            parents = self._subclasses.parents_of(current)
            if len(parents) != 1:
                return None
            (parent,) = parents
            parent_file = self._jsts_class_file(parent, current_file)
            if parent_file is None or (parent, parent_file) in seen:
                return None
            seen.add((parent, parent_file))
            found = [
                ref
                for ref in methods
                if ref.receiver == parent and ref.file_path == parent_file
            ]
            if found:
                return found[0] if len(found) == 1 else None
            current, current_file = parent, parent_file
        return None

    def _jsts_class_file(self, class_name: str, from_file: str) -> str | None:
        """``from_file`` 中名字 ``class_name`` 指向的类所在文件；无法确定为 None。"""
        imported = self._jsts_imports.get(from_file, {}).get(class_name)
        if imported:
            return str(imported)
        if any(
            ref.receiver == class_name
            for ref in self._functions_by_file.get(from_file, [])
        ):
            return from_file
        assert self._subclasses is not None
        if not self._subclasses.unique_class(class_name):
            return None
        if self._receiver_files is None:
            receivers: dict[str, set[str]] = {}
            for refs in self._functions_by_name.values():
                for ref in refs:
                    if ref.receiver:
                        receivers.setdefault(ref.receiver, set()).add(ref.file_path)
            self._receiver_files = receivers
        files = self._receiver_files.get(class_name, set())
        return next(iter(files)) if len(files) == 1 else None

    def _own_method(
        self, caller_file: str, caller_class: str, base_name: str
    ) -> FunctionRef | None:
        """外围类（同一文件中的 ``caller_class``）恰有一个 ``base_name`` 时返回它。"""
        own = [
            ref
            for ref in self._functions_by_name.get(base_name, [])
            if ref.receiver == caller_class and ref.file_path == caller_file
        ]
        return own[0] if len(own) == 1 else None

    def _with_overrides(
        self,
        certain: list[FunctionRef],
        possible: list[FunctionRef],
        base_name: str,
        qualifier: str,
        caller_class: str,
    ) -> list[FunctionRef]:
        """``possible`` 加上外围类各子类中的覆写（#1648），按身份去重。"""
        if self._subclasses is None:
            return possible
        merged = list(possible)
        present = {*certain, *possible}
        for ref in override_candidates(
            self._subclasses,
            self._functions_by_name,
            base_name,
            qualifier,
            caller_class,
        ):
            # #1657：按身份去重（与 ``in`` 列表同义，但不是 O(n²)）。
            if ref not in present:
                present.add(ref)
                merged.append(ref)
        return merged

    def _java_inherited_method(
        self, caller_file: str, caller_class: str, base_name: str
    ) -> FunctionRef | None:
        """#2003：Java 子类里的裸 ``m()`` 绑定到继承链上唯一的项目方法。"""
        if not caller_file.endswith(".java") or not caller_class or not base_name:
            return None
        bundle = self._java_resolution_context()
        if bundle is None:
            return None
        from .synapse_resolver._java_typed import java_inherited_method

        found = java_inherited_method(*bundle, caller_file, caller_class, base_name)
        if found is None:
            return None
        def_file, owner, line = found
        matches = [
            ref
            for ref in self._functions_by_name.get(base_name, [])
            if ref.file_path == def_file
            and ref.receiver == owner
            and ref.start_line == line
        ]
        return matches[0] if len(matches) == 1 else None

    def _java_resolution_context(self) -> tuple[Any, Any] | None:
        """索引上的 Java 类型上下文；没有缓存或读库失败时不绑定。"""
        if self._java_call_context_loaded:
            return self._java_call_context
        self._java_call_context_loaded = True
        if self.java_context_loader is not None:
            self._java_call_context = self.java_context_loader()
            return self._java_call_context
        subclasses = self._subclasses
        cache = getattr(subclasses, "_cache", None) if subclasses is not None else None
        getter = getattr(cache, "get_conn", None)
        if not callable(getter):
            return None
        try:
            from .synapse_resolver._java_typed import load_java_call_context

            self._java_call_context = load_java_call_context(getter())
        except (OSError, sqlite3.Error, TypeError, ValueError):
            # 缺表或读库失败：没有类型证据就不绑定，构图继续。
            return None
        return self._java_call_context

    def _inherited_target(
        self, caller_file: str, caller_class: str, base_name: str
    ) -> FunctionRef | None:
        """#1677：外围类没有 `base_name` 时，完全已知的 MRO 中最近定义它的方法。"""
        if self._hierarchy is None or not caller_file or caller_file.endswith(".java"):
            return None
        hierarchy = self._hierarchy()
        owner = ClassKey(caller_file, caller_class)
        if base_name in hierarchy.methods.get(owner, {}):
            return None
        found, known = hierarchy.nearest(owner, base_name)
        if found is None or not known:
            return None
        matches = [
            ref
            for ref in self._functions_by_name.get(base_name, [])
            if ref.receiver == found.name and ref.file_path == found.file
        ]
        return matches[0] if len(matches) == 1 else None

    def _memoized_static_targets(
        self, edge: dict[str, Any], caller_file: str
    ) -> EdgeTargets:
        """``_static_targets`` 的构图内记忆；结果只读共享。

        键是调用方文件加上边的全部字段，只去掉 ``_static_targets`` 不读取的调用方
        身份与行号——新增的边字段自动进入键，不会被忽略。
        """
        if self._static_memo is None:
            return self._static_targets(edge, caller_file)
        try:
            key = _static_memo_key(edge, caller_file)
            cached = self._static_memo.get(key)
        except TypeError:  # 不可哈希的字段值：不记忆。
            return self._static_targets(edge, caller_file)
        if cached is None:
            cached = self._static_targets(edge, caller_file)
            # 不同文件的解析键仍各自保存确定目标和绑定，只共享有序候选。
            # 池持有列表的强引用，释放时同步清空标识，已经共享的列表无需再次遍历。
            if (
                len(cached.possible) >= MIN_SHARED_TARGETS
                and id(cached.possible) not in self._shared_ids
            ):
                shared = self._wide_candidates.setdefault(
                    CandidateKey(cached.possible), cached.possible
                )
                self._shared_ids.add(id(shared))
                if shared is not cached.possible:
                    cached = EdgeTargets(cached.certain, shared, cached.binding)
            self._static_memo[key] = cached
        return cached

    def _static_targets(self, edge: dict[str, Any], caller_file: str) -> EdgeTargets:
        """按持久化解析与本地 / import / 全局兜底给出目标（与调用方类无关）。"""
        callee_name = str(edge.get("callee_name") or "")
        full_name = str(edge.get("callee_full") or "") or callee_name
        qualifier, base_name = _split_qualifier(full_name)
        resolution = edge.get("callee_resolution")
        if resolution in _NON_PROJECT_RESOLUTIONS:
            return EdgeTargets()
        if resolution == ANNOTATED_RECEIVER:
            annotated = self._annotated_targets(edge, base_name, qualifier, caller_file)
            if annotated is not None:
                return annotated
        alias_name = edge.get("import_alias_name")
        if resolution in _PROJECT_RESOLUTIONS and alias_name:
            # #1670：`g()` 经 `from m import f as g` 解析，按目标的真实名字 `f` 绑定。
            # #1705：`owner.g()` 经模块 `owner` 的改名再导出解析，同样按 `f` 绑定。
            base_name = str(alias_name)
        if resolution in _PROJECT_RESOLUTIONS and full_name.startswith("new "):
            # #2030：new Type 已经解析到构造函数。callee_full 以 new 开头，
            # 按字面名字找不到方法，要用类型名收窄到该类的构造函数。
            type_name = str(edge.get("callee_name") or "").strip()
            if type_name:
                resolved_file = str(edge.get("callee_resolved_file") or "")
                constructed = self._persisted_targets(
                    type_name, type_name, resolved_file, caller_file
                )
                if constructed is not None:
                    return constructed
        if resolution in _PROJECT_RESOLUTIONS:
            resolved_file = str(edge.get("callee_resolved_file") or "")
            # 旧索引的 Java 裸调用可能误绑到唯一的外语同名定义。
            if (
                edge.get("language") == "java"
                and not qualifier
                and not languages_compatible("java", language_from_path(resolved_file))
            ):
                return self._inferred_targets(full_name, qualifier, caller_file)
            persisted = self._persisted_targets(
                base_name,
                qualifier,
                resolved_file,
                caller_file,
                java_static_method_line=(
                    edge.get("java_static_method_line")
                    if resolution == "project" and edge.get("language") == "java"
                    else None
                ),
            )
            if persisted is None:
                persisted = self._reexported_targets(
                    base_name, qualifier, resolved_file
                )
            if persisted is not None:
                return persisted
        if (
            qualifier.startswith("new")
            and edge.get("language") == "java"
            and resolution in (None, "", "unknown")
        ):
            constructed_method = self._direct_new_method(
                qualifier, base_name, caller_file
            )
            if constructed_method is not None:
                return EdgeTargets(certain=[constructed_method])
        return self._inferred_targets(full_name, qualifier, caller_file)

    def _direct_new_method(
        self, qualifier: str, method: str, caller_file: str
    ) -> FunctionRef | None:
        """仅绑定直接构造的具体类自有方法。链式调用的中间返回值没有此证据。"""
        match = re.fullmatch(r"new\s+([A-Za-z_]\w*)\(\s*\)", qualifier)
        if not match:
            return None
        # 隐式 Object 不出现在项目继承表中，其方法也可能被重载。
        if method in {
            "equals",
            "hashCode",
            "toString",
            "clone",
            "finalize",
            "getClass",
            "notify",
            "notifyAll",
            "wait",
        }:
            return None
        name = match[1]
        bundle = self._java_resolution_context()
        if bundle is None:
            return None
        index, ctx = bundle
        if index.prepare_file is not None:
            index.prepare_file(caller_file)
        imported = ctx.simple_to_fqn_by_file.get(caller_file, {}).get(name)
        package = ctx.file_package.get(caller_file)
        fqn = imported or (f"{package}.{name}" if package else "")
        path = ctx.fqn_to_file.get(fqn)
        if (
            not path
            or fqn in ctx.ambiguous_types
            or path.rsplit("/", 1)[-1] != f"{name}.java"
            or (caller_file != path and name in index.classes.get(caller_file, {}))
        ):
            return None
        from .synapse_resolver._java_typed import ancestor_may_declare

        cls = (path, name)
        positions = index.methods_for(cls).get(method, ())
        if len(positions) != 1 or ancestor_may_declare(cls, method, ctx, index):
            return None
        matches = [
            ref
            for ref in self._functions_by_name.get(method, ())
            if ref.receiver == name
            and ref.file_path == path
            and ref.start_line == positions[0][0]
        ]
        return matches[0] if len(matches) == 1 else None

    def _annotated_targets(
        self, edge: dict[str, Any], base_name: str, qualifier: str, caller_file: str
    ) -> EdgeTargets | None:
        """RFC-0038：注解绑定的方法是确定目标，覆写与其余同名候选是可能目标。"""
        binding = parse_binding(edge.get("receiver_binding"))
        if binding is None:
            return None
        target = bound_definition(
            self._functions_by_file,
            str(edge.get("callee_resolved_file") or ""),
            base_name,
            binding,
        )
        if target is None:
            return None
        full_name = f"{qualifier}.{base_name}" if qualifier else base_name
        before = self._inferred_targets(full_name, qualifier, caller_file)
        possible: list[FunctionRef] = []
        # #1657：按身份去重（与 ``in`` 列表同义，但不是 O(n²)）。
        present = {target}
        for ref in [
            *dispatch_alternatives(
                self._subclasses, self._functions_by_name, base_name, binding, target
            ),
            *before.certain,
            *before.possible,
        ]:
            if ref not in present:
                present.add(ref)
                possible.append(ref)
        return EdgeTargets(certain=[target], possible=possible, binding=binding)

    def _persisted_targets(
        self,
        base_name: str,
        qualifier: str,
        resolved_file: str,
        caller_file: str = "",
        *,
        java_static_method_line: int | None = None,
    ) -> EdgeTargets | None:
        """持久化解析指向的文件中的同名函数；文件里没有同名函数时返回 ``None``。"""
        candidates = [
            ref
            for ref in self._functions_by_file.get(resolved_file, [])
            if ref.name == base_name
        ]
        if not candidates:
            return None
        hidden: list[FunctionRef] = []
        if not qualifier and caller_file:
            # #1763：别的文件按名字到达不了嵌套定义。
            reachable, hidden = self._split_nested(candidates, caller_file)
            if not reachable:
                return EdgeTargets(possible=hidden)
            candidates = reachable
        narrowed = _narrow_by_receiver(candidates, qualifier)
        if len(narrowed) == 1:
            return EdgeTargets(certain=narrowed, possible=hidden)
        # 只用已证明的静态调用声明行区分同类重载，旧索引或同一行多条声明仍保留歧义。
        if type(java_static_method_line) is int and java_static_method_line > 0:
            owner = qualifier.rpartition(".")[2]
            matches = [
                ref
                for ref in narrowed
                if ref.language == "java"
                and ref.receiver == owner
                and ref.start_line == java_static_method_line
            ]
            if len(matches) == 1:
                return EdgeTargets(certain=matches)
        inherited = self._class_receiver_target(narrowed, base_name, qualifier)
        if inherited is not None:
            return EdgeTargets(
                certain=[inherited], possible=[r for r in narrowed if r != inherited]
            )
        return EdgeTargets(possible=narrowed)

    def _class_receiver_target(
        self, candidates: list[FunctionRef], base_name: str, qualifier: str
    ) -> FunctionRef | None:
        """#1699：接收者是项目类 ``T``（``T.m`` / ``T(...).m``）时，按 ``T`` 的 MRO 取最近定义。"""
        if self._hierarchy is None or not qualifier:
            return None
        hierarchy = self._hierarchy()
        classes = hierarchy.classes_named(_receiver_name(qualifier))
        if len(classes) != 1:
            return None
        found, known = hierarchy.nearest(classes[0], base_name)
        if found is None or not known:
            return None
        matches = [
            ref
            for ref in candidates
            if ref.receiver == found.name and ref.file_path == found.file
        ]
        return matches[0] if len(matches) == 1 else None

    def _super_target(
        self, caller_file: str, caller_class: str, base_name: str
    ) -> FunctionRef | None:
        """#1699：``super().m()`` 绑定到外围类 MRO 中、外围类之后最近的 ``m``。"""
        if self._hierarchy is None or not caller_file:
            return None
        found, known = self._hierarchy().after(
            ClassKey(caller_file, caller_class), base_name
        )
        if found is None or not known:
            return None
        matches = [
            ref
            for ref in self._functions_by_name.get(base_name, [])
            if ref.receiver == found.name and ref.file_path == found.file
        ]
        return matches[0] if len(matches) == 1 else None

    def _reexported_targets(
        self, base_name: str, qualifier: str, resolved_file: str
    ) -> EdgeTargets | None:
        """#1578：沿包再导出与基类找到 ``接收者类型.方法`` 的唯一定义。"""
        if self._reexport_binder is None or not qualifier:
            return None
        bound = self._reexport_binder.bind(
            resolved_file, _receiver_name(qualifier), base_name, self._functions_by_file
        )
        return EdgeTargets(certain=bound) if len(bound) == 1 else None

    def _inferred_targets(
        self, full_name: str, qualifier: str, caller_file: str
    ) -> EdgeTargets:
        """没有可用的持久化解析：本地 / import 两档，然后是唯一候选的全局兜底。"""
        certain = _bare_reachable(
            [
                ref
                for ref, _confidence in self._resolver.resolve_items(
                    full_name, caller_file, include_global=False
                )
            ],
            qualifier,
        )
        if certain and qualifier in _SELF_QUALIFIERS:
            # self / cls / super：由 ``resolve`` 按调用方的外围类分派（#1635）。
            return EdgeTargets(certain=certain)
        hidden: list[FunctionRef] = []
        if certain and not qualifier:
            certain, hidden = self._split_nested(certain, caller_file)
        if certain:
            # #1621：本地 / import 档命中多个同名定义（`obj.hook()` 与同文件的
            # `A.hook`、`B.hook`）时无法确定是哪一个。接收者名恰是某个类时收窄；
            # 仍不唯一就只记为 possible，不再把每个候选都当作确定的被调方。
            # #1669：唯一的本地同名定义也只在接收者被证明时才确定——同文件里
            # `self._entries.append()` 不是 `HealthHistory.append` 的调用。
            scoped = _narrow_by_receiver(certain, qualifier)
            if len(scoped) == 1 and self._receiver_proven(
                qualifier, scoped[0], caller_file
            ):
                return EdgeTargets(certain=scoped, possible=hidden)
            # #1758：接收者未被证明时，本地 / import 档的命中并不排除别处的同名方法
            # （如同文件抽象类在别的文件里的覆写）：全局档的同名候选同样是可能目标。
            return EdgeTargets(
                possible=_merged(
                    [*scoped, *hidden],
                    self._possible_globals(full_name, qualifier, caller_file),
                )
            )
        if hidden:
            return EdgeTargets(possible=hidden)
        return self._global_targets(full_name, qualifier, caller_file)

    def _global_targets(
        self, full_name: str, qualifier: str, caller_file: str
    ) -> EdgeTargets:
        """本地与导入均未命中，才允许跨文件复用同一语言和测试范围的候选。"""
        base_name = full_name.rsplit(".", 1)[-1]
        if (
            self._static_memo is not None
            and qualifier
            and qualifier not in _SELF_QUALIFIERS
            and len(self._functions_by_name.get(base_name, ())) >= MIN_SHARED_TARGETS
        ):
            return self._wide_global_targets(
                base_name, full_name, qualifier, caller_file
            )
        hidden: list[FunctionRef] = []
        globals_ = self._global_candidates(full_name, qualifier, caller_file)
        if not qualifier:
            globals_, hidden = self._split_nested(globals_, caller_file)
        if not qualifier and full_name in self._external_imports.get(caller_file, ()):
            # #1764：`import { f } from 'pkg'` 后的 `f()`：同名项目定义只是可能目标。
            return EdgeTargets(possible=[*globals_, *hidden])
        narrowed = _narrow_by_receiver(globals_, qualifier)
        if len(narrowed) == 1 and _qualifier_admits_global(qualifier, narrowed[0]):
            return EdgeTargets(certain=narrowed, possible=hidden)
        return EdgeTargets(
            possible=_merged(
                [*globals_, *hidden],
                self._possible_globals(full_name, qualifier, caller_file),
            )
        )

    def _wide_global_targets(
        self, base_name: str, full_name: str, qualifier: str, caller_file: str
    ) -> EdgeTargets:
        """显式接收者必须唯一命中所属类。重载保持歧义，测试替身仍计入可能目标。"""
        key = (base_name, *self._resolver.global_scope(caller_file))
        group = self._global_groups.get(key)
        if group is None:
            candidates = self._global_candidates(full_name, qualifier, caller_file)
            unique: dict[str | None, FunctionRef | None] = {}
            for ref in candidates:
                unique[ref.receiver] = None if ref.receiver in unique else ref
            possible = _merged(
                candidates, self._possible_globals(full_name, qualifier, caller_file)
            )
            group = (unique, EdgeTargets(possible=possible))
            self._global_groups[key] = group
        owners, ambiguous = group
        match = owners.get(_receiver_name(qualifier))
        return EdgeTargets(certain=[match]) if match is not None else ambiguous

    def _split_nested(
        self, refs: list[FunctionRef], caller_file: str
    ) -> tuple[list[FunctionRef], list[FunctionRef]]:
        """#1763：从别的文件按名字调用时，JS/TS 中嵌套在另一个函数里的定义不可达。

        ``export const cors = () => { return async function cors() {} }``：内层
        ``function cors`` 的名字只在外层函数内可见，``import { cors }`` 的调用只能
        到达模块级的 ``cors``。返回 ``(可达, 不可达)``；不可达者只作为可能目标。
        """
        reachable: list[FunctionRef] = []
        hidden: list[FunctionRef] = []
        for ref in refs:
            if (
                ref.file_path != caller_file
                and ref.file_path.endswith(_JSTS_SUFFIXES)
                and self._is_nested(ref)
            ):
                hidden.append(ref)
            else:
                reachable.append(ref)
        return reachable, hidden

    def _is_nested(self, ref: FunctionRef) -> bool:
        """``ref`` 的范围严格位于同文件另一个函数的范围之内（按定义记忆）。"""
        cached = self._nested_memo.get(ref)
        if cached is not None:
            return cached
        end = ref.end_line or ref.start_line
        nested = any(
            other is not ref
            and other.start_line <= ref.start_line
            and end <= (other.end_line or other.start_line)
            and (other.start_line, other.end_line or other.start_line)
            != (ref.start_line, end)
            for other in self._functions_by_file.get(ref.file_path, [])
        )
        self._nested_memo[ref] = nested
        return nested

    def _global_candidates(
        self,
        full_name: str,
        qualifier: str,
        caller_file: str,
        *,
        keep_test_shadows: bool = False,
    ) -> list[FunctionRef]:
        """全局档（不含本地 / import 档）的同名候选。"""
        return _bare_reachable(
            [
                ref
                for ref, _confidence in self._resolver.resolve_items(
                    full_name,
                    caller_file,
                    include_local=False,
                    include_import=False,
                    keep_test_shadows=keep_test_shadows,
                )
            ],
            qualifier,
        )

    def _possible_globals(
        self, full_name: str, qualifier: str, caller_file: str
    ) -> list[FunctionRef]:
        """#1772：接收者未被证明的 ``x.m()`` 的全局可能目标，包括测试里的同名方法。

        全局档为非测试调用方剔除测试文件里的同名定义，这只适合挑选确定目标。
        pydantic 的 ``plugin.new_schema_validator(...)`` 在 Protocol 存根旁边，
        测试里没有基类的结构实现 ``Plugin1.new_schema_validator`` 因此不是可能目标，
        答 ``complete, 0``。接收者是未知值时，它同样可能被调用。

        无接收者与 ``self`` 一类接收者不变：裸调用到达不了测试模块的定义，
        ``self.m()`` 的覆写由子类索引给出。
        """
        return self._global_candidates(
            full_name,
            qualifier,
            caller_file,
            keep_test_shadows=bool(qualifier) and qualifier not in _SELF_QUALIFIERS,
        )

    def _receiver_proven(
        self, qualifier: str, ref: FunctionRef, caller_file: str
    ) -> bool:
        """本地 / import 档的唯一候选能否确定：无接收者、接收者是候选的类，或是导入名。

        导入名（模块别名或导入的类）经 import 档命中目标文件，是接收者证据；
        其余接收者（局部变量、参数、``self.x``）的类型未知（#1669）。
        """
        if _qualifier_admits_global(qualifier, ref):
            return True
        imported = self._file_import_map.get(caller_file, {})
        if imported.get(qualifier.split(".", 1)[0]) == ref.file_path:
            return True
        # `client.fetch()`：候选经导入落在 `client.py`，接收者正是该模块名。
        return ref.file_path in imported.values() and _module_name(
            ref.file_path
        ) == _receiver_name(qualifier)


def _static_memo_key(edge: dict[str, Any], caller_file: str) -> tuple[Any, ...]:
    """调用方文件 + 边的字段名 + 除调用方身份 / 行号外的全部字段值。

    同一读取器的边字段顺序相同：按字段名元组缓存取值器，取值在 C 层完成。
    """
    fields = tuple(edge)
    getter = _KEY_GETTERS.get(fields)
    if getter is None:
        kept = [name for name in fields if name not in _CALLER_ONLY_EDGE_FIELDS]
        getter = _values_getter(kept)
        _KEY_GETTERS[fields] = getter
    return (caller_file, fields, getter(edge))


def _values_getter(names: list[str]) -> Callable[[dict[str, Any]], tuple[Any, ...]]:
    if not names:
        return lambda _edge: ()
    if len(names) == 1:
        single = itemgetter(names[0])
        return lambda edge: (single(edge),)
    return cast(Callable[[dict[str, Any]], tuple[Any, ...]], itemgetter(*names))


#: 字段名元组 -> 取值器（字段集合只有寥寥几种）。
_KEY_GETTERS: dict[tuple[str, ...], Callable[[dict[str, Any]], tuple[Any, ...]]] = {}


def _split_qualifier(name: str) -> tuple[str, str]:
    # #1669：`Foo(a.b).m` 的接收者是 `Foo(a.b)`，括号内的点不参与拆分。
    return split_receiver(name)


def _merged(first: list[FunctionRef], more: list[FunctionRef]) -> list[FunctionRef]:
    """``first`` 之后接上 ``more`` 中尚未出现的候选（保持顺序，按身份去重）。"""
    merged = list(first)
    seen = set(first)
    for ref in more:
        if ref not in seen:
            seen.add(ref)
            merged.append(ref)
    return merged


def _bare_reachable(refs: list[FunctionRef], qualifier: str) -> list[FunctionRef]:
    """#1669：无接收者的调用到达不了方法（`open()` 不是 `NativeFiles.open`）。"""
    if qualifier:
        return refs
    return [ref for ref in refs if not ref.receiver]


def _module_name(file_path: str) -> str:
    """``pkg/client.py`` -> ``client``；``pkg/__init__.py`` -> ``pkg``。"""
    parts = file_path.replace("\\", "/").rsplit("/", 2)
    stem = parts[-1].rsplit(".", 1)[0]
    if stem == "__init__" and len(parts) > 1:
        return parts[-2]
    return stem


def _receiver_name(qualifier: str) -> str:
    # #1669：构造调用接收者 `mod.Foo(3)` 按其类名 `Foo` 比较。
    return receiver_type_name(qualifier)


def _narrow_by_receiver(
    candidates: list[FunctionRef], qualifier: str
) -> list[FunctionRef]:
    """接收者名恰好是某个候选所属类时，只保留这些候选。"""
    if not qualifier:
        return candidates
    receiver = _receiver_name(qualifier)
    matches = [ref for ref in candidates if ref.receiver == receiver]
    return matches or candidates


def _qualifier_admits_global(qualifier: str, ref: FunctionRef) -> bool:
    """唯一的全局候选能否绑定：只有接收者不会指向别的类型时才可以。

    ``d.get`` / ``xs.append`` 的接收者类型未知，即使项目里只有一个 ``get``
    也不能断定调用的就是它（#1560）。
    """
    if not qualifier or qualifier in _SELF_QUALIFIERS:
        return True
    return ref.receiver == _receiver_name(qualifier)
