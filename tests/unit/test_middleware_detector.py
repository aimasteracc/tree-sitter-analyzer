#!/usr/bin/env python3
"""Tests for middleware_detector and detect_middleware MCP tool."""

import textwrap
from pathlib import Path

import pytest

from tree_sitter_analyzer.mcp.tools.middleware_detector_tool import (
    MiddlewareDetectorTool,
)
from tree_sitter_analyzer.middleware_detector import (
    MiddlewareDetector,
    MiddlewareInfo,
)

_PROJECT_ROOT = str(Path(__file__).resolve().parent.parent.parent)
_FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "middleware"


@pytest.fixture(autouse=True)
def _setup_fixtures(tmp_path):
    _FIXTURES.mkdir(parents=True, exist_ok=True)


def _write_fixture(tmp_path, rel_path: str, content: str) -> str:
    p = tmp_path / rel_path
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(textwrap.dedent(content))
    return str(p)


@pytest.fixture
def tool():
    return MiddlewareDetectorTool(_PROJECT_ROOT)


class TestMiddlewareInfo:
    def test_to_dict_roundtrip(self):
        mw = MiddlewareInfo(
            http_method="*",
            url_pattern="/api/*",
            middleware_name="auth_check",
            middleware_type="use_middleware",
            file_path="app.js",
            line_number=10,
            framework="express",
            language="javascript",
            extra={"order": 1},
        )
        d = mw.to_dict()
        assert d["middleware_name"] == "auth_check"
        assert d["framework"] == "express"
        assert d["order"] == 1


class TestFlaskMiddleware:
    def test_before_request(self, tmp_path):
        _write_fixture(
            tmp_path,
            "app.py",
            """\
            from flask import Flask
            app = Flask(__name__)

            @app.before_request
            def check_auth():
                pass
        """,
        )
        det = MiddlewareDetector(str(tmp_path))
        mws = det.detect_all()
        assert len(mws) == 1
        assert mws[0].middleware_name == "check_auth"
        assert mws[0].middleware_type == "before_request"
        assert mws[0].framework == "flask"

    def test_after_request(self, tmp_path):
        _write_fixture(
            tmp_path,
            "app.py",
            """\
            from flask import Flask
            app = Flask(__name__)

            @app.after_request
            def log_response(response):
                return response
        """,
        )
        det = MiddlewareDetector(str(tmp_path))
        mws = det.detect_all()
        assert len(mws) == 1
        assert mws[0].middleware_type == "after_request"

    def test_errorhandler(self, tmp_path):
        _write_fixture(
            tmp_path,
            "app.py",
            """\
            from flask import Flask
            app = Flask(__name__)

            @app.errorhandler(404)
            def not_found(e):
                return "Not found", 404
        """,
        )
        det = MiddlewareDetector(str(tmp_path))
        mws = det.detect_all()
        assert len(mws) == 1
        assert mws[0].middleware_type == "errorhandler"
        assert mws[0].extra.get("status_code") == "404"


class TestDjangoMiddleware:
    def test_settings_middleware(self, tmp_path):
        _write_fixture(
            tmp_path,
            "settings.py",
            """\
            MIDDLEWARE = [
                'django.middleware.security.SecurityMiddleware',
                'django.middleware.common.CommonMiddleware',
                'django.middleware.csrf.CsrfViewMiddleware',
            ]
        """,
        )
        det = MiddlewareDetector(str(tmp_path))
        mws = det.detect_all()
        assert len(mws) == 3
        names = [m.middleware_name for m in mws]
        assert "SecurityMiddleware" in names
        assert "CsrfViewMiddleware" in names
        assert all(m.framework == "django" for m in mws)


