"""Static, AST, FastAPI RBAC/OpenAPI, and SQLAlchemy ORM audit gates."""

from __future__ import annotations

import ast
import re
import subprocess
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from tests.harness.config import (
    ALLOWED_APP_ITEMS,
    ALLOWED_ROOT_DIRS,
    ALLOWED_ROOT_FILES,
    ALLOWED_SCHEMAS_ROOT_FILES,
    ALLOWED_SCHEMAS_SUBDIRS,
    ALLOWED_SCRIPT_ROOT_FILES,
    ALLOWED_SCRIPT_SUBDIRS,
    ALLOWED_SERVICES_ROOT_FILES,
    ALLOWED_SERVICES_SUBDIRS,
    ALLOWED_TEST_SUBDIRS,
    AUTH_DEPENDENCY_NAMES,
    BE_ROOT,
    EXPLICIT_PUBLIC_ROUTES,
    MODELS_WITHOUT_ID_PK_ALLOWLIST,
    MODELS_WITHOUT_SOFT_DELETE_ALLOWLIST,
    REVERSE_LAYER_IMPORT_ALLOWLIST,
    ROUTER_DIRECT_DB_RATCHET,
    ROUTERS_WITHOUT_WRAPPER_ALLOWLIST,
)

SNAKE_CASE_RE = re.compile(r"^[a-z][a-z0-9_]*$")

