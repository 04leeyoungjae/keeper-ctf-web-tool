#!/usr/bin/env python3
from __future__ import annotations

import argparse
import ast
import json
import re
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any


DEFAULT_METHODS = ["GET"]
SKIP_DIRS = {
    ".git", ".venv", "venv", "node_modules", "__pycache__", ".mypy_cache",
    "dist", "build", ".next"
}

PYTHON_FRAMEWORKS = {"flask"}
NODE_FRAMEWORKS = {"express", "nestjs"}


@dataclass
class RouteInfo:
    id: str
    service: str
    framework: str
    path: str | None
    methods: list[str]
    handler: str
    file: str
    line_start: int
    line_end: int
    path_params: list[str]
    inputs: dict[str, list[str]]
    auth: dict[str, Any]
    sinks: list[str]
    risk_tags: list[str]
    summary: str


def safe_read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="ignore")
    except Exception:
        return ""


def load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def iter_files(root: Path, suffixes: set[str]) -> list[Path]:
    files: list[Path] = []
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        if any(part in SKIP_DIRS for part in path.parts):
            continue
        if path.suffix.lower() in suffixes:
            files.append(path)
    return sorted(files)


def normalize_methods(methods: list[str]) -> list[str]:
    result = []
    for method in methods:
        upper = str(method).upper()
        if upper not in result:
            result.append(upper)
    return result or DEFAULT_METHODS[:]


def extract_path_params(path: str | None) -> list[str]:
    if not path:
        return []

    params = set()

    # Flask / FastAPI style
    for p in re.findall(r"<(?:[^:<>]+:)?([^<>]+)>", path):
        params.add(p)

    # NestJS / Express style
    for p in re.findall(r":([A-Za-z_][A-Za-z0-9_]*)", path):
        params.add(p)

    # {id}
    for p in re.findall(r"\{([A-Za-z_][A-Za-z0-9_]*)\}", path):
        params.add(p)

    return sorted(params)


def add_unique(mapping: dict[str, list[str]], key: str, value: str) -> None:
    if value and value not in mapping[key]:
        mapping[key].append(value)


def merge_paths(prefix: str | None, suffix: str | None) -> str | None:
    if not prefix and not suffix:
        return None
    if not prefix:
        return suffix
    if not suffix:
        return prefix

    p = prefix.rstrip("/")
    s = suffix.lstrip("/")

    if not p:
        return f"/{s}" if not s.startswith("/") else s
    return f"{p}/{s}"


# =========================
# Python / Flask parsing
# =========================

