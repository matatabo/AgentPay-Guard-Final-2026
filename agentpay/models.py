"""Strict wire models; amounts are integer SIM units, never floats."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

Identifier = Annotated[str, Field(min_length=1, max_length=128)]
Amount = Annotated[int, Field(gt=0, le=1_000_000_000_000)]
Timestamp = Annotated[int, Field(ge=0, le=10_000_000_000)]


class StrictModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class Delegation(StrictModel):
    policy_id: Identifier
    principal_id: Identifier
    agent_id: Identifier
    agent_public_key: Annotated[str, Field(min_length=40, max_length=64)]
    recipient: Identifier
    resource: Annotated[str, Field(min_length=1, max_length=256)]
    currency: Literal["SIM"]
    spending_cap: Amount
    per_payment_cap: Amount
    valid_from: Timestamp
    expires_at: Timestamp

    @model_validator(mode="after")
    def consistent_limits(self):
        if self.expires_at <= self.valid_from:
            raise ValueError("expires_at must be after valid_from")
        if self.per_payment_cap > self.spending_cap:
            raise ValueError("per_payment_cap cannot exceed spending_cap")
        return self


class Payment(StrictModel):
    policy_id: Identifier
    agent_id: Identifier
    request_id: Identifier
    challenge_id: Identifier
    recipient: Identifier
    resource: Annotated[str, Field(min_length=1, max_length=256)]
    amount: Amount
    currency: Literal["SIM"]
    issued_at: Timestamp


class Revocation(StrictModel):
    policy_id: Identifier
    principal_id: Identifier
    request_id: Identifier
    issued_at: Timestamp


class ReceiptQuery(StrictModel):
    policy_id: Identifier
    agent_id: Identifier
    request_id: Identifier
    issued_at: Timestamp


class DemoAuthorize(StrictModel):
    spending_cap: Amount = 60
    per_payment_cap: Amount = 30
    valid_for_seconds: Annotated[int, Field(ge=1, le=604800)] = 3600

    @model_validator(mode="after")
    def consistent_limits(self):
        if self.per_payment_cap > self.spending_cap:
            raise ValueError("per_payment_cap cannot exceed spending_cap")
        return self


class PolicyRef(StrictModel):
    policy_id: Identifier


class Scenario(StrictModel):
    name: Literal["happy", "over_limit", "revoked", "expired", "replay"]

