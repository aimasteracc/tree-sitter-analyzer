"""Tool handler registration for MCP server — extracted from server.py create_server."""

from collections.abc import Callable, Mapping
from typing import Any

try:
    from mcp.types import TextContent, Tool
except ImportError:
    TextContent = Any
    Tool = Any

from ...utils import setup_logger
from ..utils.schema_strictness import enforce_strict_params
from .error_recovery import (
    build_agent_friendly_error,
    ensure_canonical_error_envelope,
    ensure_canonical_success_envelope,
)

logger = setup_logger(__name__)

_SET_PROJECT_PATH_TOOL = {
    "name": "set_project_path",
    "description": "SMART Workflow 'Set' step (FIRST): Set the project root path for security boundaries. Call this before any other tool to ensure correct file resolution and security validation.",
    "inputSchema": {
        "type": "object",
        "properties": {
            "project_path": {
                "type": "string",
                "description": "Absolute path to the project root",
            }
        },
        "required": ["project_path"],
        "additionalProperties": False,
    },
}


def register_tools(server: Any, server_instance: Any) -> None:
    """Register tool list and call handlers on the MCP server."""
    # ``Tool`` is set to ``typing.Any`` as a sentinel when the optional `mcp`
    # package isn't importable. mypy can't see that identity check through
    # its narrowing because typing.Any has no fixed runtime identity.
    if Tool is Any:  # type: ignore[comparison-overlap]
        return

    @server.list_tools()  # type: ignore[untyped-decorator]
    async def handle_list_tools() -> list[Any]:
        """List all available tools."""
        _start_resident(server_instance)
        logger.info("Client requesting tools list")
        tools = [Tool(**d) for d in _facade_definitions(server_instance)]
        tools.append(Tool(**_SET_PROJECT_PATH_TOOL))
        logger.info(f"Returning {len(tools)} tools: {[t.name for t in tools]}")
        return tools

    # #1855: the SDK's per-call schema check runs once per schema here instead.
    call_tool, input_validator = call_tool_registration(server)
    server_instance.input_validator = input_validator

    @call_tool  # type: ignore[untyped-decorator]
    async def handle_call_tool(name: str, arguments: dict[str, Any]) -> list[Any]:
        if input_validator is not None:
            # Before anything else, as the SDK did; the SDK answers the raised
            # error with the same error result as its own validation.
            input_validator.validate(name, arguments)
        _start_resident(server_instance)
        try:
            server_instance.ensure_initialized()
            logger.info(f"MCP tool call: {name} with args: {list(arguments.keys())}")
            server_instance.validate_file_path_security(arguments)
            result = await _dispatch_tool(server_instance, name, arguments)
            # Central envelope normalization: tools that return their own
            # ``{success: False, ...}`` dicts (refactoring_suggestions,
            # read_partial, query) get the canonical
            # ``agent_summary``/``summary_line``/``error_type`` keys added here
            # — without losing any tool-specific fields they already set.
            if isinstance(result, dict) and result.get("success") is False:
                result = ensure_canonical_error_envelope(
                    name, result, arguments=arguments
                )
            elif isinstance(result, dict):
                # Finding 6: success-path normalization. Mirror
                # ``agent_summary.summary_line`` to top-level for tools
                # that build an agent_summary but never set summary_line
                # (FileHealth, ProjectHealth, RefactoringSuggestions, ...).
                # Idempotent — tools that already set ``summary_line`` keep
                # their value.
                result = ensure_canonical_success_envelope(
                    name, result, arguments=arguments
                )
            return [
                TextContent(
                    type="text",
                    text=_json_dumps(result),
                )
            ]
        except Exception as e:
            _safe_log_error(f"Tool call error for {name}: {e}")
            error_body = build_agent_friendly_error(name, e, arguments=arguments)
            return [
                TextContent(
                    type="text",
                    text=_json_dumps(error_body),
                )
            ]

    _mark_client_errors(server)


# 客户端把工具、动作或参数写错。业务失败（路径不存在）不在这里。
_CLIENT_CALL_MARKERS = (
    "Unknown tool:",
    " is required",
    "unknown action ",
    "unsupported arguments:",
)


