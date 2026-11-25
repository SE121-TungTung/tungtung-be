"""CLI entrypoint for the TungTung Backend Audit & Verification Harness."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

BE_ROOT = Path(__file__).resolve().parents[1]
if str(BE_ROOT) not in sys.path:
    sys.path.insert(0, str(BE_ROOT))

from tests.harness.runner import run_harness


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run TungTung Backend structure, AST layering, RBAC/OpenAPI, ORM audits, and pytest."
    )
    parser.add_argument(
        "--audit-only",
        action="store_true",
        help="Run static/in-memory audit gates and generate reports without executing pytest.",
    )
    parser.add_argument(
        "--export-openapi",
        action="store_true",
        help="Export formatted OpenAPI schema to artifacts/audit/openapi.json.",
    )
    parser.add_argument(
        "--strict-warnings",
        action="store_true",
        help="Treat legacy architectural debt warnings as audit failures.",
    )
    args = parser.parse_args()
    return run_harness(
        audit_only=args.audit_only,
        export_openapi=args.export_openapi,
        strict_warnings=args.strict_warnings,
        be_root=BE_ROOT,
    )


if __name__ == "__main__":
    raise SystemExit(main())
