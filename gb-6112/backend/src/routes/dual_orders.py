from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response

from src.config.resources import engine
from src.controllers.access import identity, operator
from src.schemas.dual_orders import (
    CaseDualOrderCreate,
    DualInvalidateInput,
    DualOrderCreate,
    DualRuleInput,
    DualVerifyInput,
)
from src.services import cases as case_service
from src.services import dual_orders as service
from src.domain.dual import VerificationFailed
from src.utils.serial import canonical_json

router = APIRouter(tags=["DualOrders"])


@router.get("/dual-orders", dependencies=[Depends(identity)])
def list_orders():
    with engine.connect() as db:
        return service.list_entries(db)


@router.post("/dual-orders", status_code=201)
def create_order(form: DualOrderCreate, user=Depends(operator)):
    with engine.begin() as db:
        row = service.create_order(
            db,
            form.payload,
            form.parameter,
            user["username"],
            versions={
                "primary": form.primary_rule_version,
                "standby": form.standby_rule_version,
            },
            public_id=form.order_id,
        )
        return service.get_by_public_id(db, row["public_id"])


@router.post("/cases/{case_id}/dual-orders", status_code=201)
def create_case_order(case_id: int, form: CaseDualOrderCreate, user=Depends(operator)):
    with engine.begin() as db:
        case = case_service.get(db, case_id)
        row = service.create_order(
            db,
            case["payload"],
            form.parameter,
            user["username"],
            case_id=case_id,
            versions={
                "primary": form.primary_rule_version,
                "standby": form.standby_rule_version,
            },
        )
        return service.get_by_public_id(db, row["public_id"])


@router.get("/dual-orders/{public_id}", dependencies=[Depends(identity)])
def get_order(public_id: str):
    with engine.connect() as db:
        return service.get_by_public_id(db, public_id)


@router.post("/dual-orders/{public_id}/verify")
def verify_order(public_id: str, form: DualVerifyInput, user=Depends(operator)):
    try:
        return service.verify_order(
            public_id,
            form.side,
            rule_version=form.rule_version,
            fail_after=form.fail_after,
            interrupt_after=form.interrupt_after,
            actor=user["username"],
        )
    except VerificationFailed as exc:
        raise HTTPException(409, str(exc)) from exc
    except KeyError:
        raise HTTPException(404, "双库改号单不存在")


@router.post("/dual-orders/{public_id}/resume")
def resume_order(public_id: str, form: DualVerifyInput, user=Depends(operator)):
    return verify_order(public_id, form, user)


@router.post("/dual-orders/{public_id}/rule")
def change_rule(public_id: str, form: DualRuleInput, user=Depends(operator)):
    return service.update_rule(public_id, form.side, form.rule_version, user["username"])


@router.post("/dual-orders/{public_id}/invalidate")
def invalidate_order(public_id: str, form: DualInvalidateInput, user=Depends(operator)):
    return service.invalidate(public_id, form.side, form.reason, user["username"])


@router.post("/dual-orders/{public_id}/handoff")
def create_handoff(public_id: str, user=Depends(identity)):
    with engine.begin() as db:
        row = service.get_by_public_id(db, public_id)
        order = service.restore(row)
        try:
            document = order.handoff_document(actor=user["username"])
        except Exception as exc:
            raise HTTPException(409, str(exc)) from exc
        snapshot = order.snapshot()
        db.execute(service.dual_orders.update().where(service.dual_orders.c.public_id == public_id).values(
            status=snapshot["status"], snapshot=snapshot
        ))
        return document


@router.get("/dual-orders/{public_id}/handoff", dependencies=[Depends(identity)])
def download_handoff(public_id: str):
    with engine.connect() as db:
        row = service.get_by_public_id(db, public_id)
        order = service.restore(row)
        if not order.can_handoff():
            raise HTTPException(409, "；".join(order.blockers()))
        document = row["snapshot"].get("handoff_document") or order.handoff_document()
        return Response(
            canonical_json(document),
            media_type="application/json",
            headers={"Content-Disposition": f"attachment; filename=dual-handoff-{public_id}.json"},
        )
