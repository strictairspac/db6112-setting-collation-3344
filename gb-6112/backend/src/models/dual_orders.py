from sqlalchemy import JSON, BigInteger, Column, ForeignKey, Integer, String, Table
from .base import metadata


dual_orders = Table(
    "dual_orders", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("public_id", String(40), unique=True, nullable=False, index=True),
    Column("case_id", ForeignKey("cases.id"), nullable=True, index=True),
    Column("run_id", ForeignKey("runs.id"), nullable=True, index=True),
    Column("order_hash", String(64), nullable=False, index=True),
    Column("status", String(32), nullable=False, index=True),
    Column("budget", Integer, nullable=False),
    Column("actor", String(48), nullable=False),
    Column("snapshot", JSON(none_as_null=True), nullable=False),
    Column("created_at", BigInteger, nullable=False),
    Column("updated_at", BigInteger, nullable=False),
    Column("finished_at", BigInteger, nullable=True),
)
