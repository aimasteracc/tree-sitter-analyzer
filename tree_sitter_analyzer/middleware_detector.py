#!/usr/bin/env python3
"""
Framework Middleware & Interceptor Detection.

Discovers middleware/interceptor chains across web frameworks using
Tree-sitter AST parsing:

- Python: Flask (@app.before_request/after_request/errorhandler),
      Django (MIDDLEWARE list in settings), FastAPI (@app.middleware)
- JavaScript/TypeScript: Express (app.use(), router.use())
- Java: Spring (@ControllerAdvice, @ExceptionHandler, Filter impls,
      HandlerInterceptor impls, addInterceptor(new Type()) 注册)

CodeGraph parity: extends route detection to cover the full request pipeline.
"""

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .core.parser import Parser
from .encoding_utils import read_file_safe
from .project_graph import _language_from_ext
from .route_detector.helpers import unquote, walk

logger = logging.getLogger(__name__)

_EXCLUDE_DIRS = {
    "node_modules",
    ".git",
    ".hg",
    ".svn",
    "__pycache__",
    ".venv",
    "venv",
    ".tox",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    "dist",
    "build",
    "htmlcov",
    ".cache",
    ".eggs",
    ".idea",
    ".vscode",
    ".claude",
    "vendor",
    "target",
    ".gradle",
    ".mvn",
}

_SOURCE_EXTENSIONS = {".py", ".js", ".jsx", ".ts", ".tsx", ".java"}

_MIDDLEWARE_TYPES = frozenset(
    {
        "before_request",
        "after_request",
        "errorhandler",
        "middleware",
        "use_middleware",
        "settings_middleware",
        "interceptor",
        "controller_advice",
        "exception_handler",
        "filter",
        "handler_interceptor",
    }
)


@dataclass
class MiddlewareInfo:
    http_method: str
    url_pattern: str
    middleware_name: str
    middleware_type: str
    file_path: str
    line_number: int
    framework: str
    language: str
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "http_method": self.http_method,
            "url_pattern": self.url_pattern,
            "middleware_name": self.middleware_name,
            "middleware_type": self.middleware_type,
            "file_path": self.file_path,
            "line_number": self.line_number,
            "framework": self.framework,
            "language": self.language,
            **self.extra,
        }


#: Spring 注册点所在的注册表类型；只有它的参数或局部变量才把 ``addInterceptor`` 变成注册。
_SPRING_INTERCEPTOR_REGISTRY = "InterceptorRegistry"


def _java_type_base_name(type_node: Any) -> str | None:
    """类型节点的外层名字；不进入泛型实参。

    ``Supplier<Filter>`` 的外层类型是 ``Supplier``，``Filter`` 只是类型实参
    （本 PR 的 Codex 评审）。限定名（``java.io.Serializable``）原样返回。
    """
    node = type_node
    while node.type in ("generic_type", "array_type"):
        node = node.children[0]
    if node.type not in ("type_identifier", "scoped_type_identifier"):
        return None
    name: str = node.text.decode()
    return name


def _registry_names_in_method(method_node: Any) -> set[str]:
    """方法里类型为 ``InterceptorRegistry`` 的参数名和局部变量名。"""
    names: set[str] = set()
    parameters = method_node.child_by_field_name("parameters")
    for node in walk(parameters) if parameters is not None else []:
        if node.type != "formal_parameter":
            continue
        type_node = node.child_by_field_name("type")
        name_node = node.child_by_field_name("name")
        if _java_type_base_name(type_node) == _SPRING_INTERCEPTOR_REGISTRY:
            names.add(name_node.text.decode())
    body = method_node.child_by_field_name("body")
    for node in walk(body) if body is not None else []:
        if node.type != "local_variable_declaration":
            continue
        type_node = node.child_by_field_name("type")
        name_node = node.child_by_field_name("declarator").child_by_field_name("name")
        if _java_type_base_name(type_node) == _SPRING_INTERCEPTOR_REGISTRY:
            names.add(name_node.text.decode())
    return names


