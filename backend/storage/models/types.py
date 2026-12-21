"""Shared SQLAlchemy column types for PostgreSQL-first persistence."""

from sqlalchemy import JSON, BigInteger, Integer, Numeric
from sqlalchemy.dialects.postgresql import JSONB

MONEY_NUMERIC = Numeric(20, 8)
BIGINT_PK_TYPE = BigInteger().with_variant(Integer(), "sqlite")
JSON_VARIANT_TYPE = JSON().with_variant(JSONB(), "postgresql")
