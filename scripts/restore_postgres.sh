#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
DOTENV_PATH="${DOTENV_PATH:-${REPO_ROOT}/.env}"
if [[ "${PQTS_SKIP_DOTENV:-0}" != "1" && -f "${DOTENV_PATH}" ]]; then
  while IFS= read -r raw_line || [[ -n "${raw_line}" ]]; do
    line="${raw_line%$'\r'}"
    [[ -z "${line//[[:space:]]/}" || "${line#"${line%%[![:space:]]*}"}" == \#* ]] && continue
    if [[ "${line}" =~ ^[[:space:]]*([A-Za-z_][A-Za-z0-9_]*)=(.*)$ ]]; then
      key="${BASH_REMATCH[1]}"
      val="${BASH_REMATCH[2]}"
      if [[ -z "${!key+x}" ]]; then
        export "${key}=${val}"
      fi
    fi
  done < "${DOTENV_PATH}"
fi

BACKUP_FILE=""
TARGET_DB="${POSTGRES_DB:-quant_trading}"
CONFIRM_OVERWRITE="false"
CONTAINER_NAME="${CONTAINER_NAME:-}"
APP_USER=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --backup-file)
      BACKUP_FILE="$2"
      shift 2
      ;;
    --target-db)
      TARGET_DB="$2"
      shift 2
      ;;
    --confirm-overwrite)
      CONFIRM_OVERWRITE="true"
      shift
      ;;
    --container)
      CONTAINER_NAME="$2"
      shift 2
      ;;
    --app-user)
      APP_USER="$2"
      shift 2
      ;;
    *)
      echo "Unknown argument: $1" >&2
      exit 1
      ;;
  esac
done

assert_safe_role() {
  local role_name="$1"
  if [[ ! "${role_name}" =~ ^[a-z_][a-z0-9_]{0,62}$ ]]; then
    echo "FAIL: Unsafe PostgreSQL role identifier '${role_name}'." >&2
    exit 1
  fi
}

if [[ -z "${BACKUP_FILE}" || ! -f "${BACKUP_FILE}" ]]; then
  echo "FAIL: --backup-file is required and must exist." >&2
  exit 1
fi

CHECKSUM_FILE="${BACKUP_FILE}.sha256"
if [[ ! -f "${CHECKSUM_FILE}" ]]; then
  echo "FAIL: Missing checksum file ${CHECKSUM_FILE}. Refusing unverified restore." >&2
  exit 1
fi

(cd "$(dirname "${BACKUP_FILE}")" && sha256sum -c "$(basename "${CHECKSUM_FILE}")")

DB_HOST="${POSTGRES_HOST:-127.0.0.1}"
DB_PORT="${POSTGRES_PORT:-5432}"
DB_USER="${POSTGRES_USER:-quant_user}"
DB_PASSWORD="${POSTGRES_PASSWORD:-}"

if [[ -z "${DB_PASSWORD}" ]]; then
  echo "FAIL: POSTGRES_PASSWORD must be set." >&2
  exit 1
fi

if [[ ! "${TARGET_DB}" =~ ^[A-Za-z0-9_]+$ ]]; then
  echo "FAIL: Invalid target database name '${TARGET_DB}'." >&2
  exit 1
fi

assert_safe_role "${DB_USER}"
if [[ -z "${APP_USER}" ]]; then
  if [[ -n "${BACKEND_DB_USER:-}" && "${BACKEND_DB_USER}" != "${DB_USER}" ]]; then
    APP_USER="${BACKEND_DB_USER}"
  elif [[ -n "${APP_DB_USER:-}" && "${APP_DB_USER}" != "${DB_USER}" ]]; then
    APP_USER="${APP_DB_USER}"
  fi
fi
if [[ -n "${APP_USER}" ]]; then
  assert_safe_role "${APP_USER}"
fi

export PGPASSWORD="${DB_PASSWORD}"
CONTAINER_DUMP_TMP=""
cleanup_restore() {
  unset PGPASSWORD
  if [[ -n "${CONTAINER_NAME}" && -n "${CONTAINER_DUMP_TMP}" ]]; then
    docker exec "${CONTAINER_NAME}" rm -f "${CONTAINER_DUMP_TMP}" >/dev/null 2>&1 || true
  fi
}
trap cleanup_restore EXIT

