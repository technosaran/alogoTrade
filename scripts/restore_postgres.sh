#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
DOTENV_PATH="${DOTENV_PATH:-${REPO_ROOT}/.env}"
if [[ -f "${DOTENV_PATH}" ]]; then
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
    *)
      echo "Unknown argument: $1" >&2
      exit 1
      ;;
  esac
done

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

export PGPASSWORD="${DB_PASSWORD}"
trap 'unset PGPASSWORD' EXIT

if [[ -n "${CONTAINER_NAME}" ]]; then
  DB_EXISTS="$(docker exec -e PGPASSWORD="${DB_PASSWORD}" "${CONTAINER_NAME}" psql -U "${DB_USER}" -d postgres -tAc "SELECT 1 FROM pg_database WHERE datname = '${TARGET_DB}';" | tr -d '\r[:space:]')"
else
  DB_EXISTS="$(psql -h "${DB_HOST}" -p "${DB_PORT}" -U "${DB_USER}" -d postgres -tAc "SELECT 1 FROM pg_database WHERE datname = '${TARGET_DB}';" | tr -d '\r[:space:]')"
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

if [[ -n "${CONTAINER_NAME}" ]]; then
  if [[ "${DB_EXISTS}" != "1" ]]; then
    docker exec -e PGPASSWORD="${DB_PASSWORD}" "${CONTAINER_NAME}" createdb -U "${DB_USER}" "${TARGET_DB}"
  fi
  docker exec -e PGPASSWORD="${DB_PASSWORD}" "${CONTAINER_NAME}" \
    psql -U "${DB_USER}" -d "${TARGET_DB}" -v ON_ERROR_STOP=1 -c "ALTER DATABASE ${TARGET_DB} SET timezone TO 'UTC';" >/dev/null
  docker exec -i -e PGPASSWORD="${DB_PASSWORD}" "${CONTAINER_NAME}" \
    pg_restore -U "${DB_USER}" -d "${TARGET_DB}" --clean --if-exists --no-owner --no-privileges < "${BACKUP_FILE}"
else
  if [[ "${DB_EXISTS}" != "1" ]]; then
    createdb -h "${DB_HOST}" -p "${DB_PORT}" -U "${DB_USER}" "${TARGET_DB}"
  fi
  psql -h "${DB_HOST}" -p "${DB_PORT}" -U "${DB_USER}" -d "${TARGET_DB}" -v ON_ERROR_STOP=1 \
    -c "ALTER DATABASE ${TARGET_DB} SET timezone TO 'UTC';" >/dev/null
  pg_restore -h "${DB_HOST}" -p "${DB_PORT}" -U "${DB_USER}" -d "${TARGET_DB}" \
    --clean --if-exists --no-owner --no-privileges "${BACKUP_FILE}"
fi

echo "PASS: Restored ${BACKUP_FILE} into ${TARGET_DB}"
