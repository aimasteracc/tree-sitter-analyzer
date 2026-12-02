"""Tests for web framework route detection: Express and Spring Boot."""

from __future__ import annotations

from pathlib import Path

from tests.unit.conftest import _write
from tree_sitter_analyzer.route_detector import RouteDetector

# ---------------------------------------------------------------------------
# Express
# ---------------------------------------------------------------------------


class TestExpressDetection:
    def test_detect_express_routes(self, express_project: Path):
        routes = RouteDetector(str(express_project)).detect_all()
        assert len(routes) == 3
        methods = sorted(r.http_method for r in routes)
        assert methods == ["DELETE", "GET", "POST"]

    def test_express_framework_label(self, express_project: Path):
        routes = RouteDetector(str(express_project)).detect_all()
        assert all(r.framework == "express" for r in routes)
        assert all(r.language == "javascript" for r in routes)


# ---------------------------------------------------------------------------
# Finding 3: Express receiver-name filter (round-16b dogfood)
# ---------------------------------------------------------------------------


class TestExpressReceiverFilter:
    """``X.post('/x', ...)`` must not match unless X is an Express receiver."""

    def test_client_http_call_is_not_a_route(self, tmp_path: Path):
        """Custom apiClient.post('/save', ...) is a client call, not a route.

        Reproduces round-16b finding 3: round-15 RouteDetector reported
        2 Express routes from a file that doesn't even import express and
        whose ``.post(...)`` calls were against a custom ``apiClient``
        object — a common pattern in vanilla JS.
        """
        _write(
            tmp_path,
            "client.js",
            """\
const API_BASE = 'https://api.example.com';
const apiClient = {
    async post(endpoint, data) {
        return fetch(API_BASE + endpoint, {method: 'POST', body: JSON.stringify(data)});
    },
    async get(endpoint) {
        return fetch(API_BASE + endpoint);
    },
};

async function handleAction(action, element) {
    switch (action) {
        case 'save':
            await apiClient.post('/save', {data: 'example'});
            break;
        case 'delete':
            await apiClient.post('/delete', {id: element.dataset.id});
            break;
    }
}
""",
        )
        routes = RouteDetector(str(tmp_path)).detect_all()
        assert routes == [], (
            f"Finding 3: apiClient.post('/...') falsely matched as route — got {len(routes)}"
        )

    def test_express_routes_still_match_with_router_receiver(self, tmp_path: Path):
        """userRouter.post(...) with require('express') still detected."""
        _write(
            tmp_path,
            "routes.js",
            """\
const express = require('express');
const userRouter = express.Router();
userRouter.get('/users', listUsers);
userRouter.post('/users', createUser);
""",
        )
        routes = RouteDetector(str(tmp_path)).detect_all()
        assert len(routes) == 2, (
            "Custom <name>Router receivers must still match when file "
            f"imports express. Got {len(routes)} routes."
        )

    def test_app_post_without_express_import_is_skipped(self, tmp_path: Path):
        """app.post(...) is ignored unless the file imports express.

        Defends against random ``app`` namespaces in non-Express code
        (e.g. Electron's ``app``) producing false positives.
        """
        _write(
            tmp_path,
            "electron-main.js",
            """\
const { app } = require('electron');
app.post('/some-channel', () => {});
""",
        )
        routes = RouteDetector(str(tmp_path)).detect_all()
        assert routes == [], (
            f"Finding 3: non-express `app.post()` matched anyway — got {len(routes)}"
        )

    def test_es_module_express_import_still_detected(self, tmp_path: Path):
        """from 'express' should also count as an express import."""
        _write(
            tmp_path,
            "app.js",
            """\
import express from 'express';
const app = express();
app.get('/health', (req, res) => res.send('ok'));
""",
        )
        routes = RouteDetector(str(tmp_path)).detect_all()
        assert len(routes) == 1
        assert routes[0].url_pattern == "/health"


# ---------------------------------------------------------------------------
# Spring Boot
# ---------------------------------------------------------------------------


class TestSpringDetection:
    def test_detect_spring_routes(self, spring_project: Path):
        routes = RouteDetector(str(spring_project)).detect_all()
        assert len(routes) >= 2  # GetMapping + PostMapping  # ratchet: nondeterministic
        methods = {r.http_method for r in routes}
        assert "GET" in methods
        assert "POST" in methods

    def test_spring_framework_label(self, spring_project: Path):
        routes = RouteDetector(str(spring_project)).detect_all()
        assert all(r.framework == "spring" for r in routes)
        assert all(r.language == "java" for r in routes)


# Issue #2001: Spring MVC 类级前缀、数组注解值、处理器名。


_PET_CONTROLLER = """\
package p;
import org.springframework.stereotype.Controller;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestMapping;

@Controller
@RequestMapping("/owners/{ownerId}")
public class PetController {
    @GetMapping("/pets/new")
    public String initCreationForm() { return "pets/createOrUpdatePetForm"; }
    @PostMapping("/pets/new")
    public String processCreationForm() { return "redirect:/owners/{ownerId}"; }
}
"""