run_psql_stdin() {
  local target="$1"
  if [[ -n "${CONTAINER_NAME}" ]]; then
    docker exec -i -e PGPASSWORD="${DB_PASSWORD}" "${CONTAINER_NAME}" \
      psql -U "${DB_USER}" -d "${target}" -v ON_ERROR_STOP=1 >/dev/null
  else
    psql -h "${DB_HOST}" -p "${DB_PORT}" -U "${DB_USER}" -d "${target}" -v ON_ERROR_STOP=1 >/dev/null
  fi
}

if [[ -n "${CONTAINER_NAME}" ]]; then
  DB_EXISTS="$(docker exec -e PGPASSWORD="${DB_PASSWORD}" "${CONTAINER_NAME}" psql -U "${DB_USER}" -d postgres -v ON_ERROR_STOP=1 -tAc "SELECT 1 FROM pg_database WHERE datname = '${TARGET_DB}';" | tr -d '\r[:space:]')"
else
  DB_EXISTS="$(psql -h "${DB_HOST}" -p "${DB_PORT}" -U "${DB_USER}" -d postgres -v ON_ERROR_STOP=1 -tAc "SELECT 1 FROM pg_database WHERE datname = '${TARGET_DB}';" | tr -d '\r[:space:]')"
fi

if [[ "${DB_EXISTS}" == "1" ]]; then
  if [[ "${CONFIRM_OVERWRITE}" != "true" ]]; then
    echo "FAIL: Target database '${TARGET_DB}' exists. Refusing to overwrite active DB without --confirm-overwrite." >&2
    exit 1
  fi
  read -r -p "WARNING: Overwriting active database '${TARGET_DB}'. Type '${TARGET_DB}' to confirm: " TYPED
  TYPED="${TYPED%$'\r'}"
  if [[ "${TYPED}" != "${TARGET_DB}" ]]; then
    echo "ABORTED: Confirmation mismatch." >&2
    exit 1
  fi
fi

# Verify archive integrity and inspect roles referenced by OWNER/ACL/DEFAULT PRIVILEGES
if [[ -n "${CONTAINER_NAME}" ]]; then
  CONTAINER_DUMP_TMP="/tmp/pqts_restore_$$.dump"
  docker cp "${BACKUP_FILE}" "${CONTAINER_NAME}:${CONTAINER_DUMP_TMP}"
  docker exec "${CONTAINER_NAME}" pg_restore --list "${CONTAINER_DUMP_TMP}" >/dev/null
  SCHEMA_SQL="$(docker exec "${CONTAINER_NAME}" pg_restore --schema-only -f - "${CONTAINER_DUMP_TMP}")"
else
  pg_restore --list "${BACKUP_FILE}" >/dev/null
  SCHEMA_SQL="$(pg_restore --schema-only -f - "${BACKUP_FILE}")"
fi

