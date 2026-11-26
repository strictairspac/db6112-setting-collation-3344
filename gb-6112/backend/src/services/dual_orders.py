import logging
from time import time
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import insert, select, update

from src.config.resources import engine, standby_engine
from src.domain.collation import TARGET
from src.domain.dual import (
    SharedOrder,
    TrialInterrupted,
    normalize_side,
)
from src.domain.dual_collation import STANDBY_COLLATION
from src.domain.tickets import ticket_rows
from src.models.dual_orders import dual_orders
from src.services.audit import record

logger = logging.getLogger(__name__)


def _collations():
    import os
    primary = os.getenv("PRIMARY_COLLATION", TARGET)
    standby = os.getenv("STANDBY_COLLATION", STANDBY_COLLATION)
    return primary, standby


def create_order(db, payload, parameter, actor, case_id=None, versions=None, public_id=None):
    tickets = ticket_rows(payload)
    primary_collation, standby_collation = _collations()
    versions = versions or {}
    public_id = public_id or f"SCO-{uuid4().hex[:12].upper()}"
    order = SharedOrder.plan(
        tickets,
        parameter,
        primary_rule=primary_collation,
        standby_rule=standby_collation,
        primary_version=versions.get("primary") or primary_collation,
        standby_version=versions.get("standby") or standby_collation,
        order_id=public_id,
        case_id=case_id,
    )
    order.data["collations"] = {"primary": primary_collation, "standby": standby_collation}
    snapshot = order.snapshot()
    existing = db.execute(
        select(dual_orders).where(dual_orders.c.public_id == public_id)
    ).mappings().first()
    if existing is not None:
        if existing["order_hash"] != snapshot["order_hash"]:
            raise HTTPException(409, "该改号单号已用于另一卷资料或参数")
        return dict(existing)

    now = int(time())
    values = {
        "public_id": snapshot["order_id"],
        "case_id": case_id,
        "order_hash": snapshot["order_hash"],
        "status": snapshot["status"],
        "budget": parameter,
        "actor": actor,
        "snapshot": snapshot,
        "created_at": now,
        "updated_at": now,
    }
    change = db.execute(insert(dual_orders).values(**values))
    record(db, "create_dual_order", actor, "dual_order", change.inserted_primary_key[0])
    return get_by_public_id(db, snapshot["order_id"])


def get_by_public_id(db, public_id):
    row = db.execute(select(dual_orders).where(dual_orders.c.public_id == public_id)).mappings().first()
    if row is None:
        raise HTTPException(404, "双库改号单不存在")
    return dict(row)


def list_entries(db):
    return [dict(row) for row in db.execute(
        select(dual_orders).order_by(dual_orders.c.id.desc()).limit(100)
    ).mappings()]


def restore(row) -> SharedOrder:
    return SharedOrder.restore(row["snapshot"])


def persist(public_id, order: SharedOrder):
    snapshot = order.snapshot()
    with engine.begin() as db:
        db.execute(update(dual_orders).where(dual_orders.c.public_id == public_id).values(
            order_hash=snapshot["order_hash"],
            status=snapshot["status"],
            snapshot=snapshot,
            updated_at=int(time()),
            finished_at=int(time()) if snapshot["status"] == "verified" else None,
        ))


