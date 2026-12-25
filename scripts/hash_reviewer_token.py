"""Generate a strong local reviewer token and its salted PBKDF2-HMAC-SHA256 hash."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import secrets
import sys

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.core.config import hash_reviewer_token  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Generate a reviewer token and PBKDF2-SHA256 hash for PROMOTION_REVIEWER_TOKEN_HASHES."
        )
    )
    parser.add_argument(
        "--reviewer",
        default="operator",
        help="Local reviewer identifier (e.g. 'operator' or your username).",
    )
    args = parser.parse_args()
    reviewer_id = args.reviewer.strip()
    if len(reviewer_id) < 2:
        raise SystemExit("Reviewer identifier must be at least 2 characters.")

    raw_token = secrets.token_urlsafe(24)
    encoded_hash = hash_reviewer_token(raw_token)
    print("Store ONLY the hash & role binding in .env (keep the raw token out of .env):")
    print(f"PROMOTION_REVIEWER_TOKEN_HASHES={json.dumps({reviewer_id: encoded_hash})}")
    print(f"PROMOTION_REVIEWER_ROLES={json.dumps({reviewer_id: ['PORTFOLIO_MANAGER']})}")
    print("\nPaste this one-time raw token into the Governance UI / X-Reviewer-Token header:")
    print(raw_token)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
