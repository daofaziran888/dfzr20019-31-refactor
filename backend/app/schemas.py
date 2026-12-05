"""通用接口契约；模块字段由领域服务持有，不再为每个模块复制一份模型类。"""
from __future__ import annotations

from typing import Any, Generic, TypeVar

from pydantic import BaseModel, Field

T = TypeVar("T")


class PageResult(BaseModel, Generic[T]):
    items: list[T]
    total: int
    page: int = 1
    size: int = 20


class ActionResult(BaseModel):
    ok: bool
    message: str
    entry: dict[str, Any] | None = None


class EntryPayload(BaseModel):
    values: dict[str, Any] = Field(default_factory=dict)
    remark: str | None = None
    # 可选的请求幂等/回执编号（也可放在 values 内或 Idempotency-Key 头中）。
    request_id: str | None = None
    idempotency_key: str | None = None


class ActionPayload(BaseModel):
    action: str
    remark: str | None = None
    # 可选：凭某个登记请求的原回执办结；绑定不一致时拒绝跨请求借用。
    receipt_no: str | None = None
    request_key: str | None = None