_VET_CONTROLLER = """\
package p;
import org.springframework.stereotype.Controller;
import org.springframework.web.bind.annotation.GetMapping;

@Controller
public class VetController {
    @GetMapping({ "/vets" })
    public String showResourcesVetList() { return "vets/vetList"; }
}
"""


def _write_spring_repro(tmp_path: Path) -> Path:
    """写入 Issue #2001 的两个控制器。"""
    _write(tmp_path, "src/main/java/p/PetController.java", _PET_CONTROLLER)
    _write(tmp_path, "src/main/java/p/VetController.java", _VET_CONTROLLER)
    return tmp_path


def _spring_repro_routes(tmp_path: Path):
    root = _write_spring_repro(tmp_path)
    return RouteDetector(str(root)).detect_all()


class TestSpringClassPrefix:
    def test_repro_emits_exactly_three_routes(self, tmp_path: Path):
        # Issue #2001: 两个控制器恰好 3 条路由，不能多出类级伪路由。
        routes = _spring_repro_routes(tmp_path)
        assert len(routes) == 3

    def test_class_request_mapping_is_not_a_route(self, tmp_path: Path):
        # Issue #2001: 类级 @RequestMapping("/owners/{ownerId}") 不是独立的 GET。
        routes = _spring_repro_routes(tmp_path)
        assert [r.url_pattern for r in routes].count("/owners/{ownerId}") == 0

    def test_get_mapping_prefixed_with_class_path(self, tmp_path: Path):
        # Issue #2001: 方法路径必须带上类级前缀。
        routes = _spring_repro_routes(tmp_path)
        gets = [
            r
            for r in routes
            if r.file_path.endswith("PetController.java") and r.http_method == "GET"
        ]
        assert len(gets) == 1
        assert gets[0].url_pattern == "/owners/{ownerId}/pets/new"

    def test_post_mapping_prefixed_with_class_path(self, tmp_path: Path):
        # Issue #2001: POST 同样拼接类级前缀。
        routes = _spring_repro_routes(tmp_path)
        posts = [r for r in routes if r.http_method == "POST"]
        assert len(posts) == 1
        assert posts[0].url_pattern == "/owners/{ownerId}/pets/new"

    def test_array_get_mapping_keeps_string_value(self, tmp_path: Path):
        # Issue #2001: @GetMapping({ "/vets" }) 的 url_pattern 不能是空串。
        routes = _spring_repro_routes(tmp_path)
        vets = [r for r in routes if r.file_path.endswith("VetController.java")]
        assert len(vets) == 1
        assert vets[0].http_method == "GET"
        assert vets[0].url_pattern == "/vets"

    def test_get_handler_name_is_method_name(self, tmp_path: Path):
        # Issue #2001: handler_name 是方法名，不是 <unknown>。
        routes = _spring_repro_routes(tmp_path)
        gets = [
            r
            for r in routes
            if r.url_pattern == "/owners/{ownerId}/pets/new" and r.http_method == "GET"
        ]
        assert len(gets) == 1
        assert gets[0].handler_name == "initCreationForm"

    def test_post_handler_name_is_method_name(self, tmp_path: Path):
        # Issue #2001: POST 处理器名取方法名。
        routes = _spring_repro_routes(tmp_path)
        posts = [r for r in routes if r.http_method == "POST"]
        assert len(posts) == 1
        assert posts[0].handler_name == "processCreationForm"

    def test_array_mapping_handler_name_is_method_name(self, tmp_path: Path):
        # Issue #2001: 数组形式注解同样带上方法名。
        routes = _spring_repro_routes(tmp_path)
        vets = [r for r in routes if r.url_pattern == "/vets"]
        assert len(vets) == 1
        assert vets[0].handler_name == "showResourcesVetList"

    def test_lookup_composed_pet_path(self, tmp_path: Path):
        # Issue #2001: lookup 必须命中这条 URL。GET 和 POST 都注册了它。
        root = _write_spring_repro(tmp_path)
        matches = RouteDetector(str(root)).lookup_handler("/owners/{ownerId}/pets/new")
        assert sorted(r.http_method for r in matches) == ["GET", "POST"]

    def test_produces_string_is_not_a_url_pattern(self, tmp_path: Path):
        # Issue #2001: 数组和 value 里的路径要保留，produces 不能变成路由。
        _write(
            tmp_path,
            "VetController.java",
            """\
package p;
import org.springframework.web.bind.annotation.GetMapping;

public class VetController {
    @GetMapping(value = { "/vets" }, produces = "application/json")
    public String showResourcesVetList() { return "vets/vetList"; }
}
""",
        )
        routes = RouteDetector(str(tmp_path)).detect_all()
        assert len(routes) == 1
        assert routes[0].url_pattern == "/vets"
