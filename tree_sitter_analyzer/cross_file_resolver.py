#!/usr/bin/env python3
"""
Cross-File Symbol Resolution — Import-aware call edge resolution.

Builds structured import-to-definition mappings from the pre-indexed AST cache
to resolve bare function names in call edges to their actual definition files.

Solves the core CodeGraph gap: callers/callees tools currently show empty
caller names when the enclosing function detection fails, and cross-file
callees are resolved to the wrong file because import chains are not followed.

Key class:
- CrossFileResolver: Structured import parsing + cross-file symbol resolution
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .callee_resolution import CalleeResolver
from .constants import (
    JS_TS_INDEX_SUFFIXES,
    JS_TS_LANGUAGES,
    JS_TS_MODULE_EXTS,
    JS_TS_MODULE_EXTS_LONGEST_FIRST,
)
from .languages.lang_extension_map import EXT_TO_LANG
from .qualified_callee import (
    QualifiedDef,
    RustModule,
    discover_rust_crates,
    parse_rust_use,
    resolve_qualified_file,
)
from .qualified_reexport import ReexportMap, index_rust_reexports
from .receiver_proof import has_unproven_receiver, is_own_instance_call

logger = logging.getLogger(__name__)

_CPP_INCLUDE_RE = re.compile(r'#include\s*[<"]([^>"]+)[>"]')

#: Extension probes for a relative-module lookup, chosen by the IMPORTING
#: file's language. Kept as two disjoint lists on purpose: a Python file must
#: never probe ``.mts``, and a ``.mts`` file must never probe ``__init__.py``.
#: The JS/TS list was previously the Python one (``.js``/``.ts`` only), so
#: ``./util`` from a ``.mts`` file never found ``util.mts`` even though
#: ``_register_module_path`` had registered it. (Codex review on #1312.)
_JS_TS_RELATIVE_PROBE_EXTS: tuple[str, ...] = (
    "",
    *JS_TS_MODULE_EXTS,
    *JS_TS_INDEX_SUFFIXES,
)
_DEFAULT_RELATIVE_PROBE_EXTS: tuple[str, ...] = (
    "",
    ".py",
    ".js",
    ".ts",
    "/__init__.py",
)


def _relative_probe_exts(source_file: str) -> tuple[str, ...]:
    """Return the extension probe list for ``source_file``'s language."""
    language = EXT_TO_LANG.get(os.path.splitext(source_file)[1].lower(), "")
    if language in JS_TS_LANGUAGES:
        return _JS_TS_RELATIVE_PROBE_EXTS
    return _DEFAULT_RELATIVE_PROBE_EXTS


_PY_FROM_IMPORT_RE = re.compile(r"^from\s+([\w.]+)\s+import\s+(.+)$", re.MULTILINE)
_PY_IMPORT_RE = re.compile(r"^import\s+([\w.]+)", re.MULTILINE)
_JS_IMPORT_RE = re.compile(
    r"""(?:import\s+.*?from\s+['"](.+?)['"]|require\s*\(\s*['"](.+?)['"]\s*\))""",
    re.MULTILINE,
)
_JAVA_IMPORT_RE = re.compile(r"^import\s+([\w.]+);", re.MULTILINE)
_GO_IMPORT_RE = re.compile(r'"([^"]+)"', re.MULTILINE)


def _alias_name(s: str) -> str:
    """Extract the local alias from 'name as alias', or return the stripped name."""
    return s.strip().split(" as ")[-1].strip()


@dataclass
class ImportEntry:
    source_file: str
    module_path: str
    imported_names: list[str]
    is_relative: bool = False
    language: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_file": self.source_file,
            "module_path": self.module_path,
            "imported_names": self.imported_names,
            "is_relative": self.is_relative,
            "language": self.language,
        }


@dataclass
class FunctionDef:
    name: str
    file: str
    line: int
    end_line: int
    language: str
    parent_class: str | None = None
    namespace: str | None = None

    @property
    def key(self) -> str:
        return f"{self.file}:{self.name}:{self.line}"


@dataclass
class ResolvedEdge:
    caller_name: str
    caller_file: str
    caller_line: int
    callee_name: str
    callee_file: str
    callee_line: int
    callee_resolved_file: str = ""
    confidence: float = 1.0

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "caller_name": self.caller_name,
            "caller_file": self.caller_file,
            "caller_line": self.caller_line,
            "callee_name": self.callee_name,
            "callee_file": self.callee_file,
            "callee_line": self.callee_line,
            "confidence": round(self.confidence, 2),
        }
        if self.callee_resolved_file:
            d["callee_resolved_file"] = self.callee_resolved_file
        return d