SECRET_PATTERNS = [
    ("Stripe live secret", re.compile(r"sk_live_[0-9a-zA-Z]{16,}")),
    ("Google/Gemini API key", re.compile(r"AIza[0-9A-Za-z_\-]{35}")),
    ("OpenAI secret key", re.compile(r"sk-(?:proj|live)-[A-Za-z0-9_\-]{20,}")),
    ("AWS Access Key ID", re.compile(r"AKIA[0-9A-Z]{16}")),
    ("Private key block", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----")),
]

LAYER_RANK = {"models", "schemas", "repositories", "services", "routers"}


@dataclass
class AuditGateResult:
    name: str
    passed: bool
    duration_ms: float
    checks_run: int = 0
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def audit_structure_and_hygiene(be_root: Path = BE_ROOT) -> AuditGateResult:
    """Verify root directory cleanliness, layer layout, packages, naming, and .gitignore."""
    started = time.perf_counter()
    errors: list[str] = []
    warnings: list[str] = []
    checks = 0

    # 1. Root hygiene
    for entry in sorted(be_root.iterdir(), key=lambda p: p.name.lower()):
        checks += 1
        if entry.is_dir():
            if entry.name not in ALLOWED_ROOT_DIRS:
                errors.append(f"Unexpected root directory: {entry.name}/")
        else:
            if entry.name not in ALLOWED_ROOT_FILES:
                errors.append(f"Unexpected root file: {entry.name}")

    # 2. app/ layout
    app_dir = be_root / "app"
    for entry in sorted(app_dir.iterdir(), key=lambda p: p.name.lower()):
        checks += 1
        if entry.name not in ALLOWED_APP_ITEMS:
            errors.append(f"Unexpected entry in app/: {entry.name}")

    # 2b. app/services/ domain subfolder enforcement
    services_dir = app_dir / "services"
    for entry in sorted(services_dir.iterdir(), key=lambda p: p.name.lower()):
        checks += 1
        if entry.is_dir():
            if entry.name not in ALLOWED_SERVICES_SUBDIRS:
                errors.append(f"Unexpected directory in app/services/: {entry.name}/")
        else:
            if entry.name not in ALLOWED_SERVICES_ROOT_FILES:
                errors.append(f"Loose service file outside domain folder in app/services/: {entry.name}")

    # 2c. app/schemas/ domain subfolder enforcement
    schemas_dir = app_dir / "schemas"
    for entry in sorted(schemas_dir.iterdir(), key=lambda p: p.name.lower()):
        checks += 1
        if entry.is_dir():
            if entry.name not in ALLOWED_SCHEMAS_SUBDIRS:
                errors.append(f"Unexpected directory in app/schemas/: {entry.name}/")
        else:
            if entry.name not in ALLOWED_SCHEMAS_ROOT_FILES:
                errors.append(f"Loose schema file outside domain folder in app/schemas/: {entry.name}")

    # 3. scripts/ layout
    scripts_dir = be_root / "scripts"
    for entry in sorted(scripts_dir.iterdir(), key=lambda p: p.name.lower()):
        checks += 1
        if entry.is_dir():
            if entry.name not in ALLOWED_SCRIPT_SUBDIRS:
                errors.append(f"Unexpected subdirectory in scripts/: {entry.name}/")
        else:
            if entry.name not in ALLOWED_SCRIPT_ROOT_FILES:
                errors.append(f"Loose file in scripts/ root (move to category subdir): {entry.name}")

    # 4. tests/ layout
    tests_dir = be_root / "tests"
    for entry in sorted(tests_dir.iterdir(), key=lambda p: p.name.lower()):
        checks += 1
        if entry.is_dir():
            if entry.name not in ALLOWED_TEST_SUBDIRS:
                errors.append(f"Unexpected subdirectory in tests/: {entry.name}/")
        else:
            if entry.name not in {"__init__.py", "conftest.py"}:
                errors.append(f"Loose file in tests/ root (move to tests/unit/ or tests/e2e/): {entry.name}")

    # 5. Missing __init__.py in Python packages
    for base in (app_dir, tests_dir):
        for py_dir in sorted({p.parent for p in base.rglob("*.py")}):
            checks += 1
            if "__pycache__" in py_dir.parts or py_dir == base / "templates":
                continue
            if not (py_dir / "__init__.py").exists():
                rel = py_dir.relative_to(be_root).as_posix()
                errors.append(f"Missing __init__.py in package: {rel}/")

    # 6. snake_case filename rule
    py_count = 0
    for folder_name in ("app", "scripts", "tests"):
        for py_file in sorted((be_root / folder_name).rglob("*.py")):
            if py_file.name == "__init__.py" or "__pycache__" in py_file.parts:
                continue
            py_count += 1
            checks += 1
            if not SNAKE_CASE_RE.match(py_file.stem):
                rel = py_file.relative_to(be_root).as_posix()
                errors.append(f"Non-snake_case Python filename: {rel}")

    # 7. .gitignore baseline
    checks += 1
    gitignore_path = be_root / ".gitignore"
    if not gitignore_path.exists():
        errors.append("Missing .gitignore file at backend root")
    else:
        gi_lines = {
            line.strip()
            for line in gitignore_path.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        }
        for required_rule in (".env", "artifacts/", "media/*", "!media/fonts/"):
            if required_rule not in gi_lines:
                errors.append(f".gitignore missing required rule: {required_rule}")

    duration_ms = round((time.perf_counter() - started) * 1000.0, 2)
    return AuditGateResult(
        name="Structure & Hygiene Audit",
        passed=len(errors) == 0,
        duration_ms=duration_ms,
        checks_run=checks,
        errors=errors,
        warnings=warnings,
        metrics={"python_files_checked": py_count},
    )


def audit_ast_layering_and_safety(be_root: Path = BE_ROOT) -> AuditGateResult:
    """Verify layer boundaries, router direct-DB ratchets, script main guards, and secret hygiene."""
    started = time.perf_counter()
    errors: list[str] = []
    warnings: list[str] = []
    checks = 0
    reverse_imports_debt = 0
    router_db_total = 0

    app_dir = be_root / "app"

    # 1. Layer import direction & syntax check under app/
    for py_file in sorted(app_dir.rglob("*.py")):
        if "__pycache__" in py_file.parts:
            continue
        checks += 1
        rel = py_file.relative_to(be_root).as_posix()
        src = py_file.read_text(encoding="utf-8")
        try:
            tree = ast.parse(src, filename=rel)
        except SyntaxError as exc:
            errors.append(f"SyntaxError in {rel}: {exc}")
            continue

        rel_to_app = py_file.relative_to(app_dir)
        src_layer = rel_to_app.parts[0] if len(rel_to_app.parts) >= 2 else None
        if src_layer in LAYER_RANK:
            for node in ast.walk(tree):
                modules: list[str] = []
                if isinstance(node, ast.ImportFrom) and node.module:
                    modules.append(node.module)
                elif isinstance(node, ast.Import):
                    modules.extend(alias.name for alias in node.names)

                for mod in modules:
                    if not mod.startswith("app."):
                        continue
                    parts = mod.split(".")
                    if len(parts) < 2 or parts[1] not in LAYER_RANK:
                        continue
                    tgt_layer = parts[1]
                    is_reverse = (
                        (src_layer == "models" and tgt_layer in {"repositories", "services", "routers"})
                        or (src_layer == "schemas" and tgt_layer in {"services", "routers"})
                        or (src_layer == "repositories" and tgt_layer in {"services", "routers"})
                        or (src_layer == "services" and tgt_layer == "routers")
                    )
                    if is_reverse:
                        if (rel, mod) in REVERSE_LAYER_IMPORT_ALLOWLIST:
                            reverse_imports_debt += 1
                            warnings.append(f"Legacy reverse layer import: {rel} -> {mod}")
                        else:
                            errors.append(f"Forbidden reverse layer import: {rel} -> {mod}")

    # 2. Router direct DB query ratchet & ResponseWrapperRoute check
    routers_dir = app_dir / "routers"
    for router_file in sorted(routers_dir.glob("*.py")):
        if router_file.name == "__init__.py":
            continue
        checks += 1
        src = router_file.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=str(router_file))

        direct_calls = 0
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr in {"query", "execute"}:
                    if isinstance(node.func.value, ast.Name) and node.func.value.id in {"db", "session"}:
                        direct_calls += 1

        router_db_total += direct_calls
        ceiling = ROUTER_DIRECT_DB_RATCHET.get(router_file.name, 0)
        if direct_calls > ceiling:
            errors.append(
                f"Router {router_file.name} exceeded direct DB call ratchet ({direct_calls} > {ceiling})"
            )
        elif direct_calls > 0 and router_file.name != "generic_crud.py":
            warnings.append(
                f"Legacy direct DB calls in app/routers/{router_file.name}: {direct_calls} (ratchet={ceiling})"
            )

        if router_file.name != "generator.py":
            has_wrapper = "ResponseWrapperRoute" in src or "create_crud_router" in src
            if not has_wrapper:
                if router_file.name in ROUTERS_WITHOUT_WRAPPER_ALLOWLIST:
                    warnings.append(f"Router omits ResponseWrapperRoute (allowlisted debt): {router_file.name}")
                else:
                    errors.append(f"New router must use ResponseWrapperRoute: app/routers/{router_file.name}")

    # 3. Top-level side-effect guard in scripts/**/*.py and tests/e2e/*.py
    for pattern_root in (be_root / "scripts", be_root / "tests" / "e2e"):
        for py_file in sorted(pattern_root.rglob("*.py")):
            if py_file.name == "__init__.py" or "__pycache__" in py_file.parts:
                continue
            checks += 1
            rel = py_file.relative_to(be_root).as_posix()
            src = py_file.read_text(encoding="utf-8")
            tree = ast.parse(src, filename=rel)
            for stmt in tree.body:
                if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Import, ast.ImportFrom)):
                    continue
                if isinstance(stmt, ast.If):
                    test = stmt.test
                    if (
                        isinstance(test, ast.Compare)
                        and isinstance(test.left, ast.Name)
                        and test.left.id == "__name__"
                    ):
                        continue
                for node in ast.walk(stmt):
                    if isinstance(node, ast.Call):
                        call_name = ast.unparse(node.func)
                        if any(
                            bad in call_name
                            for bad in ("SessionLocal", "AsyncSessionLocal", "requests.", "asyncio.run")
                        ):
                            errors.append(
                                f"Top-level side-effect call '{call_name}' outside main guard in {rel}:{stmt.lineno}"
                            )

    # 4. Secret literal scan + ensure .env not tracked by git
    for folder_name in ("app", "scripts", "tests"):
        for py_file in sorted((be_root / folder_name).rglob("*.py")):
            if "__pycache__" in py_file.parts:
                continue
            checks += 1
            rel = py_file.relative_to(be_root).as_posix()
            src = py_file.read_text(encoding="utf-8")
            for label, rx in SECRET_PATTERNS:
                if rx.search(src):
                    errors.append(f"Hardcoded secret pattern ({label}) detected in {rel}")

    if (be_root / ".git").exists():
        checks += 1
        proc = subprocess.run(
            ["git", "ls-files", ".env"],
            cwd=str(be_root),
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            errors.append(".env must never be tracked by git")

    # 5. Internal app.* import resolution check across app/, scripts/, tests/
    init_has_code_cache: dict[Path, bool] = {}

    def _resolve_app_module(dotted: str) -> Path | None:
        rel_parts = dotted.split(".")
        candidate_dir = be_root.joinpath(*rel_parts)
        init_file = candidate_dir / "__init__.py"
        if init_file.exists():
            return init_file
        py_file = be_root.joinpath(*rel_parts[:-1]) / f"{rel_parts[-1]}.py"
        if py_file.exists():
            return py_file
        return None

    def _package_has_exports(init_file: Path) -> bool:
        if init_file in init_has_code_cache:
            return init_has_code_cache[init_file]
        pkg_tree = ast.parse(init_file.read_text(encoding="utf-8"), filename=str(init_file))
        has_code = any(
            not (
                isinstance(stmt, ast.Expr)
                and isinstance(stmt.value, ast.Constant)
                and isinstance(stmt.value.value, str)
            )
            for stmt in pkg_tree.body
        )
        init_has_code_cache[init_file] = has_code
        return has_code

    unresolved_imports = 0
    for folder_name in ("app", "scripts", "tests"):
        for py_file in sorted((be_root / folder_name).rglob("*.py")):
            if "__pycache__" in py_file.parts:
                continue
            rel = py_file.relative_to(be_root).as_posix()
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=rel)
            rel_pkg_parts = list(py_file.relative_to(be_root).parent.parts)
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name == "app" or alias.name.startswith("app."):
                            checks += 1
                            if _resolve_app_module(alias.name) is None:
                                unresolved_imports += 1
                                errors.append(f"Unresolved import in {rel}:{node.lineno}: import {alias.name}")
                elif isinstance(node, ast.ImportFrom):
                    target_mod = node.module or ""
                    if node.level > 0:
                        if len(rel_pkg_parts) < node.level:
                            continue
                        base_parts = rel_pkg_parts[: len(rel_pkg_parts) - node.level + 1]
                        if not base_parts or base_parts[0] != "app":
                            continue
                        target_mod = ".".join(base_parts + ([target_mod] if target_mod else []))
                    if target_mod == "app" or target_mod.startswith("app."):
                        checks += 1
                        resolved = _resolve_app_module(target_mod)
                        if resolved is None:
                            unresolved_imports += 1
                            errors.append(f"Unresolved import in {rel}:{node.lineno}: from {target_mod} import ...")
                        elif resolved.name == "__init__.py" and not _package_has_exports(resolved):
                            for alias in node.names:
                                if alias.name == "*":
                                    continue
                                checks += 1
                                sub_mod = f"{target_mod}.{alias.name}"
                                if _resolve_app_module(sub_mod) is None:
                                    unresolved_imports += 1
                                    errors.append(
                                        f"Unresolved submodule import in {rel}:{node.lineno}: from {target_mod} import {alias.name}"
                                    )

    duration_ms = round((time.perf_counter() - started) * 1000.0, 2)
    return AuditGateResult(
        name="AST Layering & Safety Audit",
        passed=len(errors) == 0,
        duration_ms=duration_ms,
        checks_run=checks,
        errors=errors,
        warnings=warnings,
        metrics={
            "legacy_reverse_imports": reverse_imports_debt,
            "router_direct_db_calls_total": router_db_total,
            "unresolved_internal_imports": unresolved_imports,
        },
    )