mapfile -t REFERENCED_ROLES < <(
  printf '%s\n' "${SCHEMA_SQL}" | awk -v owner="${DB_USER}" '
    function add_list(list_str,    n, i, parts, r) {
      n = split(list_str, parts, ",")
      for (i = 1; i <= n; i++) {
        r = parts[i]
        gsub(/^[[:space:]]+|[[:space:]]+$/, "", r)
        gsub(/^"|"$/, "", r)
        r = tolower(r)
        if (r ~ /^[a-z_][a-z0-9_]{0,62}$/ && r != "public" && r != "pg_database_owner" && r != "pg_catalog" && r !~ /^pg_/ && r != tolower(owner)) {
          seen[r] = 1
        }
      }
    }
    {
      ln = $0
      sub(/^[[:space:]]+/, "", ln)
      if (ln ~ /^ALTER[[:space:]].*OWNER TO[[:space:]]+"?[A-Za-z_][A-Za-z0-9_]*"?[[:space:]]*;$/) {
        sub(/^.*OWNER TO[[:space:]]+/, "", ln)
        sub(/[[:space:]]*;$/, "", ln)
        add_list(ln)
      } else if (ln ~ /^ALTER DEFAULT PRIVILEGES[[:space:]]+/) {
        orig = ln
        if (match(orig, /FOR ROLE[[:space:]]+"?[A-Za-z_][A-Za-z0-9_]*"?/)) {
          fr = substr(orig, RSTART + 9, RLENGTH - 9)
          add_list(fr)
        }
        if (match(orig, /[[:space:]](TO|FROM)[[:space:]]+[^;]+;?$/)) {
          sub(/^.*[[:space:]](TO|FROM)[[:space:]]+/, "", orig)
          sub(/[[:space:]]+WITH[[:space:]]+GRANT[[:space:]]+OPTION[[:space:]]*;?$/, "", orig)
          sub(/[[:space:]]*;$/, "", orig)
          add_list(orig)
        }
      } else if (ln ~ /^(GRANT|REVOKE)[[:space:]]+.*[[:space:]](TO|FROM)[[:space:]]+[^;]+;$/) {
        sub(/^.*[[:space:]](TO|FROM)[[:space:]]+/, "", ln)
        sub(/[[:space:]]+WITH[[:space:]]+GRANT[[:space:]]+OPTION[[:space:]]*;?$/, "", ln)
        sub(/[[:space:]]*;$/, "", ln)
        add_list(ln)
      }
    }
    END {
      for (k in seen) print k
    }
  ' | sort -u
)

if [[ -n "${APP_USER}" ]]; then
  FOUND_APP="false"
  for r in "${REFERENCED_ROLES[@]:-}"; do
    [[ "${r}" == "${APP_USER}" ]] && FOUND_APP="true"
  done
  if [[ "${FOUND_APP}" != "true" ]]; then
    REFERENCED_ROLES+=("${APP_USER}")
  fi
fi

# Provision quant_app_role (NOLOGIN) and verify/provision login roles referenced in ACLs before pg_restore
run_psql_stdin postgres <<'SQL'
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'quant_app_role') THEN
        CREATE ROLE quant_app_role NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS;
    END IF;
END
$$;
SQL