class TestFastAPIMiddleware:
    def test_middleware_decorator(self, tmp_path):
        _write_fixture(
            tmp_path,
            "main.py",
            """\
            from fastapi import FastAPI
            app = FastAPI()

            @app.middleware("http")
            async def add_timing(request, call_next):
                response = await call_next(request)
                return response
        """,
        )
        det = MiddlewareDetector(str(tmp_path))
        mws = det.detect_all()
        assert len(mws) == 1
        assert mws[0].middleware_name == "add_timing"
        assert mws[0].middleware_type == "middleware"
        assert mws[0].framework == "fastapi"


class TestExpressMiddleware:
    def test_app_use_with_path(self, tmp_path):
        _write_fixture(
            tmp_path,
            "app.js",
            """\
            const express = require('express');
            const app = express();

            app.use('/api', authMiddleware);
            app.use(logger());
        """,
        )
        det = MiddlewareDetector(str(tmp_path))
        mws = det.detect_all()
        assert len(mws) == 2
        with_path = [m for m in mws if m.url_pattern == "/api"]
        assert len(with_path) == 1
        assert with_path[0].middleware_name == "authMiddleware"
        assert mws[1].middleware_name == "logger()"

    def test_router_use(self, tmp_path):
        _write_fixture(
            tmp_path,
            "routes.js",
            """\
            const router = require('express').Router();
            router.use(corsMiddleware);
        """,
        )
        det = MiddlewareDetector(str(tmp_path))
        mws = det.detect_all()
        assert len(mws) == 1
        assert mws[0].middleware_name == "corsMiddleware"


class TestSummary:
    def test_summary(self, tmp_path):
        _write_fixture(
            tmp_path,
            "app.py",
            """\
            from flask import Flask
            app = Flask(__name__)

            @app.before_request
            def auth():
                pass

            @app.after_request
            def log(resp):
                return resp
        """,
        )
        det = MiddlewareDetector(str(tmp_path))
        s = det.summary()
        assert s["total_middlewares"] == 2
        assert s["by_framework"]["flask"] == 2
        assert s["by_type"]["before_request"] == 1


class TestLookup:
    def test_lookup_by_url_prefix(self, tmp_path):
        _write_fixture(
            tmp_path,
            "app.js",
            """\
            const app = require('express')();
            app.use('/api', apiAuth);
            app.use('/web', webAuth);
        """,
        )
        det = MiddlewareDetector(str(tmp_path))
        mws = det.lookup_by_url_prefix("/api")
        assert len(mws) == 1
        assert mws[0].middleware_name == "apiAuth"


class TestSpringInterceptorRegistration:
    def test_add_interceptor_new_is_a_handler_interceptor(self, tmp_path):
        # Trial #1988：框架类不在项目内时，注册点仍应被看见。
        _write_fixture(
            tmp_path,
            "src/main/java/p/WebConfiguration.java",
            """\
            package p;

            public class WebConfiguration implements WebMvcConfigurer {
                @Override
                public void addInterceptors(InterceptorRegistry registry) {
                    registry.addInterceptor(new LocaleChangeInterceptor());
                }
            }
            """,
        )
        mws = MiddlewareDetector(str(tmp_path)).detect_all()
        assert [
            (mw.middleware_name, mw.middleware_type, mw.framework) for mw in mws
        ] == [("LocaleChangeInterceptor", "handler_interceptor", "spring")]
        assert mws[0].line_number == 6

    def test_handler_interceptor_implementation_stays_visible(self, tmp_path):
        _write_fixture(
            tmp_path,
            "src/main/java/p/AuditInterceptor.java",
            """\
            package p;

            public class AuditInterceptor implements HandlerInterceptor {
                public boolean preHandle() { return true; }
            }
            """,
        )
        mws = MiddlewareDetector(str(tmp_path)).detect_all()
        assert [mw.middleware_name for mw in mws] == ["AuditInterceptor"]
        assert mws[0].middleware_type == "handler_interceptor"