def _constructed_local_types(method_node: Any) -> dict[str, str]:
    """方法体内 ``Type name = new Type()`` 的变量名到类型简单名。"""
    found: dict[str, str] = {}
    body = method_node.child_by_field_name("body")
    for node in walk(body) if body is not None else []:
        if node.type != "local_variable_declaration":
            continue
        declarator = node.child_by_field_name("declarator")
        if declarator is None:
            continue
        name_node = declarator.child_by_field_name("name")
        value = declarator.child_by_field_name("value")
        if (
            name_node is None
            or value is None
            or value.type != "object_creation_expression"
        ):
            continue
        type_name = _java_type_base_name(value.child_by_field_name("type")) or ""
        simple = type_name.rsplit(".", 1)[-1]
        if simple:
            found[name_node.text.decode()] = simple
    return found


def _registered_spring_interceptors(root: Any, file_path: str) -> list[MiddlewareInfo]:
    """记录 ``registry.addInterceptor(new Type())`` 注册的 Spring 拦截器。

    框架类不在项目里时，``implements HandlerInterceptor`` 扫不到；
    ``WebMvcConfigurer.addInterceptors`` 里的 ``new`` 才是注册点（trial #1988）。
    只认 ``InterceptorRegistry`` 类型的参数或局部变量做接收者：OkHttp 的
    ``Builder.addInterceptor`` 等同名方法不是 Spring 注册点（本 PR 的 Codex 评审）。
    """
    found: list[MiddlewareInfo] = []
    for method in walk(root):
        if method.type != "method_declaration":
            continue
        registry_names = _registry_names_in_method(method)
        if not registry_names:
            continue
        constructed = _constructed_local_types(method)
        body = method.child_by_field_name("body")
        for node in walk(body) if body is not None else []:
            if node.type != "method_invocation":
                continue
            name_node = node.child_by_field_name("name")
            receiver = node.child_by_field_name("object")
            if (
                name_node.text.decode() != "addInterceptor"
                or receiver is None
                or receiver.type != "identifier"
                or receiver.text.decode() not in registry_names
            ):
                continue
            arguments = node.child_by_field_name("arguments")
            if arguments is None:
                continue
            for arg in arguments.children:
                if arg.type == "object_creation_expression":
                    type_name = (
                        _java_type_base_name(arg.child_by_field_name("type")) or ""
                    )
                elif arg.type == "identifier":
                    # #1988：Petclinic 先 ``new`` 到局部变量，再交给 registry。
                    type_name = constructed.get(arg.text.decode(), "")
                else:
                    continue
                if not type_name:
                    continue
                found.append(
                    MiddlewareInfo(
                        http_method="*",
                        url_pattern="/*",
                        middleware_name=type_name.rsplit(".", 1)[-1],
                        middleware_type="handler_interceptor",
                        file_path=file_path,
                        line_number=node.start_point[0] + 1,
                        framework="spring",
                        language="java",
                    )
                )
    return found


_FLASK_HOOKS = {
    "before_request": re.compile(r"@\s*[\w.]+\s*\.\s*before_request"),
    "after_request": re.compile(r"@\s*[\w.]+\s*\.\s*after_request"),
    "errorhandler": re.compile(r"@\s*[\w.]+\s*\.\s*errorhandler\s*\(\s*(\d+)\s*\)"),
    "teardown_request": re.compile(r"@\s*[\w.]+\s*\.\s*teardown_request"),
    "before_first_request": re.compile(r"@\s*[\w.]+\s*\.\s*before_first_request"),
}


