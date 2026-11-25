"""Unified audit runner & Markdown/JSON report generator for tungtung-be."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from tests.harness.auditors import (
    AuditGateResult,
    audit_ast_layering_and_safety,
    audit_orm_models,
    audit_routes_rbac_and_openapi,
    audit_structure_and_hygiene,
)
from tests.harness.config import BE_ROOT


def _write_reports(
    gates: list[AuditGateResult],
    inventory: list[dict[str, Any]],
    openapi_schema: dict[str, Any],
    pytest_summary: dict[str, Any] | None,
    export_openapi: bool,
    out_dir: Path,
) -> dict[str, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    generated_at = datetime.now(timezone.utc).isoformat()

    overall_passed = all(g.passed for g in gates) and (
        pytest_summary["passed"] if pytest_summary is not None else True
    )

    json_path = out_dir / "be_audit_report.json"
    json_payload = {
        "generated_at": generated_at,
        "overall_passed": overall_passed,
        "gates": [g.to_dict() for g in gates],
        "pytest": pytest_summary,
    }
    json_path.write_text(json.dumps(json_payload, indent=2, ensure_ascii=False), encoding="utf-8")

    md_lines = [
        "# Backend Architecture & Verification Harness Report",
        "",
        f"- Generated at (UTC): `{generated_at}`",
        f"- Overall Status: **{'PASS' if overall_passed else 'FAIL'}**",
        "",
        "## Audit Gates Summary",
        "",
        "| Gate | Status | Checks | Errors | Warnings (Debt) | Duration (ms) |",
        "| :--- | :--- | ---: | ---: | ---: | ---: |",
    ]
    for g in gates:
        status = "PASS" if g.passed else "FAIL"
        md_lines.append(
            f"| {g.name} | {status} | {g.checks_run} | {len(g.errors)} | {len(g.warnings)} | {g.duration_ms:.2f} |"
        )

    if pytest_summary is not None:
        md_lines.extend(
            [
                "",
                "## Pytest Execution",
                "",
                f"- Command: `{pytest_summary['command']}`",
                f"- Status: **{'PASS' if pytest_summary['passed'] else 'FAIL'}** (exit code `{pytest_summary['returncode']}`, duration `{pytest_summary['duration_s']}s`)",
            ]
        )

    for g in gates:
        if g.errors or g.warnings or g.metrics:
            md_lines.extend(["", f"### {g.name}"])
            if g.metrics:
                md_lines.append(f"- Metrics: `{json.dumps(g.metrics, ensure_ascii=False)}`")
            if g.errors:
                md_lines.append("- **Errors:**")
                md_lines.extend(f"  - {err}" for err in g.errors)
            if g.warnings:
                md_lines.append(f"- **Legacy Debt / Warnings ({len(g.warnings)}):**")
                md_lines.extend(f"  - {warn}" for warn in g.warnings)

    md_path = out_dir / "be_audit_report.md"
    md_path.write_text("\n".join(md_lines) + "\n", encoding="utf-8")

    inv_lines = [
        "# Route & RBAC Inventory (`tungtung-be`)",
        "",
        f"- Total Routes: `{len(inventory)}`",
        "",
        "| Method(s) | Path | Access | Auth / RBAC Dependencies | Envelope Wrapper | Tags |",
        "| :--- | :--- | :--- | :--- | :--- | :--- |",
    ]
    for row in inventory:
        inv_lines.append(
            f"| `{row['methods']}` | `{row['path']}` | `{row['access_level']}` | `{row['auth_dependencies']}` | `{row['wrapped_route']}` | {row['tags']} |"
        )
    inv_path = out_dir / "route_rbac_inventory.md"
    inv_path.write_text("\n".join(inv_lines) + "\n", encoding="utf-8")

    written = {
        "audit_json": json_path,
        "audit_md": md_path,
        "route_inventory_md": inv_path,
    }

    if export_openapi:
        openapi_path = out_dir / "openapi.json"
        openapi_path.write_text(json.dumps(openapi_schema, indent=2, ensure_ascii=False), encoding="utf-8")
        written["openapi_json"] = openapi_path

    return written


def run_harness(
    audit_only: bool = False,
    export_openapi: bool = False,
    strict_warnings: bool = False,
    be_root: Path = BE_ROOT,
) -> int:
    """Run all BE audit gates, optional pytest suite, and generate audit reports."""
    if os.getcwd() != str(be_root):
        os.chdir(be_root)

    gates: list[AuditGateResult] = [
        audit_structure_and_hygiene(be_root),
        audit_ast_layering_and_safety(be_root),
    ]
    routes_gate, inventory, openapi_schema = audit_routes_rbac_and_openapi()
    gates.append(routes_gate)
    gates.append(audit_orm_models())

    if strict_warnings:
        for gate in gates:
            if gate.warnings:
                gate.passed = False

    print("=" * 72)
    print("TUNGTUNG BACKEND AUDIT HARNESS")
    print("=" * 72)
    for g in gates:
        badge = "PASS" if g.passed else "FAIL"
        print(
            f"[{badge}] {g.name:<32} | checks={g.checks_run:<4} | "
            f"errors={len(g.errors):<2} | warnings={len(g.warnings):<3} | {g.duration_ms:.1f}ms"
        )
        for err in g.errors:
            print(f"       ERROR: {err}")

    pytest_summary: dict[str, Any] | None = None
    if not audit_only:
        print("\nRunning Pytest Suite (tests/harness + tests/unit)...")
        started_pt = time.perf_counter()
        cmd = [sys.executable, "-m", "pytest", "-v"]
        proc = subprocess.run(cmd, cwd=str(be_root), check=False)
        duration_s = round(time.perf_counter() - started_pt, 2)
        pytest_summary = {
            "command": "python -m pytest -v",
            "returncode": proc.returncode,
            "passed": proc.returncode == 0,
            "duration_s": duration_s,
        }

    out_dir = be_root / "artifacts" / "audit"
    written = _write_reports(
        gates=gates,
        inventory=inventory,
        openapi_schema=openapi_schema,
        pytest_summary=pytest_summary,
        export_openapi=export_openapi,
        out_dir=out_dir,
    )

    print("\nGenerated Audit Artifacts:")
    for key, path in written.items():
        print(f"  - {key}: {path.relative_to(be_root).as_posix()}")

    all_ok = all(g.passed for g in gates) and (pytest_summary["passed"] if pytest_summary else True)
    print("=" * 72)
    print(f"HARNESS RESULT: {'PASS' if all_ok else 'FAIL'}")
    print("=" * 72)
    return 0 if all_ok else 1
