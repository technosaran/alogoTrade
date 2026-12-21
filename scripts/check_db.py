"""Standalone PostgreSQL connectivity verification script."""

from pathlib import Path
import sys

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.core.config import get_settings  # noqa: E402
from backend.storage.database import check_database_connection  # noqa: E402


def main() -> int:
    """Verify database configuration and PostgreSQL SELECT 1 connectivity."""
    settings = get_settings()
    if not settings.is_database_configured:
        print("FAIL: DATABASE_URL is not configured.")
        return 1

    if check_database_connection(settings):
        print("PASS: PostgreSQL connection verified.")
        return 0

    print("FAIL: Unable to connect to PostgreSQL.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