def _collect_dep_names(dependant: Any) -> set[str]:
    names: set[str] = set()
    if dependant is None:
        return names
    call = getattr(dependant, "call", None)
    if call is not None:
        names.add(getattr(call, "__name__", str(call)))
    for sub in getattr(dependant, "dependencies", []) or []:
        names |= _collect_dep_names(sub)
    return names


def audit_routes_rbac_and_openapi() -> tuple[AuditGateResult, list[dict[str, Any]], dict[str, Any]]:
    """Inspect all FastAPI routes, OpenAPI schema, RBAC dependencies, and error envelopes."""
    started = time.perf_counter()
    errors: list[str] = []
    warnings: list[str] = []
    checks = 0
    inventory: list[dict[str, Any]] = []

    from app.core.route import ResponseWrapperRoute
    from app.main import app

    checks += 1
    openapi_schema = app.openapi()
    paths = openapi_schema.get("paths", {})
    schemas = openapi_schema.get("components", {}).get("schemas", {})
    if not paths or not schemas:
        errors.append("OpenAPI schema generation returned empty paths or components.schemas")

    api_routes = sorted(
        (r for r in app.routes if isinstance(r, APIRoute)),
        key=lambda r: (r.path, sorted(r.methods or [])),
    )

    protected_count = 0
    public_count = 0

    for route in api_routes:
        checks += 1
        methods = sorted(m for m in (route.methods or set()) if m != "HEAD")
        deps = _collect_dep_names(route.dependant)
        auth_deps = sorted(deps & AUTH_DEPENDENCY_NAMES)
        tags = list(route.tags or [])

        if route.path.startswith("/api/v1") and not tags:
            errors.append(f"API route missing OpenAPI tag: {','.join(methods)} {route.path}")

        if auth_deps:
            protected_count += 1
            access_level = "protected"
        else:
            missing_public = [m for m in methods if (m, route.path) not in EXPLICIT_PUBLIC_ROUTES]
            if missing_public:
                errors.append(
                    f"Unauthenticated route missing auth/RBAC dependency and not in EXPLICIT_PUBLIC_ROUTES: "
                    f"{','.join(missing_public)} {route.path} (deps={sorted(deps)})"
                )
            public_count += 1
            access_level = "public"

        inventory.append(
            {
                "methods": ", ".join(methods),
                "path": route.path,
                "tags": ", ".join(tags) if tags else "-",
                "access_level": access_level,
                "auth_dependencies": ", ".join(auth_deps) if auth_deps else "-",
                "wrapped_route": isinstance(route, ResponseWrapperRoute),
            }
        )

    # In-memory TestClient smoke checks (health + standardized ErrorResponse envelope)
    client = TestClient(app)

    checks += 1
    health_resp = client.get("/health")
    if health_resp.status_code != 200 or health_resp.json().get("status") != "healthy":
        errors.append(f"/health smoke check failed: status={health_resp.status_code} body={health_resp.text[:200]}")

    checks += 1
    unauth_resp = client.get("/api/v1/users")
    try:
        unauth_body = unauth_resp.json()
    except Exception:
        unauth_body = {}
    if (
        unauth_resp.status_code != 401
        or unauth_body.get("success") is not False
        or not isinstance(unauth_body.get("error"), dict)
        or "code" not in unauth_body["error"]
        or "message" not in unauth_body["error"]
    ):
        errors.append(
            f"Unauthenticated ErrorResponse envelope check failed on GET /api/v1/users: "
            f"status={unauth_resp.status_code} body={unauth_resp.text[:200]}"
        )

    duration_ms = round((time.perf_counter() - started) * 1000.0, 2)
    result = AuditGateResult(
        name="Routes, RBAC & OpenAPI Audit",
        passed=len(errors) == 0,
        duration_ms=duration_ms,
        checks_run=checks,
        errors=errors,
        warnings=warnings,
        metrics={
            "total_api_routes": len(api_routes),
            "protected_routes": protected_count,
            "public_routes": public_count,
            "openapi_paths": len(paths),
            "openapi_schemas": len(schemas),
        },
    )
    return result, inventory, openapi_schema