for role in "${REFERENCED_ROLES[@]:-}"; do
  [[ -z "${role}" ]] && continue
  assert_safe_role "${role}"
  [[ "${role}" == "quant_app_role" ]] && continue

  ROLE_QUERY="SELECT rolsuper::int || ':' || rolcanlogin::int FROM pg_roles WHERE rolname = '${role}';"
  if [[ -n "${CONTAINER_NAME}" ]]; then
    ROLE_STATE="$(docker exec -e PGPASSWORD="${DB_PASSWORD}" "${CONTAINER_NAME}" psql -U "${DB_USER}" -d postgres -v ON_ERROR_STOP=1 -tAc "${ROLE_QUERY}" | tr -d '\r[:space:]')"
  else
    ROLE_STATE="$(psql -h "${DB_HOST}" -p "${DB_PORT}" -U "${DB_USER}" -d postgres -v ON_ERROR_STOP=1 -tAc "${ROLE_QUERY}" | tr -d '\r[:space:]')"
  fi

  if [[ -z "${ROLE_STATE}" ]]; then
    APP_PWD="${APP_DB_PASSWORD:-${BACKEND_DB_PASSWORD:-}}"
    if [[ ${#APP_PWD} -lt 12 ]]; then
      echo "FAIL: Backup ACLs require role '${role}', which does not exist on target PostgreSQL. Run scripts/provision_app_role.py --app-user ${role} --roles-only or set APP_DB_PASSWORD (min 12 chars)." >&2
      exit 1
    fi
    ESCAPED_PWD="${APP_PWD//\'/\'\'}"
    run_psql_stdin postgres <<SQL
DO \$\$
BEGIN
    CREATE ROLE "${role}" WITH LOGIN PASSWORD '${ESCAPED_PWD}' NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS;
    GRANT quant_app_role TO "${role}";
END
\$\$;
SQL
  else
    IS_SUPER="${ROLE_STATE%%:*}"
    IS_LOGIN="${ROLE_STATE#*:}"
    if [[ "${IS_SUPER}" == "1" ]]; then
      echo "FAIL: Security violation: runtime ACL role '${role}' must not be a PostgreSQL superuser." >&2
      exit 1
    fi
    if [[ "${IS_LOGIN}" == "1" && "${role}" == "${APP_USER}" ]]; then
      run_psql_stdin postgres <<< "GRANT quant_app_role TO \"${role}\";"
    fi
  fi
done

if [[ "${DB_EXISTS}" != "1" ]]; then
  if [[ -n "${CONTAINER_NAME}" ]]; then
    docker exec -e PGPASSWORD="${DB_PASSWORD}" "${CONTAINER_NAME}" createdb -U "${DB_USER}" "${TARGET_DB}"
  else
    createdb -h "${DB_HOST}" -p "${DB_PORT}" -U "${DB_USER}" "${TARGET_DB}"
  fi
fi

# Enforce DB-level timezone and TEMP revocations before and after pg_restore
DB_HARDEN_SQL="ALTER DATABASE \"${TARGET_DB}\" SET timezone TO 'UTC';
REVOKE TEMP ON DATABASE \"${TARGET_DB}\" FROM PUBLIC;
REVOKE TEMP ON DATABASE \"${TARGET_DB}\" FROM quant_app_role;"
for role in "${REFERENCED_ROLES[@]:-}"; do
  [[ -z "${role}" || "${role}" == "quant_app_role" ]] && continue
  DB_HARDEN_SQL="${DB_HARDEN_SQL}
REVOKE TEMP ON DATABASE \"${TARGET_DB}\" FROM \"${role}\";"
done
run_psql_stdin "${TARGET_DB}" <<< "${DB_HARDEN_SQL}"

# Restore schema, data, ownership, table/sequence/function ACLs, and DEFAULT PRIVILEGES
if [[ -n "${CONTAINER_NAME}" ]]; then
  docker exec -e PGPASSWORD="${DB_PASSWORD}" "${CONTAINER_NAME}" \
    pg_restore -U "${DB_USER}" -d "${TARGET_DB}" --clean --if-exists --exit-on-error "${CONTAINER_DUMP_TMP}"
else
  pg_restore -h "${DB_HOST}" -p "${DB_PORT}" -U "${DB_USER}" -d "${TARGET_DB}" \
    --clean --if-exists --exit-on-error "${BACKUP_FILE}"
fi

# Post-restore security, timezone, and migration integrity check
run_psql_stdin "${TARGET_DB}" <<'SQL'
DO $$
DECLARE
    tz text;
    ver text;
BEGIN
    SELECT current_setting('TimeZone') INTO tz;
    IF upper(tz) <> 'UTC' THEN
        RAISE EXCEPTION 'Restored database timezone must be UTC, got %.', tz;
    END IF;
    IF has_database_privilege('public', current_database(), 'TEMP') THEN
        RAISE EXCEPTION 'Security failure: PUBLIC still holds TEMP on restored database.';
    END IF;
    IF has_schema_privilege('public', 'public', 'CREATE') THEN
        RAISE EXCEPTION 'Security failure: PUBLIC still holds CREATE on schema public.';
    END IF;
    IF EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = 'governance_internal') THEN
        IF has_schema_privilege('public', 'governance_internal', 'USAGE') THEN
            RAISE EXCEPTION 'Security failure: PUBLIC has USAGE on governance_internal.';
        END IF;
    END IF;
    IF to_regclass('public.alembic_version') IS NOT NULL THEN
        SELECT version_num INTO ver FROM public.alembic_version LIMIT 1;
        IF ver IS NULL OR length(trim(ver)) = 0 THEN
            RAISE EXCEPTION 'Restored alembic_version table is empty.';
        END IF;
    END IF;
END
$$;
SQL

echo "PASS: Restored ${BACKUP_FILE} into ${TARGET_DB} with ownership, ACLs, sequences, and default privileges verified."