#: JS/TS 源文件后缀（包导入的名字不按项目同名定义绑定，#1764）。
_JSTS_SUFFIXES = (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")


class CrossFileResolver:
    """Resolve cross-file symbol references using indexed AST cache data.

    Three-phase resolution:
    1. Build module-to-file map from indexed file paths
    2. Parse structured imports from import text strings
    3. Resolve callee names to definition files using import chains
    """

    def __init__(self, cache: Any) -> None:
        self._cache = cache
        self._module_to_file: dict[str, str] = {}
        self._functions_by_name: dict[str, list[FunctionDef]] = {}
        self._functions_by_file: dict[str, list[FunctionDef]] = {}
        self._imports_by_file: dict[str, list[ImportEntry]] = {}
        self._name_to_source: dict[str, dict[str, str]] = {}
        self._callee_resolver: CalleeResolver | None = None
        self._module_files: tuple[int, frozenset[str]] | None = None
        self._file_language: dict[str, str] = {}
        self._qualified_defs: list[QualifiedDef] = []
        self._rust_modules: dict[str, RustModule] = {}
        self._rust_aliases: dict[str, dict[str, str]] = {}
        self._rust_use_texts: dict[str, list[str]] = {}
        self._rust_reexports: ReexportMap = {}
        self._cpp_includes: dict[str, set[str]] = {}
        self._built = False

    def build(self) -> None:
        if self._built:
            return
        self._build_module_map()
        self._build_function_index()
        self._build_import_index()
        self._build_name_resolution_map()
        rust_files = [
            path for path, lang in self._file_language.items() if lang == "rust"
        ]
        root = str(getattr(self._cache, "project_root", "") or "")
        self._rust_modules = discover_rust_crates(root, rust_files) if root else {}
        self._rust_reexports = index_rust_reexports(
            self._rust_use_texts, self._rust_modules
        )
        self._callee_resolver = CalleeResolver(
            functions_by_name=self._functions_by_name,
            functions_by_file=self._functions_by_file,
            name_to_source=self._name_to_source,
        )
        self._built = True

    def resolve_callee(
        self,
        callee_name: str,
        source_file: str,
    ) -> list[tuple[str, float]]:
        """Resolve a callee name to likely definition files.

        Returns list of (file_path, confidence) tuples sorted by confidence.
        """
        self.build()
        if self._callee_resolver is None:
            return []
        return self._callee_resolver.resolve_files(
            callee_name,
            source_file,
            include_unmatched_import=True,
        )

    def find_caller_function(
        self,
        call_line: int,
        source_file: str,
    ) -> tuple[str, int]:
        """Find the enclosing function for a call at the given line.

        Returns (function_name, function_start_line) or ("", 0).
        """
        self.build()
        funcs = self._functions_by_file.get(source_file, [])
        best: FunctionDef | None = None
        for func in funcs:
            if func.line <= call_line <= func.end_line:
                if best is None or (func.end_line - func.line) < (
                    best.end_line - best.line
                ):
                    best = func
        if best is not None:
            return best.name, best.line
        for func in funcs:
            if func.line <= call_line:
                if best is None or func.line > best.line:
                    best = func
        if best is not None:
            return best.name, best.line
        return "", 0

    def resolve_call_edges(
        self,
        edge_filter: Callable[[dict[str, Any]], bool] | None = None,
        edges: list[dict[str, Any]] | None = None,
    ) -> list[ResolvedEdge]:
        """Re-resolve all call edges with improved cross-file resolution.

        #1696：``edge_filter`` 给出时只处理它接受的边（按依赖界定的回填范围）。
        #1749：``edges`` 给出时不再读取全部调用边（调用方已按范围读出，rowid 顺序）。
        """
        self.build()
        raw_edges = self._cache.get_call_edges() if edges is None else edges
        resolved: list[ResolvedEdge] = []
        for edge in raw_edges:
            if edge_filter is not None and not edge_filter(edge):
                continue
            caller_file = edge["caller_file"]
            caller_name = edge["caller_name"]
            caller_line = edge["caller_line"]
            callee_name = edge["callee_name"]
            callee_line = edge.get("callee_line", 0)
            callee_full = str(edge.get("callee_full") or "")

            if not caller_name:
                caller_name, caller_line = self.find_caller_function(
                    edge.get("callee_line", 0) or caller_line, caller_file
                )
                if not caller_name:
                    cn, cl = self.find_caller_function(callee_line, caller_file)
                    if cn:
                        caller_name = cn
                        caller_line = cl

            # #2076：``::`` 限定名按类型、命名空间或模块对定义。对不上就留空，
            # 不退回会把截断裸名接到另一个同名定义的旧行为。
            qualified_file = self._qualified_file(callee_name, caller_file)
            if qualified_file is not None:
                callee_candidates = [(qualified_file, 1.0)] if qualified_file else []
            else:
                # #1669：这里只按裸名解析，看不到接收者；接收者未被证明的 `x.m()`
                # （含同文件里的 `self._entries.append()`）不得因同名定义而写入文件。
                # #1739：`self.m()` 只能经外围类的 MRO 确定，同名定义不是证据。
                callee_candidates = (
                    []
                    if has_unproven_receiver(callee_full)
                    or (
                        is_own_instance_call(callee_full)
                        and caller_file.endswith((".py", ".pyi"))
                    )
                    else self.resolve_callee(callee_name, caller_file)
                )
                # 低置信度全局同名回退只适用于唯一的裸调用；带接收者的调用交给
                # Synapse 的类型、内建对象和唯一方法规则，避免把 str.format
                # 之类的调用误连到项目中的同名定义。
                if (
                    callee_candidates
                    and callee_candidates[0][1] <= 0.5
                    and ("." in callee_full or len(callee_candidates) != 1)
                ):
                    callee_candidates = []
                if "." not in callee_full:
                    callee_candidates = self._bare_reachable(
                        callee_name, callee_candidates
                    )
                    if callee_candidates and self._imported_from_outside(
                        caller_file, callee_name
                    ):
                        # #1764：`import { f } from 'pkg'` 后的 `f()` 调用的是包里的 `f`，
                        # 不能按名字绑定到项目里恰好同名的定义。
                        callee_candidates = []
            callee_resolved = callee_candidates[0][0] if callee_candidates else ""

            confidence = 1.0
            if callee_candidates:
                confidence = callee_candidates[0][1]
            if not caller_name:
                confidence *= 0.5

            resolved.append(
                ResolvedEdge(
                    caller_name=caller_name,
                    caller_file=caller_file,
                    caller_line=caller_line,
                    callee_name=callee_name,
                    callee_file=edge.get("file_path", ""),
                    callee_line=callee_line,
                    callee_resolved_file=callee_resolved,
                    confidence=confidence,
                )
            )
        return resolved

    def _qualified_file(self, callee_name: str, caller_file: str) -> str | None:
        """``::`` 限定名的定义文件。``None`` 表示交给裸名解析。"""
        language = self._file_language.get(caller_file, "")
        aliases = self._rust_aliases.get(caller_file, {})
        if "::" not in callee_name and callee_name not in aliases:
            return None
        if language not in ("rust", "cpp", "c"):
            return None
        return resolve_qualified_file(
            callee_name,
            caller_file,
            language=language,
            definitions=self._qualified_defs,
            rust_modules=self._rust_modules,
            aliases=aliases,
            includes=self._cpp_includes.get(caller_file, set()),
            reexports=self._rust_reexports,
        )

    def _included_paths(self, text: str) -> set[str]:
        match = _CPP_INCLUDE_RE.search(text)
        if match is None:
            return set()
        relative = match.group(1).replace("\\", "/")
        found: set[str] = set()
        for path in self._file_language:
            normalized = path.replace("\\", "/")
            if normalized == relative or normalized.endswith("/" + relative):
                found.add(path)
        return found

    def _imported_from_outside(self, caller_file: str, name: str) -> bool:
        """JS/TS 文件把 ``name`` 从解析不到项目文件的模块（包名）导入。"""
        if not caller_file.endswith(_JSTS_SUFFIXES):
            return False
        local_target = self._name_to_source.get(caller_file, {}).get(name)
        if local_target:
            return False
        return any(
            name in entry.imported_names and not entry.is_relative
            for entry in self._imports_by_file.get(caller_file, [])
        )

    def _bare_reachable(
        self, callee_name: str, candidates: list[tuple[str, float]]
    ) -> list[tuple[str, float]]:
        """#1669：无接收者的调用到达不了方法。

        本地（1.0）与全局（≤0.5）档按名字命中的文件里须有同名的非方法定义；
        经 import 档（0.9 / 0.7）命中的文件由导入语句给出，原样保留。
        """
        functions = {
            func.file
            for func in self._functions_by_name.get(callee_name, [])
            if func.parent_class is None
        }
        return [
            (file_path, confidence)
            for file_path, confidence in candidates
            if file_path in functions or 0.5 < confidence < 1.0
        ]

    def _build_module_map(self) -> None:
        conn = self._cache.get_conn()
        rows = conn.execute("SELECT file_path, language FROM ast_index").fetchall()
        for row in rows:
            fp = row["file_path"]
            lang = row["language"]
            self._register_module_path(fp, lang)

    def _register_module_path(self, fp: str, language: str) -> None:
        parts = fp.replace(os.sep, "/")
        if language == "python":
            if parts.endswith("/__init__.py"):
                mod = parts.removesuffix("/__init__.py").replace("/", ".")
                self._module_to_file[mod] = fp
            elif parts.endswith(".py"):
                mod = parts[:-3].replace("/", ".")
                self._module_to_file[mod] = fp
                short = parts.rsplit("/", 1)[-1][:-3]
                if short not in self._module_to_file:
                    self._module_to_file[short] = fp
        elif language in ("javascript", "typescript"):
            # Longest-first: ``"util.mts".endswith(".ts")`` is True, so a
            # shortest-first scan registers ``util.mts`` as module ``util.m``.
            for ext in JS_TS_MODULE_EXTS_LONGEST_FIRST:
                if parts.endswith(ext):
                    ext_len = len(ext)
                    mod = parts[:-ext_len].replace("/", ".")
                    self._module_to_file[mod] = fp
                    short = parts.rsplit("/", 1)[-1][:-ext_len]
                    if short not in self._module_to_file:
                        self._module_to_file[short] = fp
                    break
        elif language == "java":
            if parts.endswith(".java"):
                short = parts.rsplit("/", 1)[-1][:-5]
                if short not in self._module_to_file:
                    self._module_to_file[short] = fp
        elif language == "go":
            if parts.endswith(".go"):
                short = parts.rsplit("/", 1)[-1][:-3]
                if short not in self._module_to_file:
                    self._module_to_file[short] = fp

    def _build_function_index(self) -> None:
        conn = self._cache.get_conn()
        # 逐行解析后释放 ``symbols_json`` 文本，避免全表字符串同时驻留。
        rows = conn.execute("SELECT file_path, symbols_json, language FROM ast_index")
        for row in rows:
            fp = sys.intern(row["file_path"])
            language = row["language"]
            lang = sys.intern(language) if isinstance(language, str) else language
            self._file_language[fp] = lang or ""
            symbols = json.loads(row["symbols_json"])
            for sym in symbols.get("symbols", []):
                if sym.get("kind") not in ("function", "method"):
                    continue
                parent = sym.get("class")
                if isinstance(parent, str):
                    parent = sys.intern(parent)
                func = FunctionDef(
                    name=sym["name"],
                    file=fp,
                    line=sym.get("line", 0),
                    end_line=sym.get("end_line", sym.get("line", 0)),
                    language=lang,
                    parent_class=parent,
                    namespace=sym.get("namespace"),
                )
                self._functions_by_name.setdefault(func.name, []).append(func)
                self._functions_by_file.setdefault(fp, []).append(func)
                self._qualified_defs.append(
                    QualifiedDef(
                        name=func.name,
                        file=fp,
                        language=lang or "",
                        owner=func.parent_class or "",
                        namespace=func.namespace or "",
                    )
                )

    def _build_import_index(self) -> None:
        conn = self._cache.get_conn()
        rows = conn.execute("SELECT file_path, imports_json, language FROM ast_index")
        for row in rows:
            fp = sys.intern(row["file_path"])
            language = row["language"]
            lang = sys.intern(language) if isinstance(language, str) else language
            imports_raw: list[Any] = json.loads(row["imports_json"])
            entries: list[ImportEntry] = []
            for imp in imports_raw:
                imp_text = imp["text"] if isinstance(imp, dict) else imp
                if lang == "rust":
                    text = str(imp_text)
                    self._rust_use_texts.setdefault(fp, []).append(text)
                    aliases = parse_rust_use(text)
                    if aliases:
                        self._rust_aliases.setdefault(fp, {}).update(aliases)
                if lang in ("cpp", "c"):
                    included = self._included_paths(str(imp_text))
                    if included:
                        self._cpp_includes.setdefault(fp, set()).update(included)
                parsed = self._parse_import(imp_text, fp, lang)
                if parsed:
                    entries.append(parsed)
            if entries:
                self._imports_by_file[fp] = entries

    def _parse_import(
        self, text: str, source_file: str, language: str
    ) -> ImportEntry | None:
        text = text.strip()
        if not text:
            return None
        if language == "python":
            return self._parse_python_import(text, source_file, language)
        elif language in ("javascript", "typescript"):
            return self._parse_js_import(text, source_file, language)
        elif language == "java":
            return self._parse_java_import(text, source_file, language)
        return None

    def _parse_python_import(
        self, text: str, source_file: str, language: str
    ) -> ImportEntry | None:
        m = _PY_FROM_IMPORT_RE.match(text)
        if m:
            module = m.group(1)
            names_str = m.group(2)
            names = [n.strip().split(" as ")[0].strip() for n in names_str.split(",")]
            names = [n for n in names if n and n != "*"]
            return ImportEntry(
                source_file=source_file,
                module_path=module,
                imported_names=names,
                is_relative=module.startswith("."),
                language=language,
            )
        m = _PY_IMPORT_RE.match(text)
        if m:
            module = m.group(1)
            short = module.split(".")[-1]
            return ImportEntry(
                source_file=source_file,
                module_path=module,
                imported_names=[short],
                is_relative=False,
                language=language,
            )
        return None

    def _parse_js_import(
        self, text: str, source_file: str, language: str
    ) -> ImportEntry | None:
        m = _JS_IMPORT_RE.search(text)
        if m:
            module = m.group(1) or m.group(2) or ""
            if not module:
                return None
            names: list[str] = []
            import_match = re.match(r"import\s+(?:\{([^}]+)\}|(\w+))", text)
            if import_match:
                if import_match.group(1):
                    names = [_alias_name(n) for n in import_match.group(1).split(",")]
                elif import_match.group(2):
                    names = [import_match.group(2)]
            if module.startswith("."):
                return ImportEntry(
                    source_file=source_file,
                    module_path=module,
                    imported_names=names,
                    is_relative=True,
                    language=language,
                )
            return ImportEntry(
                source_file=source_file,
                module_path=module,
                imported_names=names,
                is_relative=False,
                language=language,
            )
        return None

    def _parse_java_import(
        self, text: str, source_file: str, language: str
    ) -> ImportEntry | None:
        m = _JAVA_IMPORT_RE.match(text)
        if m:
            fqn = m.group(1)
            short = fqn.split(".")[-1]
            is_star = short == "*"
            names = [] if is_star else [short]
            return ImportEntry(
                source_file=source_file,
                module_path=fqn,
                imported_names=names,
                is_relative=False,
                language=language,
            )
        return None

    def _build_name_resolution_map(self) -> None:
        for source_file, entries in self._imports_by_file.items():
            name_map: dict[str, str] = {}
            for entry in entries:
                target_file = self._resolve_module_to_file(
                    entry.module_path,
                    entry.is_relative,
                    source_file,
                )
                if not target_file:
                    continue
                for name in entry.imported_names:
                    if name not in name_map:
                        name_map[name] = target_file
            if name_map:
                self._name_to_source[source_file] = name_map

    def _resolve_module_to_file(
        self,
        module_path: str,
        is_relative: bool,
        source_file: str,
    ) -> str:
        if module_path in self._module_to_file:
            return self._module_to_file[module_path]

        parts = module_path.split(".")
        for i in range(len(parts), 0, -1):
            partial = ".".join(parts[:i])
            if partial in self._module_to_file:
                return self._module_to_file[partial]

        if is_relative and source_file:
            source_dir = str(Path(source_file).parent)
            candidate = source_dir + "/" + module_path.lstrip("./").replace(".", "/")
            # #1696：值集合只构建一次；原先每次探测都线性扫描全部模块（O(文件数)）。
            indexed_files = self._indexed_files()
            for ext in _relative_probe_exts(source_file):
                check = candidate + ext
                if check in self._module_to_file:
                    return self._module_to_file[check]
                if check in indexed_files:
                    return check

        return ""

    def _indexed_files(self) -> frozenset[str]:
        cached = self._module_files
        if cached is None or cached[0] != len(self._module_to_file):
            cached = (
                len(self._module_to_file),
                frozenset(self._module_to_file.values()),
            )
            self._module_files = cached
        return cached[1]