def audit_orm_models() -> AuditGateResult:
    """Verify SQLAlchemy ORM tables follow snake_case, id PK, and deleted_at soft-delete ratchets."""
    started = time.perf_counter()
    errors: list[str] = []
    warnings: list[str] = []
    checks = 0

    import app.models  # noqa: F401
    from app.models.base import Base

    mappers = sorted(Base.registry.mappers, key=lambda m: m.class_.__tablename__)
    for mapper in mappers:
        checks += 1
        cls = mapper.class_
        table = cls.__tablename__
        cols = {c.key for c in mapper.columns}

        if not SNAKE_CASE_RE.match(table):
            errors.append(f"ORM model {cls.__name__} uses non-snake_case __tablename__: {table}")

        if "id" not in cols:
            if table in MODELS_WITHOUT_ID_PK_ALLOWLIST:
                warnings.append(f"Allowlisted table without 'id' column: {table} ({cls.__name__})")
            else:
                errors.append(f"ORM model {cls.__name__} ({table}) missing primary key column 'id'")

        if "deleted_at" not in cols:
            if table in MODELS_WITHOUT_SOFT_DELETE_ALLOWLIST:
                warnings.append(f"Allowlisted table without soft-delete 'deleted_at': {table} ({cls.__name__})")
            else:
                errors.append(
                    f"New ORM model {cls.__name__} ({table}) must include soft-delete column 'deleted_at'"
                )

    duration_ms = round((time.perf_counter() - started) * 1000.0, 2)
    return AuditGateResult(
        name="ORM Models Integrity Audit",
        passed=len(errors) == 0,
        duration_ms=duration_ms,
        checks_run=checks,
        errors=errors,
        warnings=warnings,
        metrics={"total_orm_models": len(mappers)},
    )