class SqlSideVerifier:
    """在独立 MySQL 临时表中续验；构造时回放已检查断点。"""

    def __init__(self, order: SharedOrder, side: str, db):
        from src.domain.collation import TicketTables

        self.order = order
        self.side = normalize_side(side)
        self.db = db
        collations = order.data.get("collations") or {}
        collation = collations.get(self.side) or (
            _collations()[0] if self.side == "primary" else _collations()[1]
        )
        self.tables = TicketTables(db, collation, f"resume_{self.side}")
        self.tables.create()
        state = order.side_state(self.side)
        by_id = {item["ticket_id"]: item for item in order.data["items"]}
        for ticket_id in state.get("checked_ids", []):
            item = by_id[ticket_id]
            ticket = {
                "id": item["ticket_id"],
                "workshop": item["workshop"],
                "serial": item.get("serial", 0),
            }
            if not self.tables.try_target(ticket, item["target_code"]):
                raise RuntimeError(f"{self.side} 断点回放失败：{ticket_id}")

    def __call__(self, item, state, side):
        ticket = {
            "id": item["ticket_id"],
            "workshop": item["workshop"],
            "serial": item.get("serial", 0),
        }
        return self.tables.try_target(ticket, item["target_code"])

    def close(self):
        try:
            self.tables.drop()
        except Exception:  # pragma: no cover - 清理失败可由临时表会话回收
            logger.exception("drop dual trial tables failed")


def _engine_for_side(side: str):
    return standby_engine if normalize_side(side) == "standby" else engine


def verify_order(public_id, side, rule_version=None, fail_after=None, interrupt_after=None, actor="worker"):
    with engine.begin() as db:
        row = get_by_public_id(db, public_id)
        order = restore(row)

    side_name = normalize_side(side)
    side_engine = _engine_for_side(side_name)
    trial_db = side_engine.connect()
    verifier = None
    interrupted = False
    try:
        verifier = SqlSideVerifier(order, side_name, trial_db)

        def save(current: SharedOrder):
            persist(public_id, current)

        try:
            order.verify_side(
                side_name,
                verifier,
                rule_version=rule_version,
                fail_after=fail_after,
                interrupt_after=interrupt_after,
                save=save,
            )
        except TrialInterrupted:
            interrupted = True
        finally:
            if verifier is not None:
                verifier.close()
            trial_db.close()
    except Exception:
        if verifier is not None:
            verifier.close()
        trial_db.close()
        raise

    snapshot = order.snapshot()
    with engine.begin() as db:
        db.execute(update(dual_orders).where(dual_orders.c.public_id == public_id).values(
            order_hash=snapshot["order_hash"], status=snapshot["status"],
            snapshot=snapshot, updated_at=int(time()),
        ))
        record(db, "verify_dual_side", actor, "dual_order", row["id"])
    return {"order": snapshot, "interrupted": interrupted}


def update_rule(public_id, side, rule_version, actor):
    with engine.begin() as db:
        row = get_by_public_id(db, public_id)
        order = restore(row)
        side_name = normalize_side(side)
        order.update_rule(side_name, rule_version)
        snapshot = order.snapshot()
        db.execute(update(dual_orders).where(dual_orders.c.public_id == public_id).values(
            status=snapshot["status"], order_hash=snapshot["order_hash"],
            snapshot=snapshot, updated_at=int(time()),
        ))
        record(db, "update_dual_rule", actor, "dual_order", row["id"])
        return get_by_public_id(db, public_id)


def invalidate(public_id, side, reason, actor):
    with engine.begin() as db:
        row = get_by_public_id(db, public_id)
        order = restore(row)
        order.invalidate_side(normalize_side(side), reason or "判重规则已更新，旧试写结果作废")
        snapshot = order.snapshot()
        db.execute(update(dual_orders).where(dual_orders.c.public_id == public_id).values(
            status=snapshot["status"], order_hash=snapshot["order_hash"],
            snapshot=snapshot, updated_at=int(time()),
        ))
        record(db, "invalidate_dual_side", actor, "dual_order", row["id"])
        return get_by_public_id(db, public_id)


def handoff(public_id, actor):
    with engine.begin() as db:
        row = get_by_public_id(db, public_id)
        order = restore(row)
        document = order.handoff_document(actor=actor)
        snapshot = order.snapshot()
        db.execute(update(dual_orders).where(dual_orders.c.public_id == public_id).values(
            status=snapshot["status"], snapshot=snapshot, updated_at=int(time()),
        ))
        record(db, "dual_handoff", actor, "dual_order", row["id"])
        return document
