"""Pytest integration for the Backend Architecture, RBAC, and ORM Audit Harness."""

import pytest

from tests.harness.auditors import (
    audit_ast_layering_and_safety,
    audit_orm_models,
    audit_routes_rbac_and_openapi,
    audit_structure_and_hygiene,
)
from tests.harness.config import BE_ROOT


@pytest.mark.harness
def test_be_structure_and_hygiene():
    result = audit_structure_and_hygiene(BE_ROOT)
    assert result.passed, "\n".join(result.errors)


@pytest.mark.harness
def test_be_ast_layering_and_safety():
    result = audit_ast_layering_and_safety(BE_ROOT)
    assert result.passed, "\n".join(result.errors)


@pytest.mark.harness
def test_be_routes_rbac_and_openapi():
    result, inventory, openapi_schema = audit_routes_rbac_and_openapi()
    assert result.passed, "\n".join(result.errors)
    assert len(inventory) > 0
    assert len(openapi_schema.get("paths", {})) > 0


@pytest.mark.harness
def test_be_orm_models_integrity():
    result = audit_orm_models()
    assert result.passed, "\n".join(result.errors)
