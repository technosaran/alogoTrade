#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
BACKUP_DIR="${BACKUP_DIR:-${REPO_ROOT}/backups}"
RETENTION_DAYS="${RETENTION_DAYS:-14}"
MIN_KEEP="${MIN_KEEP:-5}"
CONTAINER_NAME="${CONTAINER_NAME:-}"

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

DB_HOST="${POSTGRES_HOST:-127.0.0.1}"
DB_PORT="${POSTGRES_PORT:-5432}"
DB_NAME="${POSTGRES_DB:-quant_trading}"
DB_USER="${POSTGRES_USER:-quant_user}"
DB_PASSWORD="${POSTGRES_PASSWORD:-}"

if [[ -z "${DB_PASSWORD}" ]]; then
  echo "FAIL: POSTGRES_PASSWORD must be set in environment or .env." >&2
  exit 1
fi
if [[ ! "${DB_NAME}" =~ ^[A-Za-z0-9_]+$ ]]; then
  echo "FAIL: Invalid POSTGRES_DB name '${DB_NAME}'. Use only letters, digits, and underscores." >&2
  exit 1
fi

mkdir -p "${BACKUP_DIR}"
TIMESTAMP="$(date -u +%Y%m%dT%H%M%SZ)"
DUMP_FILENAME="${DB_NAME}_${TIMESTAMP}.dump"
DUMP_PATH="${BACKUP_DIR}/${DUMP_FILENAME}"
CHECKSUM_PATH="${DUMP_PATH}.sha256"

SUCCESS="false"
export PGPASSWORD="${DB_PASSWORD}"
trap 'unset PGPASSWORD; if [[ "${SUCCESS}" != "true" ]]; then rm -f "${DUMP_PATH}" "${CHECKSUM_PATH}"; fi' EXIT

if [[ -n "${CONTAINER_NAME}" ]]; then
  # Preserve ownership, table/sequence/function ACLs, and ALTER DEFAULT PRIVILEGES
  # inside the custom archive while keeping cluster-global password hashes out of backups.
  docker exec -e PGPASSWORD="${DB_PASSWORD}" "${CONTAINER_NAME}" \
    pg_dump -U "${DB_USER}" -d "${DB_NAME}" --format=custom > "${DUMP_PATH}"
  docker exec -i "${CONTAINER_NAME}" pg_restore --list < "${DUMP_PATH}" >/dev/null
else
  pg_dump -h "${DB_HOST}" -p "${DB_PORT}" -U "${DB_USER}" -d "${DB_NAME}" \
    --format=custom --file="${DUMP_PATH}"
  pg_restore --list "${DUMP_PATH}" >/dev/null
fi

if [[ ! -s "${DUMP_PATH}" ]]; then
  rm -f "${DUMP_PATH}"
  echo "FAIL: Backup file is empty: ${DUMP_PATH}" >&2
  exit 1
fi

(cd "${BACKUP_DIR}" && sha256sum "${DUMP_FILENAME}" > "${DUMP_FILENAME}.sha256")
SUCCESS="true"
echo "PASS: Backup created and verified at ${DUMP_PATH}"

mapfile -t DUMPS < <(ls -1t "${BACKUP_DIR}/${DB_NAME}_"*.dump 2>/dev/null || true)
if (( ${#DUMPS[@]} > MIN_KEEP )); then
  for (( i=MIN_KEEP; i<${#DUMPS[@]}; i++ )); do
    if find "${DUMPS[$i]}" -mtime +"${RETENTION_DAYS}" | grep -q .; then
      rm -f "${DUMPS[$i]}" "${DUMPS[$i]}.sha256"
      echo "PRUNED: Removed expired backup ${DUMPS[$i]}"
    fi
  done
fi