class TestSourceWalk:
    def test_excludes_hidden_work_dirs(self, tmp_path):
        _write_fixture(
            tmp_path,
            ".benchmark-repos/express/app.js",
            """\
            const app = require('express')();
            app.use('/leak', hiddenMiddleware);
        """,
        )
        _write_fixture(
            tmp_path,
            "app.js",
            """\
            const app = require('express')();
            app.use('/api', visibleMiddleware);
        """,
        )
        mws = MiddlewareDetector(str(tmp_path)).detect_all()
        assert [mw.middleware_name for mw in mws] == ["visibleMiddleware"]


class TestMiddlewareDetectorTool:
    def test_tool_definition(self, tool):
        defn = tool.get_tool_definition()
        assert defn["name"] == "detect_middleware"
        assert "middleware" in defn["description"].lower()

    def test_validate_arguments(self, tool):
        assert tool.validate_arguments({})

    @pytest.mark.asyncio
    @pytest.mark.slow  # 10s+ on slow CI — excluded from matrix, run via nightly perf
    @pytest.mark.slow_ok  # Whole-repo middleware scan intentionally crosses 5s cold.
    async def test_execute_all(self, tool):
        result = await tool.execute({"mode": "all", "output_format": "json"})
        assert result["success"] is True
        assert "middlewares" in result
        assert "middleware_count" in result

    @pytest.mark.asyncio
    @pytest.mark.slow  # 10s+ on slow CI — excluded from matrix, run via nightly perf
    @pytest.mark.slow_ok  # Whole-repo middleware scan intentionally crosses 5s cold.
    async def test_execute_summary(self, tool):
        result = await tool.execute({"mode": "summary", "output_format": "json"})
        assert result["success"] is True
        assert "total_middlewares" in result
        assert "by_framework" in result

    @pytest.mark.asyncio
    @pytest.mark.slow  # 10s+ on slow CI — excluded from matrix, run via nightly perf
    @pytest.mark.slow_ok  # Whole-repo middleware scan intentionally crosses 5s cold.
    async def test_execute_toon_format(self, tool):
        result = await tool.execute({"mode": "all", "output_format": "toon"})
        assert result["success"] is True

    @pytest.mark.asyncio
    async def test_no_project_root_raises(self):
        t = MiddlewareDetectorTool(None)
        with pytest.raises(ValueError, match="Project root not set"):
            await t.execute({"mode": "all"})

    def test_project_root_change_resets_cache(self, tool):
        tool._get_detector()
        assert tool._detector is not None
        tool._on_project_root_changed(None)
        assert tool._detector is None


class TestSpringInterceptorRegistryScope:
    # 本 PR（#2034）的 Codex 评审：注册点与非 Spring 的同名方法、泛型实参要分开。

    def test_add_interceptor_on_another_builder_is_not_spring(self, tmp_path):
        # OkHttp 的 Builder 也叫 addInterceptor；没有 InterceptorRegistry 就不是 Spring 注册点。
        _write_fixture(
            tmp_path,
            "src/main/java/p/ClientConfig.java",
            """\
            package p;

            public class ClientConfig {
                OkHttpClient build() {
                    return new OkHttpClient.Builder()
                        .addInterceptor(new HttpLoggingInterceptor())
                        .build();
                }
            }
            """,
        )
        mws = MiddlewareDetector(str(tmp_path)).detect_all()
        assert [mw.middleware_name for mw in mws] == []

    def test_generic_type_argument_is_not_an_implemented_interface(self, tmp_path):
        # implements Supplier<Filter>：Filter 只是类型实参，FilterSupplier 不是 servlet 过滤器。
        _write_fixture(
            tmp_path,
            "src/main/java/p/FilterSupplier.java",
            """\
            package p;

            class FilterSupplier implements Supplier<Filter>, Comparable<FilterSupplier> {}
            """,
        )
        mws = MiddlewareDetector(str(tmp_path)).detect_all()
        assert [mw.middleware_name for mw in mws] == []

    def test_fully_qualified_interface_is_still_recognized(self, tmp_path):
        # 限定名（org.springframework...HandlerInterceptor）要整段保留，再按简单名匹配。
        _write_fixture(
            tmp_path,
            "src/main/java/p/LoggingInterceptor.java",
            """\
            package p;

            class LoggingInterceptor implements org.springframework.web.servlet.HandlerInterceptor {}
            """,
        )
        mws = MiddlewareDetector(str(tmp_path)).detect_all()
        assert [mw.middleware_name for mw in mws] == ["LoggingInterceptor"]
        assert mws[0].middleware_type == "handler_interceptor"

    def test_registry_typed_local_variable_is_a_registration_point(self, tmp_path):
        # InterceptorRegistry 类型的局部变量同样是注册点，不能因为收紧接收者而漏掉。
        _write_fixture(
            tmp_path,
            "src/main/java/p/RegistryConfig.java",
            """\
            package p;

            public class RegistryConfig {
                public InterceptorRegistry registry() {
                    InterceptorRegistry registry = new InterceptorRegistry();
                    int retries = 0;
                    registry.addInterceptor(new AuditInterceptor());
                    return registry;
                }
            }
            """,
        )
        mws = MiddlewareDetector(str(tmp_path)).detect_all()
        assert [(mw.middleware_name, mw.middleware_type) for mw in mws] == [
            ("AuditInterceptor", "handler_interceptor")
        ]


