"""Standalone PostgreSQL connectivity and least-privilege verification script."""

import argparse
from pathlib import Path
import sys

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.core.config import get_settings  # noqa: E402
from backend.storage.database import (  # noqa: E402
    check_database_connection,
    check_database_privileges,
)


def main(argv: list[str] | None = None) -> int:
    """Verify PostgreSQL connectivity and optionally require a non-superuser runtime role."""
    parser = argparse.ArgumentParser(description="Verify PostgreSQL connectivity and privileges.")
    parser.add_argument(
        "--require-least-privilege",
        action="store_true",
        help="Fail unless DATABASE_URL connects as a non-superuser, non-table-owner role.",
    )
    args = parser.parse_args(argv)

    settings = get_settings()
    if not settings.is_database_configured:
        print("FAIL: DATABASE_URL is not configured.")
        return 1

    if not check_database_connection(settings):
        print("FAIL: Unable to connect to PostgreSQL.")
        return 1

    priv = check_database_privileges(settings)
    if priv is not None:
        if priv.least_privilege_compliant:
            print(
                f"PASS: PostgreSQL connection and least-privilege role '{priv.current_user}' "
                "verified."
            )
            return 0
        warn_msg = (
            f"WARN: Connected as '{priv.current_user}' "
            f"(is_superuser={priv.is_superuser}, "
            f"owns_governance_tables={priv.owns_governance_tables}). "
            "Run scripts/provision_app_role.py to enforce trigger-bypass protection."
        )
        print(warn_msg)
        if args.require_least_privilege:
            print("FAIL: --require-least-privilege rejected privileged runtime DB role.")
            return 1
        print("PASS: PostgreSQL connection verified.")
        return 0

    print("PASS: PostgreSQL connection verified.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