class MiddlewareDetector:
    """
    Detect middleware/interceptor declarations across web frameworks.

    Usage:
        detector = MiddlewareDetector("/path/to/project")
        middlewares = detector.detect_all()
        for mw in middlewares:
            print(f"{mw.middleware_type}: {mw.middleware_name} ({mw.framework})")
    """

    def __init__(self, project_root: str) -> None:
        self.project_root = Path(project_root).resolve()
        self._parser = Parser()

    def detect_all(self, *, framework: str = "all") -> list[MiddlewareInfo]:
        """每次查询重新枚举文件，避免长期运行的工具返回旧结果。"""
        middlewares: list[MiddlewareInfo] = []
        for file_path in self._walk_source_files():
            try:
                middlewares.extend(self.detect_file(str(file_path)))
            except Exception as exc:
                logger.debug("middleware detection failed for %s: %s", file_path, exc)
        if framework != "all":
            return [m for m in middlewares if m.framework == framework]
        return middlewares

    def detect_file(self, file_path: str) -> list[MiddlewareInfo]:
        lang = _language_from_ext(file_path)
        if not lang:
            return []
        if lang == "python":
            return self._detect_python_middleware(file_path)
        if lang in ("javascript", "typescript"):
            return self._detect_js_middleware(file_path, lang)
        if lang == "java":
            return self._detect_java_middleware(file_path)
        return []

    def summary(self, *, framework: str = "all") -> dict[str, Any]:
        mws = self.detect_all(framework=framework)
        by_framework: dict[str, int] = {}
        by_type: dict[str, int] = {}
        for m in mws:
            by_framework[m.framework] = by_framework.get(m.framework, 0) + 1
            by_type[m.middleware_type] = by_type.get(m.middleware_type, 0) + 1
        return {
            "total_middlewares": len(mws),
            "by_framework": by_framework,
            "by_type": by_type,
            "file_count": len({m.file_path for m in mws}),
        }

    def lookup_by_url_prefix(
        self, prefix: str, *, framework: str = "all"
    ) -> list[MiddlewareInfo]:
        if not prefix.startswith("/"):
            prefix = "/" + prefix
        mws = self.detect_all(framework=framework)
        return [m for m in mws if m.url_pattern.startswith(prefix)]

    def _walk_source_files(self) -> list[Path]:
        import os as _os

        files: list[Path] = []
        stack: list[str] = [str(self.project_root)]
        while stack:
            current = stack.pop()
            try:
                it = _os.scandir(current)
            except OSError:
                continue
            with it:
                for entry in it:
                    name = entry.name
                    if name in _EXCLUDE_DIRS or name.startswith("."):
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(entry.path)
                        continue
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    dot = name.rfind(".")
                    if dot == -1:
                        continue
                    if name[dot:].lower() not in _SOURCE_EXTENSIONS:
                        continue
                    files.append(Path(entry.path))
        return files

    def _parse_tree(self, file_path: str, language: str) -> Any | None:
        result = self._parser.parse_file(file_path, language)
        if not result.success or result.tree is None:
            return None
        return result.tree

    def _detect_python_middleware(self, file_path: str) -> list[MiddlewareInfo]:
        # 必要条件只负责排除无关文件。语法树仍决定命中，避免把注释当成声明。
        try:
            source, _ = read_file_safe(file_path)
        except OSError:
            return []
        flask = "@" in source and any(hook in source for hook in _FLASK_HOOKS)
        fastapi = "@" in source and "middleware" in source
        django = (
            Path(file_path).name in ("settings.py", "settings", "base.py")
            and "MIDDLEWARE" in source
        )
        if not (flask or fastapi or django):
            return []

        # 解析用于筛选的同一份文本，避免再次打开文件时读到另一个版本。
        result = self._parser.parse_code(source, "python", filename=file_path)
        if not result.success or result.tree is None:
            return []
        root = result.tree.root_node
        rel = str(Path(file_path).relative_to(self.project_root))
        mws: list[MiddlewareInfo] = []
        if flask:
            mws.extend(self._scan_flask_hooks(root, rel))
        if fastapi:
            mws.extend(self._scan_fastapi_middleware(root, rel))
        if django:
            mws.extend(self._scan_django_settings(root, rel))
        return mws

    def _scan_flask_hooks(self, root: Any, file_path: str) -> list[MiddlewareInfo]:
        results: list[MiddlewareInfo] = []
        for node in walk(root):
            if node.type != "decorator":
                continue
            text = node.text.decode()
            for hook_type, pattern in _FLASK_HOOKS.items():
                m = pattern.match(text)
                if not m:
                    continue
                handler = self._func_name_after_decorator(node)
                status_code = ""
                if hook_type == "errorhandler":
                    status_code = m.group(1)
                line_num = node.start_point[0] + 1
                extra = {"status_code": status_code} if status_code else {}
                info = MiddlewareInfo(
                    http_method="*",
                    url_pattern="/*",
                    middleware_name=handler,
                    middleware_type=hook_type,
                    file_path=file_path,
                    line_number=line_num,
                    framework="flask",
                    language="python",
                    extra=extra,
                )
                results.append(info)
                break
        return results

    def _scan_fastapi_middleware(
        self, root: Any, file_path: str
    ) -> list[MiddlewareInfo]:
        results: list[MiddlewareInfo] = []
        for node in walk(root):
            if node.type != "decorator":
                continue
            text = node.text.decode()
            m = re.match(
                r"@\s*[\w.]+\s*\.\s*middleware\s*\(\s*[\"'](\w+)[\"']\s*\)",
                text,
            )
            if not m:
                continue
            handler = self._func_name_after_decorator(node)
            line_num = node.start_point[0] + 1
            info = MiddlewareInfo(
                http_method="*",
                url_pattern="/*",
                middleware_name=handler,
                middleware_type="middleware",
                file_path=file_path,
                line_number=line_num,
                framework="fastapi",
                language="python",
                extra={"http_type": m.group(1)},
            )
            results.append(info)
        return results

    def _scan_django_settings(self, root: Any, file_path: str) -> list[MiddlewareInfo]:
        results: list[MiddlewareInfo] = []
        for node in walk(root):
            if node.type != "assignment":
                continue
            left = node.child_by_field_name("left")
            if left is None or left.text.decode() != "MIDDLEWARE":
                continue
            right = node.child_by_field_name("right")
            if right is None or right.type != "list":
                continue
            for child in right.children:
                if child.type != "string":
                    continue
                mw_class = unquote(child.text.decode())
                if not mw_class:
                    continue
                short_name = mw_class.rsplit(".", 1)[-1]
                results.append(
                    MiddlewareInfo(
                        http_method="*",
                        url_pattern="/*",
                        middleware_name=short_name,
                        middleware_type="settings_middleware",
                        file_path=file_path,
                        line_number=child.start_point[0] + 1,
                        framework="django",
                        language="python",
                        extra={"full_class": mw_class},
                    )
                )
        return results

    def _detect_js_middleware(
        self, file_path: str, language: str
    ) -> list[MiddlewareInfo]:
        tree = self._parse_tree(file_path, language)
        if not tree:
            return []
        rel = str(Path(file_path).relative_to(self.project_root))
        return self._scan_express_middleware(tree.root_node, rel, language)

    def _scan_express_middleware(
        self, root: Any, file_path: str, language: str
    ) -> list[MiddlewareInfo]:
        results: list[MiddlewareInfo] = []
        for node in walk(root):
            if node.type != "call_expression":
                continue
            func = node.child_by_field_name("function")
            if func is None:
                continue
            func_text = func.text.decode()
            parts = func_text.rsplit(".", 1)
            if len(parts) != 2:
                continue
            method_name = parts[1].lower()
            if method_name != "use":
                continue
            args_node = node.child_by_field_name("arguments")
            if args_node is None:
                continue
            url_pattern = "/*"
            arg_idx = 0
            for child in args_node.children:
                if child.type in (",", "(", ")"):
                    continue
                if arg_idx == 0 and child.type in ("string", "template_string"):
                    url_pattern = self._extract_js_string(child)
                    arg_idx += 1
                    continue
                if child.type in (
                    "identifier",
                    "call_expression",
                    "arrow_function",
                    "function_expression",
                ):
                    mw_name = self._extract_mw_name(child)
                    line_num = node.start_point[0] + 1
                    info = MiddlewareInfo(
                        http_method="*",
                        url_pattern=url_pattern,
                        middleware_name=mw_name,
                        middleware_type="use_middleware",
                        file_path=file_path,
                        line_number=line_num,
                        framework="express",
                        language=language,
                    )
                    results.append(info)
                arg_idx += 1
        return results

    def _detect_java_middleware(self, file_path: str) -> list[MiddlewareInfo]:
        tree = self._parse_tree(file_path, "java")
        if not tree:
            return []
        rel = str(Path(file_path).relative_to(self.project_root))
        root = tree.root_node
        results: list[MiddlewareInfo] = []
        results.extend(self._scan_spring_controller_advice(root, rel))
        results.extend(self._scan_spring_filters(root, rel))
        results.extend(self._scan_spring_interceptors(root, rel))
        results.extend(_registered_spring_interceptors(root, rel))
        return results

    def _scan_spring_controller_advice(
        self, root: Any, file_path: str
    ) -> list[MiddlewareInfo]:
        results: list[MiddlewareInfo] = []
        for node in walk(root):
            if node.type not in ("marker_annotation", "annotation"):
                continue
            name_node = node.child_by_field_name("name")
            if name_node is None:
                continue
            ann_name = name_node.text.decode()
            simple = ann_name.rsplit(".", 1)[-1]
            if simple == "ControllerAdvice":
                class_name = self._java_class_containing(node)
                line_num = node.start_point[0] + 1
                info = MiddlewareInfo(
                    http_method="*",
                    url_pattern="/*",
                    middleware_name=class_name,
                    middleware_type="controller_advice",
                    file_path=file_path,
                    line_number=line_num,
                    framework="spring",
                    language="java",
                )
                results.append(info)
            elif simple == "ExceptionHandler":
                method_name = self._java_method_after_annotation(node)
                line_num = node.start_point[0] + 1
                info = MiddlewareInfo(
                    http_method="*",
                    url_pattern="/*",
                    middleware_name=method_name,
                    middleware_type="exception_handler",
                    file_path=file_path,
                    line_number=line_num,
                    framework="spring",
                    language="java",
                )
                results.append(info)
        return results

    def _scan_spring_filters(self, root: Any, file_path: str) -> list[MiddlewareInfo]:
        results: list[MiddlewareInfo] = []
        for node in walk(root):
            if node.type != "class_declaration":
                continue
            implements = self._java_class_implements(node)
            if not implements:
                continue
            for iface in implements:
                simple = iface.rsplit(".", 1)[-1]
                if simple == "Filter":
                    name_node = None
                    for child in node.children:
                        if child.type == "identifier":
                            name_node = child
                            break
                    class_name = name_node.text.decode() if name_node else "<unknown>"
                    line_num = node.start_point[0] + 1
                    info = MiddlewareInfo(
                        http_method="*",
                        url_pattern="/*",
                        middleware_name=class_name,
                        middleware_type="filter",
                        file_path=file_path,
                        line_number=line_num,
                        framework="spring",
                        language="java",
                    )
                    results.append(info)
        return results

    def _scan_spring_interceptors(
        self, root: Any, file_path: str
    ) -> list[MiddlewareInfo]:
        results: list[MiddlewareInfo] = []
        for node in walk(root):
            if node.type != "class_declaration":
                continue
            implements = self._java_class_implements(node)
            if not implements:
                continue
            for iface in implements:
                simple = iface.rsplit(".", 1)[-1]
                if simple == "HandlerInterceptor":
                    name_node = None
                    for child in node.children:
                        if child.type == "identifier":
                            name_node = child
                            break
                    class_name = name_node.text.decode() if name_node else "<unknown>"
                    line_num = node.start_point[0] + 1
                    info = MiddlewareInfo(
                        http_method="*",
                        url_pattern="/*",
                        middleware_name=class_name,
                        middleware_type="handler_interceptor",
                        file_path=file_path,
                        line_number=line_num,
                        framework="spring",
                        language="java",
                    )
                    results.append(info)
        return results

    def _func_name_after_decorator(self, decorator_node: Any) -> str:
        parent = decorator_node.parent
        if parent is None:
            return "<unknown>"
        for child in parent.children:
            if child.type == "function_definition":
                name_node = child.child_by_field_name("name")
                if name_node:
                    name: str = name_node.text.decode()
                    return name
        return "<unknown>"

    def _extract_js_string(self, node: Any) -> str:
        text: str = node.text.decode()
        if node.type == "template_string":
            if text.startswith("`") and text.endswith("`"):
                return text[1:-1]
            return text
        return unquote(text)

    def _extract_mw_name(self, node: Any) -> str:
        if node.type == "identifier":
            decoded: str = node.text.decode()
            return decoded
        if node.type in ("arrow_function", "function_expression"):
            return "<anonymous>"
        text: str = node.text.decode()
        return text[:80]

    def _java_class_containing(self, node: Any) -> str:
        current = node.parent
        while current is not None:
            if current.type == "class_declaration":
                for child in current.children:
                    if child.type == "identifier":
                        cls_name: str = child.text.decode()
                        return cls_name
            current = current.parent
        return "<unknown>"

    def _java_method_after_annotation(self, node: Any) -> str:
        parent = node.parent
        if parent is None:
            return "<unknown>"
        for child in parent.children:
            if child.type == "method_declaration":
                for mc in child.children:
                    if mc.type == "identifier":
                        method_name: str = mc.text.decode()
                        return method_name
        return "<unknown>"

    def _java_class_implements(self, class_node: Any) -> list[str]:
        # tree-sitter-java 把 implements 放在 super_interfaces 里，不是类声明的直接子节点。
        interfaces: list[str] = []
        for child in class_node.children:
            if child.type != "super_interfaces":
                continue
            for type_list in child.children:
                if type_list.type != "type_list":
                    continue
                for type_node in type_list.children:
                    # 只取每个接口的外层类型；泛型实参不是实现的接口。
                    base_name = _java_type_base_name(type_node)
                    if base_name is not None:
                        interfaces.append(base_name)
        return interfaces
