#!/usr/bin/env python3
"""Model Context Protocol server for tree-sitter-analyzer."""

import argparse
import asyncio
import sys
import time
from pathlib import Path as PathClass
from typing import Any

from ._sdk_lazy_import import defer_sdk_package_inits

try:
    # #1675: a stdio server needs only the low-level SDK modules; skip the
    # ~300 modules the SDK's and httpx's package ``__init__`` files pull in.
    defer_sdk_package_inits()
    from mcp.server.lowlevel import Server
    from mcp.server.models import InitializationOptions
    from mcp.server.stdio import stdio_server as _stdio_server

    stdio_server: Any = _stdio_server
    from mcp.types import Resource, Tool

    MCP_AVAILABLE = True
except ImportError:
    MCP_AVAILABLE = False

    # Fallback types for development without MCP
    class Server:  # type: ignore
        pass

    class InitializationOptions:  # type: ignore
        def __init__(self, **kwargs: Any) -> None:
            pass

    class Tool:  # type: ignore
        pass

    class Resource:  # type: ignore
        pass

    pass

    def _fallback_stdio_server() -> Any:
        pass

    stdio_server = _fallback_stdio_server


from ..platform_compat.detector import PlatformDetector
from ..project_detector import detect_project_root
from ..security import SecurityValidator
from ..utils import setup_logger
from . import MCP_INFO
from ._sdk_compat import adapt_server
from ._server_helpers import (
    build_initialization_options,
    detect_server_version,
    get_analysis_engine,
    materialize_deferred_attribute,
    resolve_project_root,
)
from ._server_helpers import (
    log_safely as _log_safely,
)
from .server_utils.prompt_registration import register_prompts
from .server_utils.resource_registration import register_resources
from .server_utils.tool_registration import register_tools

# PERF-3: tool classes imported lazily by _create_tool_registry() — saves ~316 ms cold start.
# 冷启动：resources / code_scale_handler / file_metrics 拉起 core 解析栈，改为用时导入。
from .utils.shared_cache import get_shared_cache

# Set up logging
logger = setup_logger(__name__)


# Module-level string constants — keep string literals out of deeply-nested class methods.
_UNKNOWN_URI_PREFIX = "Unknown resource URI: "
_MSG_SERVER_ERROR = "Server error: %s"
_MSG_SHUTTING_DOWN = "MCP server shutting down"
#: #1855: the facade built once the resident load has finished (the hot one).
_WARM_FACADE = "nav"
#: How long the warm-up waits for the load, and how often it looks (seconds).
_FACADE_WARM_WAIT_SECONDS = 600.0
_FACADE_WARM_POLL_SECONDS = 0.1


def _resolve_relative_path(base_root: str, file_path: str) -> str:
    """Resolve a relative file_path against base_root and return the absolute string."""
    _p = PathClass(base_root) / file_path
    return str(_p.resolve())


def _register_resident_start(server: Any, instance: Any) -> None:
    """RFC-0042 P1: start the resident loader on ``notifications/initialized``.

    The client sends it after it received the ``initialize`` answer, so the
    loader can never delay the handshake. SDKs without a notification handler
    table (MCP 2.x adapters) start it on the first ``tools/list`` / ``tools/call``.
    """
    handlers = getattr(server, "notification_handlers", None)
    if not isinstance(handlers, dict):
        return
    from mcp import types

    async def on_initialized(_notification: Any) -> None:
        instance.start_resident()

    handlers[types.InitializedNotification] = on_initialized


def _create_tool_registry(
    project_root: str | None,
    lifecycle_manager: Any | None = None,
    prebuilt: dict[str, Any] | None = None,
) -> tuple[list[Any], dict[str, Any]]:
    """Delegates to the single-source registry in ``_tool_registry.py``."""
    from ._tool_registry import create_tool_registry

    return create_tool_registry(project_root, lifecycle_manager, prebuilt)


