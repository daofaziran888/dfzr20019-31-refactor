"""统一资源接口：查询、导出、登记和动作按模块 key 分派到领域服务。

登记（``POST /api/{module}``）与类型化入口共用
:mod:`app.registration_flow` 的字段处理与回执逻辑；响应结构保持原样：
成功返回登记明细，缺字段返回 ``ok=false`` 与必填字段提示。
"""
from __future__ import annotations

import csv
import io
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from app.registration_flow import run_bound_action, submit_registration
from app.schemas import ActionPayload, ActionResult, EntryPayload, PageResult
from app.services import service_for

router = APIRouter(prefix="/api", tags=["业务资源"])


def require_service(module: str):
    service = service_for(module)
    if service is None:
        raise HTTPException(status_code=404, detail=f"未知业务模块：{module}")
    return service


@router.get("/{module}", response_model=PageResult[dict])
def list_entries(
    module: str,
    request: Request,
    keyword: str | None = Query(default=None),
    status: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    size: int = Query(default=20, ge=1, le=200),
) -> PageResult[dict]:
    service = require_service(module)
    filters = {
        key: value.strip()
        for key, value in request.query_params.items()
        if key in service.LIST_FIELDS and value.strip()
    }
    items, total = service.list_entries(
        filters=filters, keyword=keyword, status=status, page=page, size=size)
    return PageResult(items=items, total=total, page=page, size=size)


@router.get("/{module}/export")
def export_entries(
    module: str,
    request: Request,
    keyword: str | None = Query(default=None),
    status: str | None = Query(default=None),
) -> StreamingResponse:
    service = require_service(module)
    filters = {
        key: value.strip()
        for key, value in request.query_params.items()
        if key in service.LIST_FIELDS and value.strip()
    }
    items, _ = service.list_entries(
        filters=filters, keyword=keyword, status=status, page=1, size=1_000_000)
    output = io.StringIO()
    output.write("﻿")
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(["id", *service.LIST_FIELDS, "status"])
    for item in items:
        values = [item.get("id"), *(item.get(field, "") for field in service.LIST_FIELDS),
                  item.get("status", "")]
        writer.writerow([
            "'" + str(value) if str(value or "").startswith(("=", "+", "-", "@")) else value
            for value in values
        ])
    return StreamingResponse(
        iter([output.getvalue()]), media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{module}.csv"'},
    )


@router.get("/{module}/{entry_id}", response_model=dict)
def get_entry(module: str, entry_id: int) -> dict[str, Any]:
    service = require_service(module)
    entry = service.get_entry(entry_id)
    if entry is None:
        raise HTTPException(status_code=404, detail=f"{service.ENTITY} {entry_id} 不存在或已归档")
    return entry


@router.post("/{module}", response_model=ActionResult)
def create_entry(module: str, payload: EntryPayload, request: Request) -> ActionResult:
    require_service(module)
    top_level = payload.model_dump(exclude_none=True)
    result = submit_registration(
        module,
        "resource",
        payload.values,
        request=request,
        top_level=top_level,
    )
    if result.kind == "missing":
        # 资源端原结构：HTTP 200，ok=false，message 列出缺失必填字段，entry=null。
        return ActionResult(ok=False, message=f"缺少必填字段：{'、'.join(result.missing)}")
    return ActionResult(**result.body)


@router.patch("/{module}/{entry_id}", response_model=ActionResult)
def supplement_entry(module: str, entry_id: int, payload: EntryPayload) -> ActionResult:
    """经办人补核登记资料（确认前可补；已确认行锁定）。"""
    service = require_service(module)
    entry, message = service.patch_entry(entry_id, payload.values)
    if entry is None:
        raise HTTPException(status_code=404, detail=message)
    return ActionResult(ok=True, message=message, entry=entry)


@router.post("/{module}/{entry_id}/actions", response_model=ActionResult)
def run_action(module: str, entry_id: int, payload: ActionPayload) -> ActionResult:
    require_service(module)
    receipt_ref = payload.receipt_no or payload.request_key
    entry, message, binding_error = run_bound_action(
        module, entry_id, payload.action.strip(), receipt_ref=receipt_ref
    )
    if binding_error is not None:
        # 回执跨请求借用等绑定错误：按原动作响应结构返回 ok=false。
        return ActionResult(ok=False, message=message, entry=None)
    return ActionResult(ok=entry is not None, message=message, entry=entry)
