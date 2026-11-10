"""Opt-in, bounded RuntimeLive notice delivery. Not durable notice storage."""

from __future__ import annotations

import hashlib
import json
from typing import Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

MAX_NOTICE_BYTES = 128 * 1024
MAX_DELIVERY_BYTES = 512 * 1024
SETTLED_STATUSES = frozenset({"resolved", "closed", "expired", "cancelled", "failed"})


def canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def delivery_digest(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


class NoticeDeliveryItem(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    deliveryId: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")
    operation: Literal["admit", "reset", "upsert"]
    runtime: Literal["opencode"]
    runtimeId: str = Field(min_length=1, max_length=256)
    sessionId: str = Field(min_length=1, max_length=256)
    sourceNamespace: str = Field(min_length=1, max_length=256)
    leaseId: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    notice: dict[str, Any] | None = None

    @model_validator(mode="before")
    @classmethod
    def omit_nulls(cls, value: Any) -> Any:
        if isinstance(value, dict) and any(
            value.get(key, "absent") is None for key in ("leaseId", "notice")
        ):
            raise ValueError("optional delivery fields must be omitted, not null")
        return value

    @model_validator(mode="after")
    def operation_shape(self) -> Self:
        if self.operation == "admit":
            if self.leaseId is not None or self.notice is not None:
                raise ValueError("admit has no lease or notice")
        elif self.leaseId is None or (self.operation == "upsert") != (
            self.notice is not None
        ):
            raise ValueError(
                "upsert requires lease and notice; reset requires lease only"
            )
        if (
            self.notice is not None
            and len(canonical_json(self.notice).encode("utf-8")) > MAX_NOTICE_BYTES
        ):
            raise ValueError("notice exceeds delivery budget")
        return self

    def wire(self) -> dict[str, Any]:
        return self.model_dump(mode="json", exclude_none=True)


class NoticeDeliveryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    deliveryVersion: Literal[1]
    items: list[NoticeDeliveryItem] = Field(min_length=1, max_length=64)

    @model_validator(mode="before")
    @classmethod
    def strict_version(cls, value: Any) -> Any:
        if isinstance(value, dict) and type(value.get("deliveryVersion")) is not int:
            raise ValueError("deliveryVersion must be integer 1")
        return value

    @model_validator(mode="after")
    def budget(self) -> Self:
        if type(self.deliveryVersion) is not int:
            raise ValueError("deliveryVersion must be integer 1")
        if len({item.deliveryId for item in self.items}) != len(self.items):
            raise ValueError("deliveryId must be unique within a batch")
        if (
            len(canonical_json(self.model_dump(exclude_none=True)).encode("utf-8"))
            > MAX_DELIVERY_BYTES
        ):
            raise ValueError("delivery batch exceeds budget")
        return self


class NoticeDeliveryResult(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    index: int = Field(ge=0, le=63)
    deliveryId: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")
    requestDigest: str = Field(pattern=r"^[0-9a-f]{64}$")
    outcome: Literal["admitted", "published", "duplicate", "superseded", "rejected"]
    leaseId: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    code: str | None = Field(default=None, min_length=1, max_length=128)


class NoticeDeliveryResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    deliveryVersion: Literal[1] = 1
    results: list[NoticeDeliveryResult] = Field(min_length=1, max_length=64)