def extract_constant_str(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def extract_string_list(node: ast.AST) -> list[str]:
    if not isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return []
    values: list[str] = []
    for elt in node.elts:
        s = extract_constant_str(elt)
        if s is not None:
            values.append(s)
    return values


def get_full_attr_name(node: ast.AST) -> str | None:
    parts: list[str] = []
    current = node

    while isinstance(current, ast.Attribute):
        parts.append(current.attr)
        current = current.value

    if isinstance(current, ast.Name):
        parts.append(current.id)
        return ".".join(reversed(parts))

    return None


def is_flask_route_decorator(dec: ast.AST) -> bool:
    if not isinstance(dec, ast.Call):
        return False
    full_name = get_full_attr_name(dec.func)
    return full_name is not None and full_name.endswith(".route")


def parse_flask_route_decorator(dec: ast.Call) -> dict[str, Any] | None:
    if not is_flask_route_decorator(dec):
        return None

    path: str | None = None
    methods = DEFAULT_METHODS[:]

    if dec.args:
        path = extract_constant_str(dec.args[0])

    for kw in dec.keywords:
        if kw.arg == "rule":
            rule = extract_constant_str(kw.value)
            if rule is not None:
                path = rule
        elif kw.arg == "methods":
            parsed = extract_string_list(kw.value)
            if parsed:
                methods = parsed

    return {
        "path": path,
        "methods": normalize_methods(methods),
    }


def get_call_string_arg(call: ast.Call, index: int = 0) -> str | None:
    if len(call.args) <= index:
        return None
    return extract_constant_str(call.args[index])


def match_request_source(call: ast.Call) -> tuple[str, str | None] | None:
    full_name = get_full_attr_name(call.func)
    if full_name is None:
        return None

    candidates = {
        "request.args.get": "query",
        "request.form.get": "form",
        "request.cookies.get": "cookies",
        "request.headers.get": "headers",
        "request.values.get": "query",
        "request.json.get": "json",
    }

    if full_name in candidates:
        name = get_call_string_arg(call, 0)
        return candidates[full_name], name

    if full_name == "request.get_json":
        return "json", "__body__"

    return None


def match_subscript_request_source(node: ast.Subscript) -> tuple[str, str | None] | None:
    container = get_full_attr_name(node.value)
    if container is None:
        return None

    candidates = {
        "request.args": "query",
        "request.form": "form",
        "request.cookies": "cookies",
        "request.headers": "headers",
        "request.json": "json",
        "session": "cookies",
    }

    if container not in candidates:
        return None

    key = None
    slice_node = node.slice
    if isinstance(slice_node, ast.Constant) and isinstance(slice_node.value, str):
        key = slice_node.value

    return candidates[container], key


def collect_py_inputs(fn_node: ast.FunctionDef | ast.AsyncFunctionDef) -> dict[str, list[str]]:
    inputs: dict[str, list[str]] = {
        "query": [],
        "form": [],
        "json": [],
        "cookies": [],
        "headers": [],
    }

    for node in ast.walk(fn_node):
        if isinstance(node, ast.Call):
            matched = match_request_source(node)
            if matched:
                category, name = matched
                if name:
                    add_unique(inputs, category, name)
        elif isinstance(node, ast.Subscript):
            matched = match_subscript_request_source(node)
            if matched:
                category, name = matched
                if name:
                    add_unique(inputs, category, name)

    return inputs


def collect_py_auth_signals(fn_node: ast.FunctionDef | ast.AsyncFunctionDef) -> list[str]:
    signals: list[str] = []

    def add(signal: str) -> None:
        if signal not in signals:
            signals.append(signal)

    for node in ast.walk(fn_node):
        if isinstance(node, ast.Call):
            full_name = get_full_attr_name(node.func)
            if full_name == "request.cookies.get":
                arg = get_call_string_arg(node, 0)
                if arg in {"username", "role", "admin", "session", "auth"}:
                    add("cookie_auth_signal")
            elif full_name == "session.get":
                add("session_auth_signal")
            elif full_name == "jwt.decode":
                add("jwt_auth_signal")

        elif isinstance(node, ast.Compare):
            compared_values = []
            for item in [node.left] + node.comparators:
                if isinstance(item, ast.Constant) and isinstance(item.value, str):
                    compared_values.append(item.value)
            if "admin" in compared_values:
                add("admin_gate_signal")

    decorator_names = [get_full_attr_name(dec) for dec in fn_node.decorator_list]
    for name in decorator_names:
        if name and "login_required" in name:
            add("login_required_decorator_signal")

    return signals


def collect_py_sinks(fn_node: ast.FunctionDef | ast.AsyncFunctionDef) -> list[str]:
    sinks: list[str] = []

    sink_map = {
        "render_template_string": "template_render_raw",
        "jinja2.Template": "template_render_raw",
        "os.system": "command_exec",
        "subprocess.run": "command_exec",
        "subprocess.Popen": "command_exec",
        "subprocess.call": "command_exec",
        "eval": "dangerous_eval",
        "exec": "dangerous_eval",
        "open": "file_access",
        "requests.get": "outbound_http",
        "requests.post": "outbound_http",
        "requests.request": "outbound_http",
        "httpx.get": "outbound_http",
        "httpx.post": "outbound_http",
        "httpx.request": "outbound_http",
        "redirect": "redirect_response",
    }

    for node in ast.walk(fn_node):
        if isinstance(node, ast.Call):
            full_name = get_full_attr_name(node.func)
            if full_name in sink_map and sink_map[full_name] not in sinks:
                sinks.append(sink_map[full_name])

    return sinks


def parse_flask_routes_from_file(py_file: Path, root: Path, service: str, route_id_start: int) -> tuple[list[RouteInfo], int]:
    source = safe_read_text(py_file)
    if not source.strip():
        return [], route_id_start

    try:
        tree = ast.parse(source, filename=str(py_file))
    except SyntaxError:
        return [], route_id_start

    routes: list[RouteInfo] = []
    route_counter = route_id_start

    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue

        for dec in node.decorator_list:
            if not isinstance(dec, ast.Call):
                continue

            parsed = parse_flask_route_decorator(dec)
            if not parsed:
                continue

            inputs = collect_py_inputs(node)
            auth_signals = collect_py_auth_signals(node)
            sinks = collect_py_sinks(node)
            risk_tags = tag_risks(
                path=parsed["path"],
                methods=parsed["methods"],
                inputs=inputs,
                auth_signals=auth_signals,
                sinks=sinks,
            )

            route = RouteInfo(
                id=f"route_{route_counter}",
                service=service,
                framework="flask",
                path=parsed["path"],
                methods=parsed["methods"],
                handler=node.name,
                file=str(py_file.relative_to(root)),
                line_start=getattr(node, "lineno", 0),
                line_end=getattr(node, "end_lineno", getattr(node, "lineno", 0)),
                path_params=extract_path_params(parsed["path"]),
                inputs=inputs,
                auth={
                    "required": any(
                        s in auth_signals
                        for s in ["login_required_decorator_signal", "session_auth_signal", "jwt_auth_signal"]
                    ),
                    "signals": auth_signals,
                },
                sinks=sinks,
                risk_tags=risk_tags,
                summary="",
            )
            route.summary = build_summary(
                path=route.path,
                methods=route.methods,
                inputs=route.inputs,
                auth_signals=route.auth["signals"],
                sinks=route.sinks,
                risk_tags=route.risk_tags,
            )
            routes.append(route)
            route_counter += 1

    return routes, route_counter


# =========================
# Node / Express / NestJS parsing
# =========================

HTTP_METHODS = {
    "get": "GET",
    "post": "POST",
    "put": "PUT",
    "delete": "DELETE",
    "patch": "PATCH",
    "options": "OPTIONS",
    "head": "HEAD",
    "all": "ALL",
}


def collect_node_inputs(text: str) -> dict[str, list[str]]:
    inputs: dict[str, list[str]] = {
        "query": [],
        "form": [],
        "json": [],
        "cookies": [],
        "headers": [],
    }

    patterns = [
        (r"\breq\.query\.([A-Za-z_][A-Za-z0-9_]*)", "query"),
        (r"\breq\.body\.([A-Za-z_][A-Za-z0-9_]*)", "json"),
        (r"\breq\.cookies\.([A-Za-z_][A-Za-z0-9_]*)", "cookies"),
        (r"\breq\.headers(?:\[['\"]([A-Za-z0-9\-_]+)['\"]\]|\.(\w+))", "headers"),
        (r"\breq\.params\.([A-Za-z_][A-Za-z0-9_]*)", "query"),
    ]

    for pattern, category in patterns:
        for m in re.finditer(pattern, text):
            name = None
            if m.groups():
                for g in m.groups():
                    if g:
                        name = g
                        break
            if name:
                add_unique(inputs, category, name)

    # Nest decorators
    decorator_patterns = [
        (r"@Query\(\s*['\"]([^'\"]+)['\"]\s*\)", "query"),
        (r"@Body\(\s*['\"]([^'\"]+)['\"]\s*\)", "json"),
        (r"@Headers\(\s*['\"]([^'\"]+)['\"]\s*\)", "headers"),
        (r"@Param\(\s*['\"]([^'\"]+)['\"]\s*\)", "query"),
    ]
    for pattern, category in decorator_patterns:
        for m in re.finditer(pattern, text):
            add_unique(inputs, category, m.group(1))

    return inputs


def collect_node_auth_signals(text: str) -> list[str]:
    signals: list[str] = []

    def add(x: str) -> None:
        if x not in signals:
            signals.append(x)

    auth_patterns = [
        (r"\breq\.cookies\.(username|role|admin|session|auth)\b", "cookie_auth_signal"),
        (r"\breq\.session\b", "session_auth_signal"),
        (r"\bjwt\.verify\b|\bJwtService\b|\b@nestjs/jwt\b", "jwt_auth_signal"),
        (r"\badmin\b", "admin_gate_signal"),
        (r"@UseGuards\(", "guard_auth_signal"),
        (r"AuthGuard", "guard_auth_signal"),
    ]

    for pattern, label in auth_patterns:
        if re.search(pattern, text, flags=re.IGNORECASE):
            add(label)

    return signals


def collect_node_sinks(text: str) -> list[str]:
    sinks: list[str] = []

    sink_patterns = [
        (r"res\.render\(", "template_render"),
        (r"exec\(", "command_exec"),
        (r"execSync\(", "command_exec"),
        (r"spawn\(", "command_exec"),
        (r"axios\.(get|post|request)\(", "outbound_http"),
        (r"fetch\(", "outbound_http"),
        (r"http\.request\(", "outbound_http"),
        (r"https\.request\(", "outbound_http"),
        (r"res\.redirect\(", "redirect_response"),
        (r"fs\.(readFile|writeFile|readFileSync|writeFileSync)\(", "file_access"),
        (r"puppeteer", "headless_browser"),
    ]

    for pattern, label in sink_patterns:
        if re.search(pattern, text, flags=re.IGNORECASE):
            if label not in sinks:
                sinks.append(label)

    return sinks


def get_service_name(root: Path, file_path: Path) -> str:
    rel = file_path.relative_to(root)
    if len(rel.parts) > 1:
        return rel.parts[0]
    return "root"


def parse_express_routes_from_file(js_file: Path, root: Path, service: str, route_id_start: int) -> tuple[list[RouteInfo], int]:
    text = safe_read_text(js_file)
    if not text.strip():
        return [], route_id_start

    routes: list[RouteInfo] = []
    route_counter = route_id_start
    lines = text.splitlines()

    route_pattern = re.compile(
        r"""(?P<obj>\b(?:app|router)\b)\.(?P<method>get|post|put|delete|patch|options|head|all)\s*\(\s*['"](?P<path>[^'"]+)['"]""",
        re.IGNORECASE,
    )

    for lineno, line in enumerate(lines, start=1):
        m = route_pattern.search(line)
        if not m:
            continue

        method = HTTP_METHODS.get(m.group("method").lower(), "GET")
        path = m.group("path")
        handler = f"{m.group('obj')}.{m.group('method')}"

        snippet = "\n".join(lines[max(0, lineno - 1): min(len(lines), lineno + 20)])
        inputs = collect_node_inputs(snippet)
        auth_signals = collect_node_auth_signals(snippet)
        sinks = collect_node_sinks(snippet)
        risk_tags = tag_risks(
            path=path,
            methods=[method],
            inputs=inputs,
            auth_signals=auth_signals,
            sinks=sinks,
        )

        route = RouteInfo(
            id=f"route_{route_counter}",
            service=service,
            framework="express",
            path=path,
            methods=[method],
            handler=handler,
            file=str(js_file.relative_to(root)),
            line_start=lineno,
            line_end=min(lineno + 20, len(lines)),
            path_params=extract_path_params(path),
            inputs=inputs,
            auth={
                "required": any(
                    s in auth_signals
                    for s in ["session_auth_signal", "jwt_auth_signal", "guard_auth_signal"]
                ),
                "signals": auth_signals,
            },
            sinks=sinks,
            risk_tags=risk_tags,
            summary="",
        )
        route.summary = build_summary(
            path=route.path,
            methods=route.methods,
            inputs=route.inputs,
            auth_signals=route.auth["signals"],
            sinks=route.sinks,
            risk_tags=route.risk_tags,
        )
        routes.append(route)
        route_counter += 1

    return routes, route_counter


def parse_nest_controller_prefix(text: str) -> str | None:
    m = re.search(r"@Controller\(\s*['\"]([^'\"]*)['\"]\s*\)", text)
    if m:
        prefix = m.group(1)
        if not prefix.startswith("/"):
            prefix = "/" + prefix if prefix else ""
        return prefix or "/"
    m2 = re.search(r"@Controller\(\s*\)", text)
    if m2:
        return "/"
    return None


def parse_nest_routes_from_file(ts_file: Path, root: Path, service: str, route_id_start: int) -> tuple[list[RouteInfo], int]:
    text = safe_read_text(ts_file)
    if not text.strip():
        return [], route_id_start

    if "@Controller" not in text:
        return [], route_id_start

    controller_prefix = parse_nest_controller_prefix(text)
    routes: list[RouteInfo] = []
    route_counter = route_id_start
    lines = text.splitlines()

    decorator_pattern = re.compile(
        r"@(Get|Post|Put|Delete|Patch|Options|Head|All)\(\s*(?:['\"]([^'\"]*)['\"])?\s*\)"
    )

    current_method_decorator: tuple[str, str | None, int] | None = None

    for idx, line in enumerate(lines, start=1):
        dec_match = decorator_pattern.search(line)
        if dec_match:
            method = HTTP_METHODS.get(dec_match.group(1).lower(), "GET")
            subpath = dec_match.group(2) or ""
            current_method_decorator = (method, subpath, idx)
            continue

        if current_method_decorator:
            fn_match = re.search(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*\(", line)
            if fn_match and "constructor(" not in line:
                method, subpath, dec_line = current_method_decorator
                full_path = merge_paths(controller_prefix, subpath if subpath else "/")
                snippet = "\n".join(lines[dec_line - 1: min(len(lines), dec_line + 25)])

                inputs = collect_node_inputs(snippet)
                auth_signals = collect_node_auth_signals(snippet)
                sinks = collect_node_sinks(snippet)
                risk_tags = tag_risks(
                    path=full_path,
                    methods=[method],
                    inputs=inputs,
                    auth_signals=auth_signals,
                    sinks=sinks,
                )

                route = RouteInfo(
                    id=f"route_{route_counter}",
                    service=service,
                    framework="nestjs",
                    path=full_path,
                    methods=[method],
                    handler=fn_match.group(1),
                    file=str(ts_file.relative_to(root)),
                    line_start=dec_line,
                    line_end=min(dec_line + 25, len(lines)),
                    path_params=extract_path_params(full_path),
                    inputs=inputs,
                    auth={
                        "required": any(
                            s in auth_signals
                            for s in ["session_auth_signal", "jwt_auth_signal", "guard_auth_signal"]
                        ),
                        "signals": auth_signals,
                    },
                    sinks=sinks,
                    risk_tags=risk_tags,
                    summary="",
                )
                route.summary = build_summary(
                    path=route.path,
                    methods=route.methods,
                    inputs=route.inputs,
                    auth_signals=route.auth["signals"],
                    sinks=route.sinks,
                    risk_tags=route.risk_tags,
                )
                routes.append(route)
                route_counter += 1
                current_method_decorator = None

    return routes, route_counter


# =========================
# Shared risk / summary
# =========================

def tag_risks(
    path: str | None,
    methods: list[str],
    inputs: dict[str, list[str]],
    auth_signals: list[str],
    sinks: list[str],
) -> list[str]:
    tags: list[str] = []

    def add(tag: str) -> None:
        if tag not in tags:
            tags.append(tag)

    if path:
        lowered = path.lower()
        if any(x in lowered for x in ["/login", "/signin", "/auth"]):
            add("login_surface")
        if any(x in lowered for x in ["/admin", "/flag", "/debug", "/internal"]):
            add("sensitive_route")
        if any(x in lowered for x in ["/upload", "/import"]):
            add("upload_surface")
        if any(x in lowered for x in ["/report", "/visit", "/fetch", "/proxy", "/url"]):
            add("url_interaction_surface")

    if "cookie_auth_signal" in auth_signals and "admin_gate_signal" in auth_signals:
        add("auth_bypass_candidate")

    if "outbound_http" in sinks:
        add("ssrf_candidate")

    if "template_render_raw" in sinks or "template_render" in sinks:
        add("ssti_candidate")

    if "command_exec" in sinks:
        add("command_injection_candidate")

    if "redirect_response" in sinks and inputs["query"]:
        add("open_redirect_candidate")

    if "headless_browser" in sinks:
        add("admin_bot_candidate")

    if any(method in {"POST", "PUT", "PATCH", "DELETE"} for method in methods):
        add("state_change_surface")

    if inputs["json"]:
        add("json_api_surface")

    if inputs["cookies"]:
        add("cookie_input_surface")

    return tags


def build_summary(
    path: str | None,
    methods: list[str],
    inputs: dict[str, list[str]],
    auth_signals: list[str],
    sinks: list[str],
    risk_tags: list[str],
) -> str:
    parts: list[str] = []
    method_str = "/".join(methods)
    parts.append(f"{method_str} {path or '<unknown>'}")

    input_parts = []
    for category, names in inputs.items():
        if names:
            input_parts.append(f"{category}={','.join(names)}")
    if input_parts:
        parts.append("inputs: " + "; ".join(input_parts))

    if auth_signals:
        parts.append("auth: " + ", ".join(auth_signals))

    if sinks:
        parts.append("sinks: " + ", ".join(sinks))

    if risk_tags:
        parts.append("risks: " + ", ".join(risk_tags))

    return " | ".join(parts)


# =========================
# Framework / service helpers
# =========================

def framework_from_stack(stack: dict[str, Any]) -> str | None:
    framework = stack.get("framework")
    if isinstance(framework, str):
        fw = framework.lower()
        if fw in {"flask", "express", "fastapi", "nestjs"}:
            return fw

    # evidence 기반 보정
    evidence = stack.get("evidence", {})
    evidence_blob = json.dumps(evidence, ensure_ascii=False).lower()
    if "@nestjs/core" in evidence_blob or "@nestjs/common" in evidence_blob or "@nestjs/platform-express" in evidence_blob:
        return "nestjs"

    return None


def detect_services_from_stack(root: Path, stack: dict[str, Any]) -> list[dict[str, str]]:
    services: list[dict[str, str]] = []
    evidence = stack.get("evidence", {})

    service_names = set()
    for k in evidence.keys():
        parts = Path(k).parts
        # challenge/MEMO/app/... 형태 대응
        if len(parts) >= 3:
            for name in ("app", "bot", "nginx", "db"):
                if name in parts:
                    service_names.add(name)

    for service in sorted(service_names):
        service_path = None
        for candidate in root.rglob(service):
            if candidate.is_dir():
                service_path = candidate
                break
        if service_path:
            services.append({"name": service, "path": str(service_path)})

    if not services:
        services.append({"name": "root", "path": str(root)})

    return services


# =========================
# Main
# =========================

def main() -> int:
    parser = argparse.ArgumentParser(description="Extract routes from web challenge source")
    parser.add_argument("--target", required=True, help="Target source directory")
    parser.add_argument("--stack", required=True, help="Path to stack_detect.json")
    parser.add_argument("--output", required=True, help="Path to output routes.json")
    args = parser.parse_args()

    target = Path(args.target)
    stack_path = Path(args.stack)
    output = Path(args.output)

    if not target.exists():
        print(f"[!] target path not found: {target}")
        return 1

    if not stack_path.exists():
        print(f"[!] stack json not found: {stack_path}")
        return 1

    stack = load_json(stack_path)
    framework = framework_from_stack(stack)

    all_routes: list[RouteInfo] = []
    route_counter = 0

    services = detect_services_from_stack(target, stack)

    if framework in PYTHON_FRAMEWORKS:
        for service in services:
            service_name = service["name"]
            service_path = Path(service["path"])
            py_files = iter_files(service_path, {".py"})
            for py_file in py_files:
                routes, route_counter = parse_flask_routes_from_file(py_file, target, service_name, route_counter)
                all_routes.extend(routes)

    elif framework in NODE_FRAMEWORKS or framework == "express":
        for service in services:
            service_name = service["name"]
            service_path = Path(service["path"])
            node_files = iter_files(service_path, {".js", ".ts"})

            for node_file in node_files:
                text = safe_read_text(node_file).lower()

                # NestJS 우선
                if "@controller" in text or "@nestjs/" in text:
                    routes, route_counter = parse_nest_routes_from_file(node_file, target, service_name, route_counter)
                    all_routes.extend(routes)

                # Express도 병행 추출
                routes, route_counter = parse_express_routes_from_file(node_file, target, service_name, route_counter)
                all_routes.extend(routes)

    else:
        result = {
            "framework": framework,
            "supported": False,
            "message": f"framework '{framework}' is not supported in this draft",
            "services": services,
            "routes": [],
        }
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"[+] wrote empty result for unsupported framework to {output}")
        return 0

    result = {
        "framework": framework,
        "supported": True,
        "service_count": len(services),
        "route_count": len(all_routes),
        "services": services,
        "routes": [asdict(route) for route in all_routes],
    }

    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"[+] wrote {len(all_routes)} routes to {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
