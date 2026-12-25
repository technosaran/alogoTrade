"""Provision a least-privilege PostgreSQL runtime role for local/single-user deployments.

Usage (requires admin/migration-owner DATABASE_URL and APP_DB_PASSWORD in environment):
    $env:APP_DB_PASSWORD="<strong-app-password>"
    .\\.venv\\Scripts\\python.exe scripts\\provision_app_role.py --app-user quant_app
    # Before pg_restore on a blank PostgreSQL host (no tables/migrations yet):
    .\\.venv\\Scripts\\python.exe scripts\\provision_app_role.py --app-user quant_app --roles-only
"""

import argparse
import os
from pathlib import Path
import re
import sys

from sqlalchemy import create_engine, text

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.core.config import get_settings  # noqa: E402

_PG_IDENT_RE = re.compile(r"^[a-z_][a-z0-9_]{1,31}$")


def validate_role_name(role_name: str) -> str:
    """Validate PostgreSQL identifier to prevent unsafe SQL construction."""
    clean = role_name.strip()
    if not _PG_IDENT_RE.fullmatch(clean):
        raise ValueError(
            "app_user must match ^[a-z_][a-z0-9_]{1,31}$ (lowercase ASCII identifier)."
        )
    if clean in {"postgres", "public", "pg_catalog", "information_schema"}:
        raise ValueError(f"Reserved PostgreSQL identifier '{clean}' is not permitted.")
    return clean


def main(argv: list[str] | None = None) -> int:
    """Create/update a NOSUPERUSER runtime role and grant least-privilege ACLs."""
    parser = argparse.ArgumentParser(
        description="Provision least-privilege PostgreSQL runtime role for alogoTrade."
    )
    parser.add_argument("--app-user", default="quant_app", help="Runtime PostgreSQL login role.")
    parser.add_argument(
        "--password-env",
        default="APP_DB_PASSWORD",
        help="Environment variable containing the runtime role password.",
    )
    parser.add_argument(
        "--roles-only",
        action="store_true",
        help=(
            "Create/update quant_app_role and login role + REVOKE TEMP only "
            "(for pre-restore blank clusters without schema functions yet)."
        ),
    )
    args = parser.parse_args(argv)

    app_user = validate_role_name(args.app_user)
    app_password = os.environ.get(args.password_env, "").strip()
    if len(app_password) < 12:
        print(
            f"FAIL: Environment variable '{args.password_env}' must be set (min 12 chars).",
            file=sys.stderr,
        )
        return 1

    settings = get_settings()
    if settings.DATABASE_URL is None:
        print("FAIL: Admin/migration DATABASE_URL is not configured.", file=sys.stderr)
        return 1

    engine = create_engine(
        settings.DATABASE_URL.get_secret_value(),
        isolation_level="AUTOCOMMIT",
        hide_parameters=True,
    )
    try:
        with engine.connect() as conn:
            conn.execute(
                text("SELECT set_config('alogotrade.prov_role', :r, false)"), {"r": app_user}
            )
            conn.execute(
                text("SELECT set_config('alogotrade.prov_pwd', :p, false)"), {"p": app_password}
            )
            try:
                conn.execute(
                    text(
                        "DO $$ DECLARE r text := current_setting('alogotrade.prov_role'); "
                        "p text := current_setting('alogotrade.prov_pwd'); "
                        "BEGIN "
                        "IF NOT EXISTS ( "
                        "  SELECT 1 FROM pg_roles WHERE rolname = 'quant_app_role' "
                        ") THEN "
                        "  CREATE ROLE quant_app_role NOLOGIN NOSUPERUSER NOCREATEDB "
                        "  NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS; "
                        "END IF; "
                        "IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN "
                        "  EXECUTE format('CREATE ROLE %I WITH LOGIN PASSWORD %L "
                        "  NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION "
                        "  NOBYPASSRLS', r, p); "
                        "ELSE "
                        "  EXECUTE format('ALTER ROLE %I WITH LOGIN PASSWORD %L "
                        "  NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION "
                        "  NOBYPASSRLS', r, p); "
                        "END IF; "
                        "IF r <> 'quant_app_role' THEN "
                        "  EXECUTE format('GRANT quant_app_role TO %I', r); "
                        "END IF; "
                        "EXECUTE format('REVOKE TEMP ON DATABASE %I FROM PUBLIC', "
                        "current_database()); "
                        "EXECUTE format('REVOKE TEMP ON DATABASE %I FROM quant_app_role', "
                        "current_database()); "
                        "EXECUTE format('REVOKE TEMP ON DATABASE %I FROM %I', "
                        "current_database(), r); "
                        "END $$;"
                    )
                )
            finally:
                conn.execute(text("SELECT set_config('alogotrade.prov_pwd', '', false)"))
                conn.execute(text("SELECT set_config('alogotrade.prov_role', '', false)"))
            if not args.roles_only:
                conn.execute(
                    text("SELECT public.grant_quant_runtime_privileges(:r)"), {"r": app_user}
                )
        print(f"PASS: Least-privilege PostgreSQL runtime role '{app_user}' provisioned.")
        return 0
    finally:
        engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