class TestSpringInterceptorRegistrationShapes:
    """本 PR（#2034）的 Codex 评审后续：注册点的各种接收者与实参形状。"""

    def _names(self, tmp_path, body: str) -> list[str]:
        _write_fixture(
            tmp_path,
            "src/main/java/p/Shapes.java",
            "package p;\npublic class Shapes {\n" + textwrap.dedent(body) + "}\n",
        )
        return [
            mw.middleware_name for mw in MiddlewareDetector(str(tmp_path)).detect_all()
        ]

    def test_bare_call_without_receiver_is_not_a_registration(self, tmp_path):
        assert (
            self._names(
                tmp_path,
                """
                void go(InterceptorRegistry registry) {
                    addInterceptor(new AuditInterceptor());
                }
                """,
            )
            == []
        )

    def test_this_receiver_is_not_a_registry_variable(self, tmp_path):
        assert (
            self._names(
                tmp_path,
                """
                void go(InterceptorRegistry registry) {
                    this.addInterceptor(new AuditInterceptor());
                }
                """,
            )
            == []
        )

    def test_existing_instance_argument_is_not_a_new_registration(self, tmp_path):
        assert (
            self._names(
                tmp_path,
                """
                void go(InterceptorRegistry registry, AuditInterceptor audit) {
                    registry.addInterceptor(audit);
                }
                """,
            )
            == []
        )

    def test_local_new_passed_to_registry_is_registered(self, tmp_path):
        # Issue #1988：Petclinic 先构造局部变量，再 registry.addInterceptor(interceptor)。
        assert self._names(
            tmp_path,
            """
            void addInterceptors(InterceptorRegistry registry) {
                LocaleChangeInterceptor interceptor = new LocaleChangeInterceptor();
                interceptor.setParamName("lang");
                registry.addInterceptor(interceptor);
            }
            """,
        ) == ["LocaleChangeInterceptor"]

    def test_fully_qualified_new_is_reported_by_simple_name(self, tmp_path):
        assert self._names(
            tmp_path,
            """
            void go(InterceptorRegistry registry) {
                registry.addInterceptor(
                    new org.springframework.web.servlet.i18n.LocaleChangeInterceptor());
            }
            """,
        ) == ["LocaleChangeInterceptor"]

    def test_abstract_registry_method_without_body_finds_nothing(self, tmp_path):
        assert (
            self._names(
                tmp_path,
                """
                abstract void addInterceptors(InterceptorRegistry registry);
                """,
            )
            == []
        )

    def test_primitive_parameter_is_not_a_registry(self, tmp_path):
        assert self._names(
            tmp_path,
            """
            void go(int count, InterceptorRegistry registry) {
                registry.addInterceptor(new AuditInterceptor());
            }
            """,
        ) == ["AuditInterceptor"]