def _client_call_error(text: str) -> bool:
    """失败信封的 error 字段才是客户端写错的调用。

    成功结果里的文件正文可能含有同样的词，不能拿整段文本做子串匹配。
    未知工具、未知动作、拼错的参数名都算。SDK 直接返回的校验句也算。
    """
    import json

    stripped = text.lstrip()
    if stripped.startswith("Input validation error:"):
        return True
    try:
        body = json.loads(text)
    except (json.JSONDecodeError, TypeError, ValueError):
        return False
    if not isinstance(body, dict) or body.get("success") is not False:
        return False
    error = body.get("error")
    if not isinstance(error, str):
        return False
    return any(marker in error for marker in _CLIENT_CALL_MARKERS)


def _mark_client_errors(server: Any) -> None:
    """#1976：未知工具和拼错的参数要让 MCP 的 isError 为真。

    SDK 在处理器正常返回内容时把 isError 固定为 false。路径不存在这类
    业务失败仍保持 false；只有失败信封的 error 字段写明客户端调用错误才翻成 true。
    """
    try:
        from mcp import types
    except ImportError:
        return
    handlers = getattr(server, "request_handlers", None)
    if not isinstance(handlers, dict) or types.CallToolRequest not in handlers:
        return
    original = handlers[types.CallToolRequest]

    async def handler(req: Any) -> Any:
        result = await original(req)
        root = getattr(result, "root", None)
        if root is not None and not getattr(root, "isError", False):
            text = ""
            content = getattr(root, "content", None) or []
            if content:
                text = getattr(content[0], "text", "") or ""
            if _client_call_error(text):
                root.isError = True
        return result

    handlers[types.CallToolRequest] = handler


def _start_resident(server_instance: Any) -> None:
    """RFC-0042 P1: idempotent loader start for SDKs without ``initialized`` hooks."""
    start = getattr(type(server_instance), "start_resident", None)
    if callable(start):
        server_instance.start_resident()


def _facade_definitions(server_instance: Any) -> list[dict[str, Any]]:
    """Facade definitions for ``tools/list``.

    The real server serves them from the source-fingerprint cache without
    building the ~100 inner tools (#1675); stand-ins that only expose
    ``tool_instances`` keep the original path.
    """
    if callable(getattr(type(server_instance), "tool_definitions", None)):
        definitions: list[dict[str, Any]] = server_instance.tool_definitions()
        return definitions
    return [t.get_tool_definition() for _, t in server_instance.tool_instances]


def _single_facade(server_instance: Any, name: str) -> Any | None:
    """The facade ``name`` built on its own (#1675), or None to fall through."""
    if callable(getattr(type(server_instance), "facade", None)):
        return server_instance.facade(name)
    return None


async def _dispatch_tool(
    server_instance: Any, name: str, arguments: dict[str, Any]
) -> Any:
    """Route a tool call to the appropriate handler.

    Wave C2 surface:
      1. ``set_project_path`` — standalone infra entry. It bypasses the
         ``BaseMCPTool.__init_subclass__`` strict-param wrapper, so the gate is
         applied explicitly here.
      2. The 8 facade names — direct ``facade.execute`` (the facade's own
         arg-projection + strict inner guards own correctness; F4/F5 bespoke
         routes like ``structure.read`` / ``search.content`` live inside the
         facades now, so the old server-level special cases are gone).
      3. Deprecated 1.x tool names — forwarded via the legacy shim (β / G2),
         which injects the ``deprecation`` envelope field + stderr warning.
    """
    from ..legacy_shim import dispatch_legacy, is_legacy_name

    if name == "set_project_path":
        schema = _SET_PROJECT_PATH_TOOL["inputSchema"]
        enforce_strict_params(
            name, schema if isinstance(schema, dict) else None, arguments
        )
        return server_instance.handle_set_project_path(arguments)
    facade = _single_facade(server_instance, name)
    if facade is not None:
        return await facade.execute(arguments)
    if name in server_instance.tools:
        return await server_instance.tools[name].execute(arguments)
    if is_legacy_name(name):
        return await dispatch_legacy(server_instance, name, arguments)
    raise ValueError(f"Unknown tool: {name}")


def _json_dumps(obj: Any) -> str:
    import json

    return json.dumps(obj, indent=2, ensure_ascii=False)


