"""字段规则版本控制、按请求/回执查询与凭回执办结接口。

这些路径在资源动态路由 ``/api/{module}`` 之前注册，避免被当成模块名。
控制面同时提供若干同义路径，方便值班台脚本与不同客户端接入。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app import field_rules as fr
from app.registration_ledger import ledger
from app.registration_flow import STATUS_SAVED, run_bound_action
from app.services import service_for
from app.store import store

router = APIRouter(tags=["字段规则与登记回执"])


class RuleSwitchBody(BaseModel):
    module: str | None = None
    version: str = fr.V2
    channels: list[str] | None = None
    reason: str | None = None
    operator: str | None = None


class RollbackBody(BaseModel):
    module: str | None = None
    channels: list[str] | None = None
    reason: str | None = None
    operator: str | None = None


class ConfirmReceiptBody(BaseModel):
    action: str = "注册传感器"
    remark: str | None = None


def _resolve_module(module: str | None, query_module: str | None = None) -> str:
    name = module or query_module
    if not name:
        raise HTTPException(status_code=400, detail="必须指定设备模块 module")
    if name not in fr.RULE_CATALOG:
        raise HTTPException(status_code=404, detail=f"未知业务模块：{name}")
    return name


def _rules_status(module: str | None = None) -> dict[str, Any]:
    modules: dict[str, Any] = {}
    names = [module] if module else fr.known_modules()
    for name in names:
        if name not in fr.RULE_CATALOG:
            raise HTTPException(status_code=404, detail=f"未知业务模块：{name}")
        active = ledger.active_routing(name)
        versions = []
        for version in fr.known_versions(name):
            rule = fr.rule_for(name, version)
            versions.append(rule.public())
        modules[name] = {
            "module": name,
            "entity": fr.RULE_CATALOG[name][fr.V1].entity,
            "active": active,
            "default_version": fr.V1,
            "versions": versions,
            "rollback_available": True,
        }
    return {"ok": True, "default_version": fr.V1, "versions": fr.VERSIONS, "modules": modules}


@router.get("/api/field-rules")
def field_rules_status(module: str | None = None) -> dict[str, Any]:
    """查看各模块两个入口当前生效的字段规则版本。"""
    return _rules_status(module)


@router.get("/api/field-rule")
def field_rules_status_alias(module: str | None = None) -> dict[str, Any]:
    return _rules_status(module)


@router.get("/api/intake/field-rules")
def intake_field_rules(module: str | None = None) -> dict[str, Any]:
    return _rules_status(module)


@router.get("/api/registration/field-rules")
def registration_field_rules(module: str | None = None) -> dict[str, Any]:
    return _rules_status(module)


@router.get("/api/field-rules/events")
def field_rule_events(module: str | None = None, limit: int = 50) -> dict[str, Any]:
    """字段规则上线/回退审计轨迹（静态路径，须先于 /api/field-rules/{module} 注册）。"""
    return {"ok": True, "items": ledger.events(module=module, limit=min(limit, 500))}


@router.get("/api/field-rules/{module}")
def field_rule_module(module: str) -> dict[str, Any]:
    return _rules_status(module)


def _activate(body: RuleSwitchBody, path_module: str | None = None) -> dict[str, Any]:
    module = _resolve_module(path_module or body.module)
    version = body.version or fr.V1
    if not fr.is_known_version(module, version):
        raise HTTPException(
            status_code=400,
            detail=f"模块 {module} 不存在字段规则版本 {version}；可用：{fr.known_versions(module)}",
        )
    channels = body.channels
    if channels:
        bad = [c for c in channels if c not in (*fr.CHANNELS, fr.CHANNEL_ALL)]
        if bad:
            raise HTTPException(status_code=400, detail=f"未知入口通道：{bad}")
    active = ledger.set_routing(
        module,
        version,
        channels,
        action="activate",
        operator=body.operator,
        reason=body.reason,
    )
    return {"ok": True, "module": module, "version": version, "active": active,
            "message": f"模块 {module} 的字段规则已切换到 {version}"}


@router.post("/api/field-rules/activate")
def activate_field_rules(body: RuleSwitchBody) -> dict[str, Any]:
    return _activate(body)


@router.post("/api/field-rules/switch")
def switch_field_rules(body: RuleSwitchBody) -> dict[str, Any]:
    return _activate(body)


@router.put("/api/field-rules/{module}")
def put_field_rule(module: str, body: RuleSwitchBody) -> dict[str, Any]:
    body.module = module
    return _activate(body, path_module=module)


@router.post("/api/field-rules/{module}/activate")
def activate_module_field_rules(module: str, body: RuleSwitchBody) -> dict[str, Any]:
    body.module = module
    return _activate(body, path_module=module)


def _rollback(body: RollbackBody | None, path_module: str | None = None,
              query_module: str | None = None) -> dict[str, Any]:
    body = body or RollbackBody()
    module = _resolve_module(path_module or body.module or query_module)
    result = ledger.rollback(
        module,
        body.channels,
        operator=body.operator,
        reason=body.reason or "值班员要求回退",
    )
    # 回退只影响被点名模块；顺带返回其他设备/业务模块的当前版本以证明未切换。
    untouched = {
        name: ledger.active_routing(name)
        for name in fr.known_modules()
        if name != module and any(v != fr.V1 for v in ledger.active_routing(name).values())
    }
    return {
        "ok": True,
        "action": "rollback",
        **result,
        "message": f"已按值班员要求将模块 {module} 的设备字段处理回退到 {fr.V1}；其他模块不切换",
        "other_non_default_routing": untouched,
        "events": ledger.events(module, limit=5),
    }


@router.post("/api/field-rules/rollback")
def rollback_field_rules(body: RollbackBody | None = None, module: str | None = None) -> dict[str, Any]:
    return _rollback(body, query_module=module)


@router.post("/api/field-rules/{module}/rollback")
def rollback_module_field_rules(module: str, body: RollbackBody | None = None) -> dict[str, Any]:
    return _rollback(body, path_module=module)


@router.post("/api/intake/field-rules/rollback")
def intake_rollback(body: RollbackBody | None = None, module: str | None = None) -> dict[str, Any]:
    return _rollback(body, query_module=module)


@router.post("/api/intake/field-rule/rollback")
def intake_rule_rollback_alias(body: RollbackBody | None = None, module: str | None = None) -> dict[str, Any]:
    return _rollback(body, query_module=module)


@router.post("/api/registration/rollback")
def registration_rollback(body: RollbackBody | None = None, module: str | None = None) -> dict[str, Any]:
    return _rollback(body, query_module=module)


@router.post("/api/field-rules/compatibility-check")
def compatibility_check(body: dict[str, Any]) -> dict[str, Any]:
    """分批切换期间的兼容性复核：比对条目登记版本与当前生效版本。"""
    module = body.get("module") or fr.DEVICE_MODULE
    entry_id = body.get("entry_id")
    service = require_service_safe(module)
    if service is None:
        raise HTTPException(status_code=404, detail=f"未知业务模块：{module}")
    entry = service.get_entry(int(entry_id)) if entry_id is not None else None
    if entry is None:
        raise HTTPException(status_code=404, detail=f"{service.ENTITY} {entry_id} 不存在")
    pinned = entry.get("field_rule_version") or ledger.version_for_entry(module, int(entry_id)) or fr.V1
    current = ledger.active_version(module, body.get("channel") or fr.CHANNEL_TYPED)
    detail: dict[str, Any] = {"pinned_version": pinned, "current_version": current}
    if module == fr.DEVICE_MODULE:
        bridge_rows = store.rows("bridge_seg")
        ok, missing, basis = fr.evaluate_bridge_basis(entry, bridge_rows, version=pinned)
        detail["basis_ok"] = ok
        detail["missing"] = missing
        detail["basis"] = basis
    compatible = detail.get("basis_ok", True)
    return {
        "ok": True,
        "compatible": compatible,
        "entry_id": entry_id,
        "module": module,
        "recommendation": "continue_original_rule" if compatible else "supplement_then_confirm",
        **detail,
    }


def require_service_safe(module: str):
    return service_for(module)


def _public_request(row: dict[str, Any], *, with_entry: bool = True) -> dict[str, Any]:
    data = {
        "request_key": row["request_key"],
        "receipt_no": row.get("receipt_no"),
        "module": row["module"],
        "channel": row["channel"],
        "status": row["status"],
        "rule_version": row["rule_version"],
        "missing": row.get("missing") or [],
        "entry_id": row.get("entry_id"),
        "registration_no": row.get("registration_no"),
        "biz_ref": row.get("biz_ref"),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
        "completed_at": row.get("completed_at"),
        "http_status": row.get("http_status"),
        "response": row.get("response"),
    }
    if with_entry and row.get("entry_id") is not None:
        service = service_for(row["module"])
        if service is not None:
            data["entry"] = service.get_entry(int(row["entry_id"]))
    return data


def _lookup_request(key: str) -> dict[str, Any]:
    row = ledger.find_binding(key)
    if row is not None:
        return _public_request(row)
    # 兜底：S31/S32 也可能是登记编号或设备首字段值，直接在业务行中查找。
    for module in fr.known_modules():
        service = service_for(module)
        if service is None:
            continue
        for entry in store.rows(module):
            candidates = [str(entry.get("登记编号") or ""), str(entry.get(service.LIST_FIELDS[0]) or "")]
            if key in candidates:
                bound = ledger.version_for_entry(module, int(entry["id"]))
                return {
                    "request_key": key,
                    "receipt_no": entry.get("receipt_no"),
                    "module": module,
                    "channel": entry.get("rule_channel"),
                    "status": entry.get("status") or STATUS_SAVED,
                    "rule_version": entry.get("field_rule_version") or bound or fr.V1,
                    "missing": [],
                    "entry_id": entry["id"],
                    "registration_no": entry.get("登记编号"),
                    "biz_ref": entry.get(service.LIST_FIELDS[0]),
                    "entry": entry,
                    "via": "business-key",
                }
    raise HTTPException(status_code=404, detail=f"未找到请求或回执「{key}」对应的登记记录")


@router.get("/api/registration/requests/{request_key}")
def get_registration_request(request_key: str) -> dict[str, Any]:
    """按请求编号查询：已保存（含条目与原回执）还是待续办（含缺项）。"""
    return _lookup_request(request_key)


@router.get("/api/registration/receipts/{receipt_no}")
def get_registration_receipt(receipt_no: str) -> dict[str, Any]:
    row = ledger.get_receipt(receipt_no)
    if row is None:
        raise HTTPException(status_code=404, detail=f"回执 {receipt_no} 不存在")
    return _public_request(row)


@router.get("/api/intake/requests/{request_key}")
def get_intake_request(request_key: str) -> dict[str, Any]:
    return _lookup_request(request_key)


@router.get("/api/intake/receipts/{request_key}")
def get_intake_receipt(request_key: str) -> dict[str, Any]:
    return _lookup_request(request_key)


@router.get("/api/receipts/{receipt_no}")
def get_receipt_alias(receipt_no: str) -> dict[str, Any]:
    row = ledger.find_binding(receipt_no)
    if row is None:
        raise HTTPException(status_code=404, detail=f"回执/请求 {receipt_no} 不存在")
    return _public_request(row)


@router.post("/api/registration/receipts/{receipt_no}/confirm")
def confirm_by_receipt(receipt_no: str, body: ConfirmReceiptBody) -> dict[str, Any]:
    """凭某条登记自己的原回执办结（传感器注册确认）。"""
    row = ledger.get_receipt(receipt_no)
    if row is None:
        raise HTTPException(status_code=404, detail=f"回执 {receipt_no} 不存在")
    if row.get("status") != "已保存" or row.get("entry_id") is None:
        return {
            "ok": False,
            "message": f"请求 {row['request_key']} 尚未完成登记（{row['status']}），不能凭回执办结",
            "request": _public_request(row),
        }
    entry, message, binding_error = run_bound_action(
        row["module"], int(row["entry_id"]), body.action.strip(), receipt_ref=receipt_no
    )
    return {
        "ok": entry is not None,
        "message": message,
        "entry": entry,
        "receipt": _public_request(row, with_entry=False),
        "binding_error": binding_error,
    }


@router.get("/api/registration/requests")
def list_registration_requests(module: str | None = None, limit: int = 100) -> dict[str, Any]:
    rows = ledger.list_requests(module=module, limit=min(limit, 500))
    return {"ok": True, "items": [_public_request(row, with_entry=False) for row in rows], "total": len(rows)}
