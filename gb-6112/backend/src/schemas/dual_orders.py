from typing import Any, Literal

from pydantic import BaseModel, Field


SideName = Literal["primary", "standby", "主库", "备用库", "main", "backup"]


class DualOrderCreate(BaseModel):
    payload: dict[str, Any]
    parameter: int = Field(default=6, ge=0, le=250)
    order_id: str | None = Field(default=None, max_length=40)
    primary_rule_version: str | None = Field(default=None, max_length=120)
    standby_rule_version: str | None = Field(default=None, max_length=120)


class CaseDualOrderCreate(BaseModel):
    parameter: int = Field(default=6, ge=0, le=250)
    primary_rule_version: str | None = Field(default=None, max_length=120)
    standby_rule_version: str | None = Field(default=None, max_length=120)


class DualVerifyInput(BaseModel):
    side: SideName
    rule_version: str | None = Field(default=None, max_length=120)
    fail_after: int | None = Field(default=None, ge=0, le=10000)
    interrupt_after: int | None = Field(default=None, ge=0, le=10000)


class DualRuleInput(BaseModel):
    side: SideName
    rule_version: str = Field(min_length=1, max_length=120)


class DualInvalidateInput(BaseModel):
    side: SideName
    reason: str | None = Field(default=None, max_length=300)


class DualOrderEntry(BaseModel):
    public_id: str
    case_id: int | None = None
    run_id: int | None = None
    order_hash: str
    status: str
    budget: int
    actor: str
    created_at: int
    updated_at: int
    snapshot: dict[str, Any]