def _safe_log_error(msg: str) -> None:
    try:
        logger.error(msg)
    except (ValueError, OSError):
        pass


# The MCP SDK's ``tools/call`` argument validation, with the schema check done once.
#
# The low-level SDK server (``mcp`` 1.x) validates every call's arguments with
# ``jsonschema.validate(instance=arguments, schema=tool.inputSchema)``. That
# function first checks the *schema* against its metaschema, on every call: about
# 6 ms per ``nav`` call measured (#1855), more than the rest of the MCP layer.
#
# When the SDK allows it, the server registers its handler with
# ``validate_input=False`` and runs the same validation here, before the tool
# runs, with the schema check and the validator kept per schema object:
#
# * the same tool definition: the SDK's own ``_tool_cache``, which it fills (from
#   ``tools/list``) before it calls the handler, whatever ``validate_input`` is;
# * the same steps as ``jsonschema.validate``: ``validator_for``, ``check_schema``,
#   ``best_match(validator.iter_errors(arguments))``; a schema that fails its check
#   is checked again on the next call (only a passed check is kept);
# * the same answer: the SDK turns a ``ValidationError`` into an error result
#   ``"Input validation error: <message>"`` and any other exception into an error
#   result ``str(exc)``. :class:`InputValidationError` carries exactly that
#   message, so the SDK's catch-all produces the identical result.
#
# Any other SDK (no ``_tool_cache`` dict, or no ``validate_input`` keyword, e.g.
# the MCP 2.x adapter) keeps its own validation unchanged.

#: Validators kept at most (one per tool schema object; the server has 9 tools).
MAX_VALIDATORS = 64


class InputValidationError(Exception):
    """Arguments rejected by the tool's ``inputSchema`` (the SDK's message)."""


class ToolInputValidator:
    """Validates ``tools/call`` arguments against the SDK's cached tool definitions."""

    def __init__(self, tool_cache: Callable[[], Mapping[str, Any]]) -> None:
        #: Read on every call: the SDK refills its cache on each ``tools/list``.
        self._tool_cache = tool_cache
        #: ``id(schema)`` -> (schema, validator); the schema reference keeps the id unique.
        self._validators: dict[int, tuple[Any, Any]] = {}

    def _validator(self, schema: Any) -> Any:
        entry = self._validators.get(id(schema))
        if entry is not None and entry[0] is schema:
            return entry[1]
        from jsonschema.validators import validator_for

        cls = validator_for(schema)
        cls.check_schema(schema)  # raises SchemaError: nothing is kept
        validator = cls(schema)
        if len(self._validators) >= MAX_VALIDATORS:
            self._validators.clear()
        self._validators[id(schema)] = (schema, validator)
        return validator

    def validate(self, name: str, arguments: dict[str, Any]) -> None:
        """Raise :class:`InputValidationError` where the SDK would reject ``arguments``."""
        tool = self._tool_cache().get(name)
        if tool is None:
            return  # the SDK validates nothing for a tool it has not listed
        from jsonschema.exceptions import best_match

        error = best_match(self._validator(tool.inputSchema).iter_errors(arguments))
        if error is not None:
            raise InputValidationError(f"Input validation error: {error.message}")

    def prepare(self, name: str) -> None:
        """Check ``name``'s schema now, so its first call does not (best effort)."""
        tool = self._tool_cache().get(name)
        if tool is None:
            return
        try:
            self._validator(tool.inputSchema)
        except Exception:  # noqa: BLE001 — the call itself reports a bad schema
            return


def call_tool_registration(
    server: Any,
) -> tuple[Callable[[Any], Any], ToolInputValidator | None]:
    """The ``tools/call`` decorator, and the validator the handler must run (or None).

    ``None`` means the SDK validates, exactly as before.
    """
    if isinstance(getattr(server, "_tool_cache", None), dict):
        try:
            decorator = server.call_tool(validate_input=False)
        except TypeError:
            pass
        else:
            return decorator, ToolInputValidator(lambda: _sdk_tool_cache(server))
    return server.call_tool(), None


def _sdk_tool_cache(server: Any) -> Mapping[str, Any]:
    cache = getattr(server, "_tool_cache", None)
    return cache if isinstance(cache, dict) else {}