class TreeSitterAnalyzerMCPServer:
    """
    MCP Server for Tree-sitter Analyzer

    Provides code analysis capabilities through the Model Context Protocol,
    integrating with existing analyzer components.
    """

    def __init__(self, project_root: str | None = None) -> None:
        """初始化轻量组件；注册表、分析引擎、资源与旧别名均在首次访问时构建。

        因此 MCP ``initialize`` 握手不承担工具模块导入与分析栈加载开销。
        """
        self.server: Server | None = None
        self._initialization_complete = False
        self._navigation_host: Any | None = None
        self._project_root = project_root
        self._registry_built = False
        self._tool_instances: list[Any] | None = None
        self._tools: dict[str, Any] | None = None
        # #1675：tools/call 只构建被调用的门面；之后的完整注册表复用这些实例。
        self._facades: dict[str, Any] = {}
        #: #1855: set by ``register_tools`` when the server validates arguments itself.
        self.input_validator: Any | None = None
        self._facade_warm_task: asyncio.Task[None] | None = None
        from .subscription_lifecycle import SubscriptionLifecycleManager

        self.subscription_lifecycle = SubscriptionLifecycleManager(project_root)

        _log_safely(logger.info, "Starting MCP server initialization...")

        # 仅初始化轻量组件；其余在首次访问时构建（_ensure_registry / __getattr__）。
        self.security_validator = SecurityValidator(project_root)

        self.name = MCP_INFO["name"]
        self.version = detect_server_version(
            MCP_INFO["version"],
            platform_detector=PlatformDetector,
            logger=logger,
        )

        self._initialization_complete = True
        _log_safely(
            logger.info,
            "MCP server initialization complete (registry deferred): %s v%s",
            self.name,
            self.version,
        )

    def __getattr__(self, name: str) -> Any:
        """常规查找失败时按需构建分析引擎、资源对象与旧版 ``*_tool`` 别名。"""
        root = self.__dict__.get("_project_root")
        if name == "analysis_engine":
            # 经由本模块全局名调用，保持 patch 目标不变。
            self.analysis_engine = get_analysis_engine(root)
            return self.analysis_engine
        return materialize_deferred_attribute(self, name, root)

    def _ensure_registry(self) -> None:
        """Build the deferred facade tool registry exactly once (idempotent).

        Runs the ~54ms ``_create_tool_registry`` the first time the registry is
        accessed (``tools`` / ``tool_instances`` / ``call_tool`` /
        ``set_project_path``). Synchronous and guard-checked, so a second call
        in the single-threaded stdio loop is a no-op. Deferring this keeps the
        MCP ``initialize`` response below the client connect window — the
        registry is only needed once the client asks for ``tools/list``.
        """
        if self._registry_built:
            return
        if self._facades:
            self._tool_instances, self._tools = _create_tool_registry(
                self._project_root, self.subscription_lifecycle, self._facades
            )
        else:
            self._tool_instances, self._tools = _create_tool_registry(
                self._project_root, self.subscription_lifecycle
            )
        self._registry_built = True

    def facade(self, name: str) -> Any | None:
        """One facade by public name, building only that facade if needed (#1675).

        A cold server's first ``tools/call`` no longer imports and constructs
        the other seven facades. Returns ``None`` for a non-facade name.
        """
        from ._tool_registry import FACADE_NAMES, build_facade

        if self._registry_built:
            return (self._tools or {}).get(name)
        if name not in FACADE_NAMES:
            return None
        built = self._facades.get(name)
        if built is None:
            built = build_facade(name, self._project_root, self.subscription_lifecycle)
            self._facades[name] = built
        return built

    def tool_definitions(self) -> list[dict[str, Any]]:
        """The 8 facade definitions for ``tools/list``, without building tools.

        Definitions depend only on the installed package source, so they are
        served from a cache keyed by its fingerprint (#1675); a miss builds the
        registry exactly as before and records the result.
        """
        from .tool_definition_cache import cached_definitions

        return cached_definitions(
            lambda: [tool.get_tool_definition() for _, tool in self.tool_instances]
        )

    def is_initialized(self) -> bool:
        """Check if the server is fully initialized."""
        return self._initialization_complete

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        """Backwards-compatible dispatch.

        Resolution order:
          1. Live facade name (``search`` / ``nav`` / ... ) → direct execute.
          2. Deprecated 1.x tool name → legacy shim → facade.execute (β / G2).
          3. Intent alias (``locate_usage`` etc.) → resolve, then retry 1/2.
        """
        from .intent_aliases import IntentAliasResolver
        from .legacy_shim import dispatch_legacy, is_legacy_name

        # 1. Live facade name (#1675: builds only this facade on a cold server).
        tool = self.facade(name)
        if tool is not None:
            return await tool.execute(arguments)

        # 2. Deprecated legacy tool name → shim forward.
        if is_legacy_name(name):
            return await dispatch_legacy(self, name, arguments)

        # 3. Intent alias → resolves to a legacy/canonical name, then re-route.
        resolver = IntentAliasResolver()
        try:
            resolved = resolver.resolve(name)
        except (TypeError, ValueError):
            resolved = name
        tool = self.facade(resolved)
        if tool is not None:
            return await tool.execute(arguments)
        if is_legacy_name(resolved):
            return await dispatch_legacy(self, resolved, arguments)

        _msg = "Unknown tool: " + name
        raise ValueError(_msg)

    def _ensure_initialized(self) -> None:
        """Ensure the server is initialized before processing requests."""
        if not self._initialization_complete:
            raise RuntimeError(
                "Server not fully initialized. Please wait for initialization to complete."
            )

    async def _analyze_code_scale(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """Legacy method for analyzing code scale. Delegates to code_scale_handler."""
        from .server_utils.code_scale_handler import analyze_code_scale

        return await analyze_code_scale(
            arguments,
            analysis_engine=self.analysis_engine,
            security_validator=self.security_validator,
            initialization_complete=self._initialization_complete,
            path_class=PathClass,
        )

    def _calculate_file_metrics(self, file_path: str, language: str) -> dict[str, Any]:
        """Legacy wrapper for file metrics calculation."""
        from .utils.file_metrics import compute_file_metrics

        bm = getattr(self.security_validator, "boundary_manager", None)
        base_root = getattr(bm, "project_root", None)
        return compute_file_metrics(
            file_path, language=language, project_root=base_root
        )

    async def _read_resource(self, uri: str) -> dict[str, Any]:
        """Read a resource by URI; raises ValueError for unknown URIs."""
        if uri.startswith("code://file/"):
            resource = self.code_file_resource
        elif uri.startswith("code://stats/"):
            resource = self.project_stats_resource
        else:
            _err_msg = _UNKNOWN_URI_PREFIX + uri
            raise ValueError(_err_msg)
        result = await resource.read_resource(uri)
        return {"content": result}

    def create_server(self) -> Server:
        """Create, configure, and return the MCP Server instance."""
        if not MCP_AVAILABLE:
            raise RuntimeError("MCP library not available. Please install mcp package.")

        server: Server = adapt_server(
            Server(
                self.name,
                version=self.version,
                lifespan=self.subscription_lifecycle.lifespan,
            )
        )

        # Register tools, resources, and prompts
        register_tools(server, self)

        # Register resources
        register_resources(server, self)

        # Register SMART workflow prompts so AI agents can self-discover usage patterns
        register_prompts(server)

        _register_resident_start(server, self)

        self.server = server
        _log_safely(logger.info, "MCP server created successfully")
        return server

    def start_resident(self) -> None:
        """RFC-0042 P1: start the background load for this root; never blocks or raises.

        Called after the MCP ``initialize`` answer (``notifications/initialized``)
        and, idempotently, on ``tools/list`` / ``tools/call`` for SDKs without
        notification handlers. Only a server whose ``main()`` enabled the loader
        ever loads. Each call also counts as activity, which keeps the P1b lease
        renewal going (and resumes it after an idle period).
        """
        try:
            from ..resident import loader

            if self._navigation_host is not None:
                self._navigation_host.bind(self._project_root)
            loader.touch(self._project_root)
            if loader.start(self._project_root):
                self._schedule_facade_warm(self._project_root)
        except Exception as e:  # noqa: BLE001 — requests then take today's path
            _log_safely(logger.warning, "resident loader did not start: %s", e)

    def _schedule_facade_warm(self, project_root: str | None) -> None:
        """#1855: build the ``nav`` facade once the resident load has finished.

        A cold server's first ``nav`` call built the facade (about 0.2 s of
        imports and tool construction, #1675). This task waits on the event
        loop, without blocking it, for the loader's load to end, then builds
        the facade on the event-loop thread, the thread every request runs on:
        the imports stay off the loader thread (P1), and the build is
        serialized with requests like any request's own build. By then the
        client has long had its ``tools/list`` answer; a request that arrives
        during the build waits for at most what it would have paid itself.
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # no event loop (direct calls in tests): nothing to warm
        self._facade_warm_task = loop.create_task(
            self._warm_facade_after_load(project_root)
        )

    async def _warm_facade_after_load(self, project_root: str | None) -> None:
        from ..resident import loader

        deadline = time.monotonic() + _FACADE_WARM_WAIT_SECONDS
        while not loader.wait(project_root, 0):
            if time.monotonic() >= deadline:
                return
            await asyncio.sleep(_FACADE_WARM_POLL_SECONDS)
        if project_root != self._project_root:
            return  # the root changed meanwhile; its own start warms it
        try:
            self.facade(_WARM_FACADE)
            validator = self.__dict__.get("input_validator")
            if validator is not None:
                validator.prepare(_WARM_FACADE)
        except Exception as e:  # noqa: BLE001 — the first call builds it instead
            _log_safely(logger.warning, "facade warm-up failed: %s", e)

    def set_project_path(self, project_path: str) -> None:
        """Set the project path for all components."""
        self.subscription_lifecycle.rebind_project(project_path)
        get_shared_cache().clear()
        # Keep the deferred-build root in sync so a not-yet-built registry is
        # constructed against the new path; already-built tools are rebound
        # below.
        self._project_root = project_path
        self.project_stats_resource.set_project_path(project_path)

        # ``self.tools`` builds the registry on demand if it was deferred.
        for tool in self.tools.values():
            tool.set_project_path(project_path)

        # G3: rebind the legacy direct-access inner instances too. They are not
        # in ``self._tools`` (which now holds only the 8 facades) but back the
        # ``read_partial_tool`` / ``table_format_tool`` bespoke paths + tests.
        # 未物化的别名稍后按新 _project_root 构建。
        for tool in self.__dict__.get("_legacy_alias_tools", []):
            tool.set_project_path(project_path)

        self.analysis_engine = get_analysis_engine(project_path)
        self.security_validator = SecurityValidator(project_path)
        self.start_resident()

        _log_safely(logger.info, "Set project path to: %s", project_path)

    def _validate_file_path_security(self, arguments: dict[str, Any]) -> None:
        """Pre-check file_path arguments for security violations."""
        if "file_path" not in arguments:
            return

        file_path = arguments["file_path"]
        _bm = getattr(self.security_validator, "boundary_manager", None)
        base_root = getattr(_bm, "project_root", None)
        _is_abs = PathClass(file_path).is_absolute()
        if not _is_abs and base_root:
            resolved_candidate = _resolve_relative_path(base_root, file_path)
        else:
            resolved_candidate = file_path

        shared_cache = get_shared_cache()
        cached = shared_cache.get_security_validation(
            resolved_candidate, project_root=base_root
        )
        _validate = self.security_validator.validate_file_path
        if cached is None:
            cached = _validate(resolved_candidate)
            shared_cache.set_security_validation(
                resolved_candidate, cached, project_root=base_root
            )

        if cached is None:
            return

        is_valid, error_msg = cached
        if is_valid:
            return

        raise ValueError(f"Invalid or unsafe file path: {error_msg or file_path}")

    def _handle_set_project_path(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """Handle the set_project_path tool call."""
        project_path = arguments.get("project_path")
        if not project_path or not isinstance(project_path, str):
            raise ValueError("project_path parameter is required and must be a string")
        if not PathClass(project_path).is_dir():
            _msg = "Project path does not exist: " + project_path
            raise ValueError(_msg)
        self.set_project_path(project_path)
        return {"status": "success", "project_root": project_path}

    async def _handle_extract_code_section(
        self, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        """Handle extract_code_section with batch/single mode support."""
        _tool = self.read_partial_tool
        if "requests" in arguments and arguments["requests"] is not None:
            return await _tool.execute(arguments)  # type: ignore[return-value]

        if "file_path" not in arguments or "start_line" not in arguments:
            raise ValueError("file_path and start_line parameters are required")

        _end_line = arguments.get("end_line")
        _start_col = arguments.get("start_column")
        _end_col = arguments.get("end_column")
        _fmt = arguments.get("format", "text")
        _out_file = arguments.get("output_file")
        _suppress = arguments.get("suppress_output", False)
        _out_fmt = arguments.get("output_format", "json")
        _allow_trunc = arguments.get("allow_truncate", False)
        _fail_fast = arguments.get("fail_fast", False)
        full_args = {
            "file_path": arguments["file_path"],
            "start_line": arguments["start_line"],
            "end_line": _end_line,
            "start_column": _start_col,
            "end_column": _end_col,
            "format": _fmt,
            "output_file": _out_file,
            "suppress_output": _suppress,
            "output_format": _out_fmt,
            "allow_truncate": _allow_trunc,
            "fail_fast": _fail_fast,
        }
        return await _tool.execute(full_args)  # type: ignore[return-value]

    # Public aliases for tool_registration.py companion module
    ensure_initialized = _ensure_initialized
    validate_file_path_security = _validate_file_path_security
    handle_set_project_path = _handle_set_project_path
    handle_extract_code_section = _handle_extract_code_section

    @property
    def tool_instances(self) -> list[Any]:
        """Public accessor for _tool_instances (builds the registry on demand)."""
        self._ensure_registry()
        return self._tool_instances  # type: ignore[return-value]

    @property
    def tools(self) -> dict[str, Any]:
        """Public accessor for _tools (builds the registry on demand)."""
        self._ensure_registry()
        return self._tools  # type: ignore[return-value]

    async def _run_server_loop(self, server: Server, options: Any) -> None:
        """Core stdio server I/O loop."""
        async with stdio_server() as (read_stream, write_stream):
            logger.info("Server running, waiting for requests...")
            await server.run(read_stream, write_stream, options)

    async def _run_with_navigation(self, server: Server, options: Any) -> None:
        """让 CLI 通道与本次标准输入输出会话同时退出，包括异常退出。"""
        from ..resident.navigation import Host

        self._navigation_host = Host()
        try:
            await self._run_server_loop(server, options)
        finally:
            self._navigation_host.close()
            self._navigation_host = None

    async def run(self) -> None:
        """Run the MCP server via stdio."""
        _log_err = logger.error
        _log_inf = logger.info
        primary_error: BaseException | None = None
        shutdown_error: Exception | None = None
        try:
            if not MCP_AVAILABLE:
                raise RuntimeError(
                    "MCP library not available. Please install mcp package."
                )
            server = self.create_server()
            options = build_initialization_options(
                self.name,
                self.version,
                InitializationOptions,
            )
            _log_safely(
                logger.info, "Starting MCP server: %s v%s", self.name, self.version
            )
            await self._run_with_navigation(server, options)
        except BaseException as e:
            _log_safely(_log_err, _MSG_SERVER_ERROR, e)
            primary_error = e
        finally:
            try:
                self._shutdown_application_watcher()
            except Exception as e:
                shutdown_error = e
                _log_safely(_log_err, "MCP watcher shutdown failed: %s", e)
            try:
                # RFC-0042：不再启动常驻加载，并在限定时间内等待在途加载。
                from ..resident.loader import shutdown as shutdown_resident

                shutdown_resident()
            except Exception as e:  # 常驻加载收尾失败不阻断停止
                _log_safely(_log_err, "resident loader shutdown failed: %s", e)
            try:
                # #1708：不再调度新的后台预构图，并在限定时间内等待在途构建。
                from ..call_graph_warm import shutdown as shutdown_graph_warm

                shutdown_graph_warm()
            except Exception as e:  # 预构图收尾失败不阻断停止
                _log_safely(_log_err, "call-graph warm shutdown failed: %s", e)
            _log_safely(_log_inf, _MSG_SHUTTING_DOWN)
        if primary_error is not None:
            raise primary_error
        if shutdown_error is not None:
            raise shutdown_error

    def _shutdown_application_watcher(self) -> None:
        """停止本应用已物化的 watcher，不触发延迟 registry 构造。"""
        if self._registry_built and self._tools is not None:
            index = self._tools.get("index")
        else:
            # #1675：只物化过单个门面时，index 门面可能已单独构建。
            index = self.__dict__.get("_facades", {}).get("index")
        if index is None:
            return
        cache = getattr(index, "action_map", {}).get("cache")
        if cache is not None:
            cache.shutdown_application_watcher()


def parse_mcp_args(args: list[str] | None = None) -> argparse.Namespace:
    """Parse command line arguments for MCP server."""
    parser = argparse.ArgumentParser(
        description="Tree-sitter Analyzer MCP Server",
    )

    parser.add_argument(
        "--project-root",
        help="Project root directory for security validation (auto-detected if not specified)",
    )

    return parser.parse_args(args)


async def main() -> None:
    """Main entry point for the MCP server."""
    try:
        _is_pytest = "pytest" in sys.argv[0]
        args = parse_mcp_args([] if _is_pytest else None)

        project_root = resolve_project_root(
            args.project_root,
            cwd_factory=PathClass.cwd,
            path_class=PathClass,
            detect_project_root_func=detect_project_root,
            logger=logger,
        )

        _log_safely(
            logger.info, "MCP server starting with project root: %s", project_root
        )

        # #1708：长驻服务器在发布刷新后立即为新版本构图（一次性进程不启用）。
        from ..call_graph_warm import enable as enable_graph_warm

        enable_graph_warm()
        # RFC-0042 P1：长驻服务器在 initialize 答复之后于后台加载常驻状态。
        from ..resident.loader import enable as enable_resident

        enable_resident()
        server = TreeSitterAnalyzerMCPServer(project_root)
        await server.run()

        # Exit successfully after server run completes
        sys.exit(0)
    except KeyboardInterrupt:
        _log_safely(logger.info, "Server stopped by user")
        sys.exit(0)
    except Exception as e:
        _log_safely(logger.error, "Server failed: %s", e)
        sys.exit(1)
    finally:
        _log_safely(logger.info, "MCP server shutdown complete")


def main_sync() -> None:
    """Synchronous entry point for setuptools scripts."""
    asyncio.run(main())


if __name__ == "__main__":
    main_sync()