def test_python_scan_parses_only_possible_hooks_and_settings(tmp_path, monkeypatch):
    """用解析次数约束开销，用实际语法树排除注释和字符串。"""
    _write_fixture(tmp_path, "other.py", "@cache\ndef x(): pass\nMIDDLEWARE = []\n")
    _write_fixture(tmp_path, "settings.py", "DEBUG = True\n")
    _write_fixture(tmp_path, "base.py", 'MIDDLEWARE = ["pkg.Auth"]\n')
    _write_fixture(
        tmp_path, "docs.py", '# @app.after_request\ns = "@x.before_request"\n'
    )
    _write_fixture(
        tmp_path, "api.py", '@app.middleware("http")\nasync def log(): pass\n'
    )
    _write_fixture(tmp_path, "web.py", "@app . before_request\ndef check(): pass\n")
    detector = MiddlewareDetector(str(tmp_path))
    parsed = []
    parse = detector._parser.parse_code

    def counted(source_code, language, filename=None):
        parsed.append(Path(filename).name)
        return parse(source_code, language, filename=filename)

    monkeypatch.setattr(detector._parser, "parse_code", counted)
    found = detector.detect_all()
    assert sorted(m.middleware_name for m in found) == ["Auth", "check", "log"]
    assert sorted(parsed) == ["api.py", "base.py", "docs.py", "web.py"]


@pytest.mark.asyncio
async def test_same_tool_observes_updated_added_and_deleted_files(tmp_path):
    import os

    tool = MiddlewareDetectorTool(str(tmp_path))
    path = Path(
        _write_fixture(tmp_path, "app.py", "@app.after_request\ndef old(): pass\n")
    )
    stamp = path.stat()
    assert (await tool.execute({}))["middlewares"][0]["middleware_name"] == "old"
    path.write_text("@app.after_request\ndef new(): pass\n")
    os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    assert (await tool.execute({}))["middlewares"][0]["middleware_name"] == "new"
    _write_fixture(tmp_path, "extra.py", "@app.before_request\ndef added(): pass\n")
    assert (await tool.execute({"mode": "summary"}))["total_middlewares"] == 2
    path.unlink()
    assert (await tool.execute({}))["middleware_count"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["all", "summary", "lookup"])
async def test_framework_applies_before_reporting(tmp_path, mode):
    _write_fixture(tmp_path, "web.py", "@app.after_request\ndef finish(): pass\n")
    _write_fixture(
        tmp_path, "api.py", '@app.middleware("http")\nasync def log(): pass\n'
    )
    tool = MiddlewareDetectorTool(str(tmp_path))
    result = await tool.execute({"mode": mode, "framework": "flask", "url_prefix": "/"})
    if mode == "summary":
        assert result["by_framework"] == {"flask": 1}
        assert result["by_type"] == {"after_request": 1}
        assert result["total_middlewares"] == result["file_count"] == 1
    else:
        assert [m["middleware_name"] for m in result["middlewares"]] == ["finish"]
    assert (await tool.execute({"mode": "summary"}))["total_middlewares"] == 2


def test_missing_python_file_remains_an_empty_result(tmp_path):
    detector = MiddlewareDetector(str(tmp_path))
    assert detector.detect_file(str(tmp_path / "deleted.py")) == []


def test_unavailable_python_parser_preserves_empty_result(tmp_path, monkeypatch):
    path = _write_fixture(tmp_path, "app.py", "@app.after_request\ndef x(): pass\n")
    detector = MiddlewareDetector(str(tmp_path))
    monkeypatch.setattr(detector._parser, "is_language_supported", lambda _: False)
    assert detector.detect_file(path) == []
